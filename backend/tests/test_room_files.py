"""Room-share snapshots, containment and explicit attachment selection."""

import base64
import hashlib
import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete, select

from agentos import room_files, rooms
from agentos.agent_service import create_agent
from agentos.api.rooms import router
from agentos.artifacts import service as artifacts
from agentos.auth import require_operator
from agentos.config import settings
from agentos.config_schema import AgentConfig, ModelConfig
from agentos.db import get_db
from agentos.models.agent import Agent
from agentos.models.contact import Contact
from agentos.models.room import RoomFile, RoomInvocation, RoomMessage
from agentos.models.run import Run
from agentos.models.session import Session
from agentos.pipeline import _prepare_attachment_context


@pytest.mark.asyncio
async def test_upload_is_immutable_note_without_run_and_survives_archive(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "isolated.db")
    room = await rooms.create_room(db, "Shared inputs")
    share = await room_files.publish(
        db,
        room["id"],
        name="brief.txt",
        data=b"exact bytes",
        operator_id="operator",
    )
    assert share["sha256"] == hashlib.sha256(b"exact bytes").hexdigest()
    assert share["source_kind"] == "upload"
    assert "storage_path" not in share
    file = await room_files.get_file(db, room["id"], share["id"])
    assert room_files.read_bytes(file) == b"exact bytes"
    messages = list((await db.scalars(select(RoomMessage))).all())
    assert len(messages) == 1
    assert messages[0].kind == "file_share"
    await rooms.archive_room(db, room["id"])
    assert (await room_files.list_files(db, room["id"]))[0]["available"] is True
    with pytest.raises(HTTPException) as exc:
        await room_files.publish(
            db,
            room["id"],
            name="later.txt",
            data=b"later",
            operator_id="operator",
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_foreign_share_and_missing_snapshot_never_fall_back(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "isolated.db")
    room = await rooms.create_room(db, "Source")
    other = await rooms.create_room(db, "Other")
    share = await room_files.publish(
        db,
        room["id"],
        name="data.bin",
        data=b"\x00opaque",
        operator_id="operator",
    )
    with pytest.raises(HTTPException) as exc:
        await room_files.get_file(db, other["id"], share["id"])
    assert exc.value.status_code == 404
    file = await room_files.get_file(db, room["id"], share["id"])
    blob = room_files.storage_root() / room["id"] / share["id"] / "bytes"
    blob.write_bytes(b"corrupt")
    with pytest.raises(HTTPException) as exc:
        room_files.read_bytes(file)
    assert exc.value.status_code == 410
    blob.unlink()
    assert (await room_files.list_files(db, room["id"]))[0]["available"] is False


def test_staging_rejects_an_escaping_attachment_directory(tmp_path):
    workspace = tmp_path / "recipient"
    workspace.mkdir()
    private = tmp_path / "private"
    private.mkdir()
    (workspace / "attachments").symlink_to(private, target_is_directory=True)
    with pytest.raises((OSError, ValueError)):
        room_files.stage(str(workspace), "file-id", "brief.txt", b"not granted")
    assert list(private.iterdir()) == []


async def _agent(db, agent_id, name):
    await create_agent(
        db,
        AgentConfig(
            id=agent_id,
            name=name,
            model=ModelConfig(provider_id="p1", name="m1"),
        ),
    )


async def _source(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "isolated.db")
    await _agent(db, "a1", "Researcher")
    room = await rooms.create_room(db, "Outputs")
    await rooms.add_member(db, room["id"], "a1")
    workspace = tmp_path / "researcher"
    workspace.mkdir()
    (workspace / "report.txt").write_bytes(b"selected output")
    (workspace / "private.txt").write_bytes(b"PRIVATE-SENTINEL")
    db.add(Contact(id="c1", channel="room", bot_id="a1", external_user_id="room:member"))
    db.add(Session(id="s1", contact_id="c1", agent_id="a1", channel="room"))
    db.add(
        Run(
            id="run-1",
            contact_id="c1",
            session_id="s1",
            agent_id="a1",
            status="completed",
            workspace_path=str(workspace),
        )
    )
    db.add(
        RoomMessage(
            id="source-message",
            room_id=room["id"],
            seq=1,
            kind="user",
            content="Produce report",
            recipients=[{"agent_id": "a1", "agent_name": "Researcher"}],
            created_at="2026-11-27T00:00:00Z",
        )
    )
    invocation = RoomInvocation(
        id="source-invocation",
        room_id=room["id"],
        room_message_id="source-message",
        agent_id="a1",
        agent_name="Researcher",
        position=0,
        run_id="run-1",
        session_id="s1",
        status="completed",
        created_at="2026-11-27T00:00:00Z",
    )
    db.add(invocation)
    await db.commit()
    return room, invocation, workspace


@pytest.mark.asyncio
async def test_selected_bytes_stage_independently_without_source_or_sibling_access(
    db, tmp_path, monkeypatch
):
    room, invocation, workspace = await _source(db, tmp_path, monkeypatch)
    (workspace / "report.txt").write_bytes(b"\xffbinary\x00")
    share = await room_files.publish(
        db,
        room["id"],
        name="",
        data=b"",
        operator_id="operator",
        invocation_id=invocation.id,
        path="report.txt",
    )
    file = await room_files.get_file(db, room["id"], share["id"])
    (workspace / "report.txt").write_bytes(b"changed")
    writer = tmp_path / "writer"
    writer.mkdir()
    records = await _prepare_attachment_context(room_files.attachments([file]), str(writer))
    assert (writer / records[0]["path"]).read_bytes() == b"\xffbinary\x00"
    assert records[0]["room_file_id"] == file.id
    assert records[0]["sha256"] == file.sha256
    assert not (writer / "private.txt").exists()
    assert str(workspace) not in str(records)
    (writer / records[0]["path"]).write_bytes(b"recipient changed own input")
    assert room_files.read_bytes(file) == b"\xffbinary\x00"
    await rooms.remove_member(db, room["id"], "a1")
    with pytest.raises(HTTPException) as exc:
        await room_files.publish(
            db,
            room["id"],
            name="",
            data=b"",
            operator_id="operator",
            invocation_id=invocation.id,
            path="report.txt",
        )
    assert exc.value.status_code == 409
    await db.execute(delete(Agent).where(Agent.id == "a1"))
    await db.commit()
    assert room_files.read_bytes(file) == b"\xffbinary\x00"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["../secret.txt", "/etc/passwd", "linked.txt", "linked/report.txt", "pipe"]
)
async def test_output_paths_cannot_escape_or_open_special_files(db, tmp_path, monkeypatch, path):
    room, invocation, workspace = await _source(db, tmp_path, monkeypatch)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "report.txt").write_text("PRIVATE")
    (workspace / "linked.txt").symlink_to(outside / "report.txt")
    (workspace / "linked").symlink_to(outside, target_is_directory=True)
    os.mkfifo(workspace / "pipe")
    with pytest.raises(HTTPException) as exc:
        await room_files.publish(
            db,
            room["id"],
            name="",
            data=b"",
            operator_id="operator",
            invocation_id=invocation.id,
            path=path,
        )
    assert exc.value.status_code == 422
    assert str(tmp_path) not in str(exc.value.detail)
    assert await db.scalar(select(RoomFile.id)) is None


