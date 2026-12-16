"""v0.2.10 W1.7 — default-builder template drift detection, consent-path
upgrade semantics and fresh-seed behavior."""

from pathlib import Path

import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from agentos.agent_service import create_agent, get_active_config
from agentos.auth import require_operator
from agentos.builder_template import (
    apply_template_update,
    load_builder_template,
    template_update_status,
)
from agentos.capabilities.builtin import register_builtin_capabilities
from agentos.capabilities.catalog import is_capability_granted
from agentos.capabilities.registry import registry
from agentos.config_schema import AgentConfig, CapabilityGrant, ModelConfig
from agentos.db import get_db
from agentos.main import app
from agentos.models.operator import Operator


@pytest.fixture(autouse=True)
def _setup_caps():
    registry._caps.clear()
    register_builtin_capabilities()
    yield
    registry._caps.clear()


@pytest.fixture
async def client(db):
    async def fake_operator():
        return Operator(id="test-operator", username="test", password_hash="x")

    app.dependency_overrides[require_operator] = fake_operator
    app.dependency_overrides[get_db] = lambda: db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as http:
        yield http
    app.dependency_overrides.clear()


def _legacy_builder() -> AgentConfig:
    """The pre-v0.2.10 default: capabilities omitted (legacy all-tools),
    YAML-copy instructions."""
    return AgentConfig(
        id="agent-builder",
        name="AgentBuilder",
        model=ModelConfig(provider_id="prov-1", name="gpt-test"),
        soul="old soul",
        persona="old persona",
        task="old yaml-copy task",
        capabilities=None,
    )


class TestTemplateLoad:
    def test_shipped_template_is_valid_and_has_creation_grants(self):
        template = load_builder_template()
        assert template.id == "agent-builder"
        names = {g.name for g in template.capabilities or []}
        assert {"agent_discover", "agent_propose", "agent_create"} <= names
        # New defaults never use the legacy omitted-as-all shape.
        assert template.capabilities is not None

    def test_shipped_yaml_teaches_reviewed_creation_not_yaml_copy(self):
        raw = yaml.safe_load(
            (Path(__file__).parent.parent / "src/agentos/defaults/agent-builder.yaml").read_text()
        )
        assert "agent_propose" in raw["task"]
        assert "Import YAML" not in raw["task"]


class TestStatus:
    def test_legacy_builder_shows_missing_caps_and_stale_instructions(self):
        status = template_update_status(_legacy_builder())
        assert status["available"] is True
        assert "agent_create" in status["missing_capabilities"]
        assert status["instructions_stale"] is True
        # The legacy omitted-as-all shape must be disclosed — applying
        # converts it to explicit grants.
        assert status["legacy_all_tools"] is True

    def test_current_template_has_no_update_available(self):
        template = load_builder_template()
        template.model = ModelConfig(provider_id="prov-1", name="gpt-test")
        status = template_update_status(template)
        assert status["available"] is False

    def test_customized_explicit_builder_not_legacy(self):
        config = _legacy_builder()
        config.capabilities = [CapabilityGrant(name="read_file")]
        status = template_update_status(config)
        assert status["legacy_all_tools"] is False
        assert status["available"] is True


class TestApply:
    def test_apply_adds_grants_and_preserves_customizations(self):
        config = _legacy_builder()
        config.workspace = "/tmp/custom-ws"
        updated = apply_template_update(config)
        # Custom identity/provider/workspace survive untouched.
        assert updated.soul == "old soul"
        assert updated.task == "old yaml-copy task"
        assert updated.model.provider_id == "prov-1"
        assert updated.workspace == "/tmp/custom-ws"
        assert is_capability_granted(updated, "agent_create")
        # The creation grant keeps its approval requirement.
        grant = next(g for g in updated.capabilities or [] if g.name == "agent_create")
        assert grant.require_approval is True

    def test_refresh_instructions_replaces_identity_text(self):
        updated = apply_template_update(_legacy_builder(), refresh_instructions=True)
        template = load_builder_template()
        assert updated.task == template.task
        assert updated.soul == template.soul

    def test_repeat_apply_is_a_noop(self):
        once = apply_template_update(_legacy_builder())
        twice = apply_template_update(once)
        assert {g.name for g in twice.capabilities or []} == {
            g.name for g in once.capabilities or []
        }


