"""Seed script — creates default operator, capability registry, and default agents.

Default agent configs live as YAML files in `agentos/defaults/*.yaml`.
Capability definitions come from the runtime registry (capabilities/builtin.py),
so there's a single source of truth — no duplicated definitions here.

Run via: uv run python -m agentos.seed
"""

import json
from pathlib import Path

import bcrypt
import yaml
from sqlalchemy import select

from .db import async_session_factory, init_db
from .models.agent import Agent, AgentVersion
from .models.capability import Capability
from .models.operator import Operator

DEFAULTS_DIR = Path(__file__).parent / "defaults"


async def seed_operator_if_needed() -> None:
    """Create the default admin operator if none exists. Called on startup."""
    async with async_session_factory() as db:
        result = await db.execute(select(Operator).where(Operator.username == "admin"))
        if result.scalar_one_or_none() is None:
            password_hash = bcrypt.hashpw(b"admin", bcrypt.gensalt()).decode()
            operator = Operator(
                username="admin", password_hash=password_hash, must_change_password=True
            )
            db.add(operator)
            await db.commit()
            print("Created default operator: admin/admin (change password on first login)")


async def seed_default_agents() -> None:
    """Create default agents from YAML files in agentos/defaults/ if they don't exist."""
    from .config_schema import AgentConfig

    yaml_files = sorted(DEFAULTS_DIR.glob("*.yaml"))
    if not yaml_files:
        print(f"[seed] WARNING: no default agent YAMLs found in {DEFAULTS_DIR}")
        return

    async with async_session_factory() as db:
        for yaml_path in yaml_files:
            # encoding is explicit: without it Windows reads these as
            # cp1252 and the em-dashes in soul/persona reach the model
            # as mojibake.
            data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
            agent_id = data.get("id", "")
            if not agent_id:
                continue

            # Skip if agent already exists
            result = await db.execute(select(Agent).where(Agent.id == agent_id))
            if result.scalar_one_or_none() is not None:
                continue

            config = AgentConfig.from_dict(data)
            config_json = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)

            agent = Agent(id=config.id, name=config.name, enabled=True)
            db.add(agent)
            await db.flush()

            version = AgentVersion(
                agent_id=config.id,
                version_number=1,
                config=config_json,
                is_active=True,
            )
            db.add(version)
            await db.flush()

            agent.active_version_id = version.id
            await db.flush()
            print(f"Created default agent: {config.id} ({config.name})")

        await db.commit()


async def notify_builder_template_update() -> None:
    """One operator-visible notice when the installed agent-builder predates
    the shipped creation template. event_id dedups across restarts; once the
    operator applies the upgrade the grants exist and this goes quiet."""
    from .agent_service import get_active_config
    from .builder_template import TEMPLATE_REVISION, template_update_status
    from .capabilities.builtin import register_builtin_capabilities
    from .notifications import create_notification

    register_builtin_capabilities()
    async with async_session_factory() as db:
        config = await get_active_config(db, "agent-builder")
        if config is None:
            return  # operator deleted the builder — nothing to upgrade
        status = template_update_status(config)
        if not status["available"]:
            return
        await create_notification(
            db,
            notification_type="builder_template_update",
            severity="info",
            title="AgentBuilder template update available",
            message=(
                "The v0.2.10 AgentBuilder template adds reviewed agent creation "
                "(discover → propose → create). Open the agent's settings to "
                "review and apply — custom settings are preserved."
            ),
            action_path="/agents",
            entity_id="agent-builder",
            entity_type="agent",
            event_id=f"builder_template_update:agent-builder:{TEMPLATE_REVISION}",
        )
        await db.commit()


async def seed() -> None:
    await init_db()

    # Register built-in capabilities in the runtime registry (single source of truth)
    from .capabilities.builtin import register_builtin_capabilities

    register_builtin_capabilities()

    async with async_session_factory() as db:
        # Seed default operator
        await seed_operator_if_needed()

        # Seed capabilities from the runtime registry (no duplication)
        from .capabilities.registry import registry

        for cap in registry.list_all():
            result = await db.execute(select(Capability).where(Capability.name == cap.name))
            if result.scalar_one_or_none() is None:
                db.add(
                    Capability(
                        name=cap.name,
                        kind=cap.kind,
                        description=cap.description,
                        parameters_schema=json.dumps(cap.parameters_schema),
                        egress=cap.egress,
                        require_approval=cap.require_approval,
                        subject_scoped=cap.subject_scoped,
                    )
                )
                print(f"Seeded capability: {cap.name}")

        await db.commit()

        # Seed default agents
        await seed_default_agents()

        print("Seed complete.")


if __name__ == "__main__":
    import asyncio

    asyncio.run(seed())