@pytest.mark.asyncio
async def test_output_authority_and_changed_source_are_checked_on_publish(
    db, tmp_path, monkeypatch
):
    room, invocation, workspace = await _source(db, tmp_path, monkeypatch)
    other = await rooms.create_room(db, "Foreign")
    with pytest.raises(HTTPException) as exc:
        await room_files.publish(
            db,
            other["id"],
            name="",
            data=b"",
            operator_id="operator",
            invocation_id=invocation.id,
            path="report.txt",
        )
    assert exc.value.status_code == 404
    expected = hashlib.sha256((workspace / "report.txt").read_bytes()).hexdigest()
    (workspace / "report.txt").write_text("new bytes")
    with pytest.raises(HTTPException) as exc:
        await room_files.publish(
            db,
            room["id"],
            name="",
            data=b"",
            operator_id="operator",
            invocation_id=invocation.id,
            path="report.txt",
            expected_sha256=expected,
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_artifact_revision_identity_survives_edits_restore_and_source_deletion(
    db, tmp_path, monkeypatch
):
    room, invocation, workspace = await _source(db, tmp_path, monkeypatch)
    artifact, first = await artifacts.create(
        db,
        workspace_id="a1",
        workspace_path=workspace,
        rel_path="artifacts/result.txt",
        data=b"revision one",
        source_run_id=invocation.run_id,
    )
    second = await artifacts.revise(
        db,
        artifact.id,
        workspace_path=workspace,
        data=b"revision two",
        base_revision_id=first.id,
        source_run_id=invocation.run_id,
    )
    share = await room_files.publish(
        db,
        room["id"],
        name="",
        data=b"",
        operator_id="operator",
        invocation_id=invocation.id,
        artifact_id=artifact.id,
        revision_id=first.id,
    )
    await artifacts.restore(
        db,
        artifact.id,
        workspace_path=workspace,
        revision_id=first.id,
        base_revision_id=second.id,
    )
    (workspace / "artifacts/result.txt").unlink()
    file = await room_files.get_file(db, room["id"], share["id"])
    assert room_files.read_bytes(file) == b"revision one"
    assert share["revision_id"] == first.id
    assert share["source_kind"] == "artifact_revision"
    later = await room_files.publish(
        db,
        room["id"],
        name="",
        data=b"",
        operator_id="operator",
        invocation_id=invocation.id,
        artifact_id=artifact.id,
        revision_id=second.id,
    )
    assert (
        room_files.read_bytes(await room_files.get_file(db, room["id"], later["id"]))
        == b"revision two"
    )
    artifact.workspace_id = "foreign-agent"
    await db.commit()
    with pytest.raises(HTTPException) as exc:
        await room_files.publish(
            db,
            room["id"],
            name="",
            data=b"",
            operator_id="operator",
            invocation_id=invocation.id,
            artifact_id=artifact.id,
            revision_id=first.id,
        )
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_assignment_and_retry_freeze_files_and_reject_changed_submission(
    db, tmp_path, monkeypatch
):
    room, _, _ = await _source(db, tmp_path, monkeypatch)
    await _agent(db, "a2", "Writer")
    await rooms.add_member(db, room["id"], "a2")
    share = await room_files.publish(
        db, room["id"], name="brief.txt", data=b"frozen", operator_id="operator"
    )
    calls = []

    async def start(**kwargs):
        calls.append(kwargs)
        return {"run_id": f"new-{len(calls)}", "session_id": "new-session"}

    monkeypatch.setattr("agentos.run_manager.start_run", start)
    arguments = dict(
        content="Read selected input",
        recipient_ids=["a2"],
        reply_to_message_id=None,
        client_message_id="send-once",
        operator_id="operator",
        file_ids=[share["id"]],
    )
    message = await rooms.post_message(db, room["id"], **arguments)
    replay = await rooms.post_message(db, room["id"], **arguments)
    assert replay["id"] == message["id"]
    assert len(calls) == 1
    assert base64.b64decode(calls[0]["attachments"][0].data) == b"frozen"
    assert share["sha256"] in calls[0]["text"]
    with pytest.raises(HTTPException) as exc:
        await rooms.post_message(db, room["id"], **{**arguments, "file_ids": []})
    assert exc.value.status_code == 409
    invocation = await db.get(RoomInvocation, message["invocations"][0]["id"])
    invocation.status = "failed"
    await db.commit()
    retry = await rooms.retry_invocation(
        db,
        room["id"],
        invocation.id,
        operator_id="operator",
        client_message_id="retry-once",
    )
    assert retry["files"][0]["id"] == share["id"]
    assert base64.b64decode(calls[1]["attachments"][0].data) == b"frozen"
    assert retry["retry_of_message_id"] == message["id"]


@pytest.mark.asyncio
async def test_shared_file_routes_authenticate_and_stream_bounded_bytes(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "isolated.db")
    room = await rooms.create_room(db, "Inputs")
    app = FastAPI()
    app.include_router(router)

    async def database():
        yield db

    app.dependency_overrides[get_db] = database
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = f"/api/rooms/{room['id']}/files"
        assert (await client.get(path)).status_code == 401
        app.dependency_overrides[require_operator] = lambda: SimpleNamespace(id="operator")
        response = await client.post(path + "/upload?filename=opaque.bin", content=b"\x00opaque")
        assert response.status_code == 200
        share = response.json()
        assert (await client.get(path + f"/{share['id']}/raw")).content == b"\x00opaque"
        preview = (await client.get(path + f"/{share['id']}/preview")).json()
        assert preview["kind"] == "unknown"
        assert preview["source"]["kind"] == "room_file"
        assert preview["source"]["sha256"] == share["sha256"]
        assert str(tmp_path) not in str(preview)
        monkeypatch.setattr(room_files, "MAX_FILE_BYTES", 2)
        assert (
            await client.post(path + "/upload?filename=large.bin", content=b"too large")
        ).status_code == 413
        app.dependency_overrides.pop(require_operator)
        assert (await client.get(path + f"/{share['id']}/raw")).status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit,value,name",
    [
        ("MAX_FILE_BYTES", 2, "input.bin"),
        ("MAX_IMAGE_BYTES", 2, "input.png"),
        ("MAX_ROOM_BYTES", 2, "input.bin"),
        ("MAX_ROOM_FILES", 0, "input.bin"),
    ],
)
async def test_publication_bounds_reject_before_retaining_bytes(
    db, tmp_path, monkeypatch, limit, value, name
):
    monkeypatch.setattr(settings, "db_path", tmp_path / "isolated.db")
    monkeypatch.setattr(room_files, limit, value)
    room = await rooms.create_room(db, "Bounded")
    with pytest.raises(HTTPException) as exc:
        await room_files.publish(db, room["id"], name=name, data=b"123", operator_id="operator")
    assert exc.value.status_code == 413
    assert await db.scalar(select(RoomFile.id)) is None
    assert not room_files.storage_root().exists()