class TestAPI:
    async def test_status_and_apply_roundtrip(self, client, db):
        await create_agent(db, _legacy_builder())

        status = (await client.get("/api/agents/agent-builder/template-update")).json()
        assert status["available"] is True

        applied = await client.post(
            "/api/agents/agent-builder/template-update", json={"refresh_instructions": True}
        )
        assert applied.status_code == 200
        assert applied.json()["changed"] is True
        assert applied.json()["version"] == 2

        after = await get_active_config(db, "agent-builder")
        assert after is not None
        assert is_capability_granted(after, "agent_create")
        assert after.model.provider_id == "prov-1"  # custom model preserved
        template = load_builder_template()
        assert after.task == template.task

        # Second apply is a no-op — no version churn on repeat setup.
        again = await client.post("/api/agents/agent-builder/template-update", json={})
        assert again.json()["changed"] is False

    async def test_other_agents_have_no_template(self, client, db):
        await create_agent(
            db,
            AgentConfig(id="caber", name="Caber", model=ModelConfig(provider_id="p", name="m")),
        )
        response = await client.get("/api/agents/caber/template-update")
        assert response.status_code == 404


class TestFreshSeed:
    async def test_fresh_seed_uses_new_template(self, db):
        """seed_default_agents writes the refreshed config for new installs."""
        import json as jsonlib

        from sqlalchemy import select

        from agentos.db import async_session_factory
        from agentos.models.agent import Agent, AgentVersion
        from agentos.seed import seed_default_agents

        await seed_default_agents()
        async with async_session_factory() as session:
            agent = await session.scalar(select(Agent).where(Agent.id == "agent-builder"))
            assert agent is not None
            version = await session.scalar(
                select(AgentVersion).where(AgentVersion.id == agent.active_version_id)
            )
            config = AgentConfig.from_dict(jsonlib.loads(version.config))
            names = {g.name for g in config.capabilities or []}
            assert "agent_create" in names
            assert "agent_propose" in config.task


def _builder_with_grants(grants: list[CapabilityGrant]) -> AgentConfig:
    return AgentConfig(
        id="agent-builder",
        name="AgentBuilder",
        model=ModelConfig(provider_id="prov-1", name="gpt-test"),
        soul="old soul",
        persona="old persona",
        task="old yaml-copy task",
        capabilities=grants,
    )


class TestReviewFixes:
    """Regression tests for PR #132 review findings."""

    def test_disabled_grant_replaced_in_place_not_duplicated(self):
        """P2: a disabled agent_create must not end up shadowed by a twin."""
        config = _builder_with_grants(
            [CapabilityGrant(name="agent_create", enabled=False, require_approval=False)]
        )
        updated = apply_template_update(config)
        matches = [g for g in updated.capabilities or [] if g.name == "agent_create"]
        assert len(matches) == 1
        assert matches[0].enabled is True

    def test_repeated_apply_is_noop(self):
        """P2: applying twice yields an identical config the second time."""
        once = apply_template_update(_legacy_builder())
        twice = apply_template_update(once)
        assert once.to_dict() == twice.to_dict()

    def test_existing_grants_survive_alongside_replacement(self):
        config = _builder_with_grants(
            [
                CapabilityGrant(name="read_file", enabled=True),
                CapabilityGrant(name="agent_create", enabled=False),
            ]
        )
        updated = apply_template_update(config)
        names = [g.name for g in updated.capabilities or []]
        assert names.count("read_file") == 1
        assert names.count("agent_create") == 1
