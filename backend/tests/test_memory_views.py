"""v0.2.8/W3 — memory views: entry filters/correction, session learning
projection, and the persisted close-time learning receipt (contract D05).
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio

from agentos.api.agent_files import (
    MemoryEntryCorrection,
    correct_memory_entry,
    list_memory_entries,
    undo_memory_entry,
)
from agentos.api.chat import get_session_learning
from agentos.models.agent import Agent
from agentos.models.contact import Contact
from agentos.models.memory import MemoryEntry
from agentos.models.run import Message, Run
from agentos.models.session import Session

AGENT_ID = "mem-agent"
CONTACT_ID = "mem-contact"
SESSION_ID = "mem-session"
RUN_ID = "mem-run"


class _Operator:
    id = "op-1"


@pytest_asyncio.fixture
async def env(db):
    db.add(Agent(id=AGENT_ID, name="Memory Agent", enabled=True))
    db.add(Contact(id=CONTACT_ID, channel="dashboard_chat", bot_id=AGENT_ID, external_user_id="u1"))
    db.add(
        Session(
            id=SESSION_ID,
            agent_id=AGENT_ID,
            contact_id=CONTACT_ID,
            channel="dashboard_chat",
            status="closed",
            closed=True,
        )
    )
    db.add(
        Run(
            id=RUN_ID,
            session_id=SESSION_ID,
            contact_id=CONTACT_ID,
            agent_id=AGENT_ID,
            status="completed",
            trigger="user_message",
        )
    )
    await db.commit()
    return db


def _entry(**kw) -> MemoryEntry:
    base = dict(
        id=str(uuid.uuid4()),
        contact_id=CONTACT_ID,
        agent_id=AGENT_ID,
        key=f"extracted-{uuid.uuid4().hex[:8]}",
        value="user prefers concise answers",
        tags='["preference"]',
        source_refs="[]",
    )
    base.update(kw)
    return MemoryEntry(**base)


# --- entries listing ------------------------------------------------------------


@pytest.mark.asyncio
async def test_entries_status_filter_and_pagination(env):
    db = env
    db.add_all(
        [
            _entry(key="k-active-1"),
            _entry(key="k-active-2"),
            _entry(key="k-revoked", revoked_at=datetime.now(UTC)),
        ]
    )
    await db.commit()

    all_rows = await list_memory_entries(AGENT_ID, None, "all", 50, 0, _Operator(), db)
    assert len(all_rows) == 3
    active = await list_memory_entries(AGENT_ID, None, "active", 50, 0, _Operator(), db)
    assert {r["key"] for r in active} == {"k-active-1", "k-active-2"}
    revoked = await list_memory_entries(AGENT_ID, None, "revoked", 50, 0, _Operator(), db)
    assert [r["key"] for r in revoked] == ["k-revoked"]

    page = await list_memory_entries(AGENT_ID, None, "all", 2, 0, _Operator(), db)
    assert len(page) == 2
    page2 = await list_memory_entries(AGENT_ID, None, "all", 2, 2, _Operator(), db)
    assert len(page2) == 1
    assert {r["id"] for r in page}.isdisjoint({r["id"] for r in page2})


@pytest.mark.asyncio
async def test_entries_cited_session_attribution(env):
    db = env
    msg = Message(id="user-msg-1", run_id=RUN_ID, role="user", content="remember this", seq=1)
    db.add(msg)
    db.add(_entry(key="k-cited", source_refs=json.dumps(["user-msg-1"])))
    db.add(_entry(key="k-uncited"))
    await db.commit()

    rows = await list_memory_entries(AGENT_ID, None, "all", 50, 0, _Operator(), db)
    by_key = {r["key"]: r for r in rows}
    assert by_key["k-cited"]["cited_session_ids"] == [SESSION_ID]
    assert by_key["k-uncited"]["cited_session_ids"] == []


# --- correction -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_correct_memory_entry_contract(env):
    db = env
    entry = _entry(key="k-correct", source_refs=json.dumps(["m1", "m2"]))
    db.add(entry)
    await db.commit()

    # Stale revision → 409 with current revision.
    with pytest.raises(Exception) as exc:
        await correct_memory_entry(
            AGENT_ID,
            entry.id,
            MemoryEntryCorrection(value="new", expected_revision=99),
            _Operator(),
            db,
        )
    assert getattr(exc.value, "status_code", None) == 409

    out = await correct_memory_entry(
        AGENT_ID,
        entry.id,
        MemoryEntryCorrection(value="user prefers detailed answers", expected_revision=1),
        _Operator(),
        db,
    )
    assert out["value"] == "user prefers detailed answers"
    assert out["revision"] == 2
    assert out["source_refs"] == []  # old citations must not back the new claim
    assert out["corrected_by"] == "op-1"
    assert out["corrected_at"] is not None

    # Revoked entries are terminal.
    await undo_memory_entry(AGENT_ID, entry.id, _Operator(), db)
    with pytest.raises(Exception) as exc2:
        await correct_memory_entry(
            AGENT_ID,
            entry.id,
            MemoryEntryCorrection(value="again", expected_revision=2),
            _Operator(),
            db,
        )
    assert getattr(exc2.value, "status_code", None) == 409


@pytest.mark.asyncio
async def test_correct_memory_entry_concurrent_revision_conflict(env):
    """Two corrections racing on the same expected_revision: exactly one
    wins — the conditional update makes the check atomic, so the loser gets
    409 instead of silently overwriting."""
    db = env
    entry = _entry(key="k-race")
    db.add(entry)
    await db.commit()

    from agentos import db as db_module

    async def _correct(value: str):
        async with db_module.async_session_factory() as session:
            return await correct_memory_entry(
                AGENT_ID,
                entry.id,
                MemoryEntryCorrection(value=value, expected_revision=1),
                _Operator(),
                session,
            )

    results = await asyncio.gather(
        _correct("first correction"),
        _correct("second correction"),
        return_exceptions=True,
    )
    succeeded = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if getattr(r, "status_code", None) == 409]
    assert len(succeeded) == 1
    assert len(conflicts) == 1
    await db.refresh(entry)
    assert entry.revision == 2


@pytest.mark.asyncio
async def test_undo_memory_entry_idempotent(env):
    db = env
    entry = _entry(key="k-undo")
    db.add(entry)
    await db.commit()

    first = await undo_memory_entry(AGENT_ID, entry.id, _Operator(), db)
    second = await undo_memory_entry(AGENT_ID, entry.id, _Operator(), db)
    assert first["revoked_at"] == second["revoked_at"]


# --- session learning projection -------------------------------------------------


@pytest.mark.asyncio
async def test_learning_pending_close_for_open_session(env):
    db = env
    sess = await db.get(Session, SESSION_ID)
    sess.closed = False
    sess.status = "active"
    await db.commit()

    out = await get_session_learning(AGENT_ID, SESSION_ID, _Operator(), db)
    assert out["learning_state"] == "pending_close"
    assert out["contributions"] == []


@pytest.mark.asyncio
async def test_learning_not_recorded_for_legacy_closed(env):
    db = env
    out = await get_session_learning(AGENT_ID, SESSION_ID, _Operator(), db)
    assert out["learning_state"] == "not_recorded"
    assert out["receipt"] is None


@pytest.mark.asyncio
async def test_learning_no_changes_and_completed(env):
    db = env
    sess = await db.get(Session, SESSION_ID)
    sess.summary = "User asked about pricing."
    sess.learning_receipt = json.dumps({"status": "completed", "saved": 0, "core_updated": False})
    await db.commit()
    out = await get_session_learning(AGENT_ID, SESSION_ID, _Operator(), db)
    assert out["learning_state"] == "no_changes"

    sess.learning_receipt = json.dumps({"status": "completed", "saved": 2, "core_updated": True})
    await db.commit()
    out = await get_session_learning(AGENT_ID, SESSION_ID, _Operator(), db)
    assert out["learning_state"] == "completed"
    assert out["summary"] == "User asked about pricing."


@pytest.mark.asyncio
async def test_learning_failed_receipt_wins_over_open(env):
    db = env
    sess = await db.get(Session, SESSION_ID)
    sess.closed = False
    sess.status = "active"
    sess.learning_receipt = json.dumps({"status": "failed", "stage": "extract"})
    await db.commit()

    out = await get_session_learning(AGENT_ID, SESSION_ID, _Operator(), db)
    assert out["learning_state"] == "failed"
    assert out["receipt"]["stage"] == "extract"


@pytest.mark.asyncio
async def test_learning_contributions_and_shared_citations(env):
    db = env
    sess = await db.get(Session, SESSION_ID)
    sess.summary = "User shared pet facts."
    sess.learning_receipt = json.dumps({"status": "completed", "saved": 1, "core_updated": False})
    msg = Message(id="cite-1", run_id=RUN_ID, role="user", content="remember my dog", seq=1)
    # A second session also cites the same message id space via another run —
    # simulate by giving the entry a ref that resolves to THIS session only,
    # plus verify cited_session_ids lists it.
    db.add(msg)
    db.add(_entry(key="k-learned", source_refs=json.dumps(["cite-1"])))
    await db.commit()

    out = await get_session_learning(AGENT_ID, SESSION_ID, _Operator(), db)
    assert out["learning_state"] == "completed"
    assert len(out["contributions"]) == 1
    c = out["contributions"][0]
    assert c["key"] == "k-learned"
    assert c["cited_session_ids"] == [SESSION_ID]