@pytest.mark.asyncio
async def test_selection_bounds_and_missing_snapshot_fail_before_dispatch(
    db, tmp_path, monkeypatch
):
    room, _, _ = await _source(db, tmp_path, monkeypatch)
    share = await room_files.publish(
        db,
        room["id"],
        name="input.txt",
        data=b"123",
        operator_id="operator",
    )
    monkeypatch.setattr(room_files, "MAX_SELECTED_BYTES", 2)
    with pytest.raises(HTTPException) as exc:
        await room_files.select_files(db, room["id"], [share["id"]])
    assert exc.value.status_code == 413
    monkeypatch.setattr(room_files, "MAX_SELECTED_BYTES", 40 * 1024 * 1024)
    monkeypatch.setattr(room_files, "MAX_SELECTED_FILES", 0)
    with pytest.raises(HTTPException) as exc:
        await room_files.select_files(db, room["id"], [share["id"]])
    assert exc.value.status_code == 413
    monkeypatch.setattr(room_files, "MAX_SELECTED_FILES", 8)
    (room_files.storage_root() / room["id"] / share["id"] / "bytes").unlink()
    calls = []

    async def start(**kwargs):
        calls.append(kwargs)
        return {}

    monkeypatch.setattr("agentos.run_manager.start_run", start)
    with pytest.raises(HTTPException) as exc:
        await rooms.post_message(
            db,
            room["id"],
            content="Read this",
            recipient_ids=["a1"],
            reply_to_message_id=None,
            client_message_id="missing-once",
            operator_id="operator",
            file_ids=[share["id"]],
        )
    assert exc.value.status_code == 410
    assert calls == []


@pytest.mark.asyncio
async def test_completed_room_run_auto_shares_latest_artifact_revisions(db, tmp_path, monkeypatch):
    room, invocation, workspace = await _source(db, tmp_path, monkeypatch)
    artifact, first = await artifacts.create(
        db,
        workspace_id="a1",
        workspace_path=workspace,
        rel_path="artifacts/result.txt",
        data=b"revision one",
        source_run_id=invocation.run_id,
    )
    second = await artifacts.revise(
        db,
        artifact.id,
        workspace_path=workspace,
        data=b"revision two",
        base_revision_id=first.id,
        source_run_id=invocation.run_id,
    )
    await artifacts.create(
        db,
        workspace_id="a1",
        workspace_path=workspace,
        rel_path="artifacts/other-run.txt",
        data=b"not this run",
        source_run_id="unrelated-run",
    )

    assert await room_files.auto_share_run_outputs(invocation.run_id) == 1
    files = await room_files.list_files(db, room["id"])
    assert len(files) == 1
    assert files[0]["name"] == "result.txt"
    assert files[0]["revision_id"] == second.id
    assert files[0]["source_kind"] == "artifact_revision"
    assert files[0]["source_agent_name"] == "Researcher"
    assert files[0]["published_by"] == "room"
    assert (
        room_files.read_bytes(await room_files.get_file(db, room["id"], files[0]["id"]))
        == b"revision two"
    )

    # Idempotent — reconcile/retry passes never duplicate shares.
    assert await room_files.auto_share_run_outputs(invocation.run_id) == 0
    assert len(await room_files.list_files(db, room["id"])) == 1


@pytest.mark.asyncio
async def test_auto_share_ignores_unfinished_and_non_room_runs(db, tmp_path, monkeypatch):
    room, invocation, _ = await _source(db, tmp_path, monkeypatch)
    run = await db.get(Run, invocation.run_id)
    run.status = "running"
    await db.commit()
    assert await room_files.auto_share_run_outputs(invocation.run_id) == 0
    assert await room_files.list_files(db, room["id"]) == []
    assert await room_files.auto_share_run_outputs("no-such-run") == 0


@pytest.mark.asyncio
async def test_room_avatar_upload_serve_and_delete(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "db_path", tmp_path / "isolated.db")
    room = await rooms.create_room(db, "Avatars")
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    with pytest.raises(HTTPException) as exc:
        await rooms.set_room_avatar(db, room["id"], b"definitely not an image")
    assert exc.value.status_code == 422

    app = FastAPI()
    app.include_router(router)

    async def database():
        yield db

    app.dependency_overrides[get_db] = database
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        base = f"/api/rooms/{room['id']}/avatar"
        assert (await client.get(base)).status_code == 401
        app.dependency_overrides[require_operator] = lambda: SimpleNamespace(id="operator")
        assert (await client.get(base)).status_code == 404
        uploaded = await client.put(base, content=jpeg)
        assert uploaded.status_code == 200
        assert uploaded.json()["has_avatar"] is True
        replaced = await client.put(base, content=jpeg + b"replacement")
        assert replaced.json()["updated_at"] != uploaded.json()["updated_at"]
        assert (await client.get(base)).content == jpeg + b"replacement"
        await client.put(base, content=jpeg)
        served = await client.get(base)
        assert served.status_code == 200
        assert served.content == jpeg
        assert served.headers["content-type"].startswith("image/jpeg")
        deleted = await client.delete(base)
        assert deleted.status_code == 200
        assert deleted.json()["has_avatar"] is False
        assert (await client.get(base)).status_code == 404
        # Old file with a different extension is cleaned up on replace.
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
        assert (await client.put(base, content=png)).status_code == 200
        assert (await client.put(base, content=jpeg)).status_code == 200
        avatars = list((tmp_path / "room-avatars").iterdir())
        assert [p.suffix for p in avatars] == [".jpg"]
