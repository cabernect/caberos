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

from .db import async_session_factory, init_db, retry_locked_transaction
from .models.agent import Agent, AgentVersion
from .models.capability import Capability
from .models.operator import Operator

DEFAULTS_DIR = Path(__file__).parent / "defaults"


async def seed_operator_if_needed() -> None:
    """Create the default admin operator if none exists. Called on startup."""
    async with async_session_factory() as db:

        async def _seed() -> None:
            # Re-check inside the retry — a lock rollback discards staged rows.
            result = await db.execute(select(Operator).where(Operator.username == "admin"))
            if result.scalar_one_or_none() is None:
                password_hash = bcrypt.hashpw(b"admin", bcrypt.gensalt()).decode()
                operator = Operator(
                    username="admin", password_hash=password_hash, must_change_password=True
                )
                db.add(operator)
                await db.commit()
                print("Created default operator: admin/admin (change password on first login)")

        await retry_locked_transaction(_seed, db, "seed operator")


async def seed_default_agents() -> None:
    """Create default agents from YAML files in agentos/defaults/ if they don't exist."""
    yaml_files = sorted(DEFAULTS_DIR.glob("*.yaml"))
    if not yaml_files:
        print(f"[seed] WARNING: no default agent YAMLs found in {DEFAULTS_DIR}")
        return

    from .config_schema import AgentConfig

    # Parse YAML once outside the transaction — the op only does DB work.
    entries: list[tuple[AgentConfig, str]] = []
    for yaml_path in yaml_files:
        # encoding is explicit: without it Windows reads these as
        # cp1252 and the em-dashes in soul/persona reach the model
        # as mojibake.
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
        if not data.get("id"):
            continue
        config = AgentConfig.from_dict(data)
        config_json = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)
        entries.append((config, config_json))

    async with async_session_factory() as db:

        async def _seed() -> list[str]:
            # Re-check existence inside the retry — a lock rollback discards
            # all staged agent/version rows, so the whole loop re-runs.
            created: list[str] = []
            for config, config_json in entries:
                result = await db.execute(select(Agent).where(Agent.id == config.id))
                if result.scalar_one_or_none() is not None:
                    continue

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
                created.append(f"{config.id} ({config.name})")
            await db.commit()
            return created

        for label in await retry_locked_transaction(_seed, db, "seed default agents"):
            print(f"Created default agent: {label}")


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

        async def _notify() -> None:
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

        await retry_locked_transaction(_notify, db, "builder template notice")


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

        caps = list(registry.list_all())

        async def _seed_caps() -> list[str]:
            seeded: list[str] = []
            for cap in caps:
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
                    seeded.append(cap.name)
            await db.commit()
            return seeded

        for name in await retry_locked_transaction(_seed_caps, db, "seed capabilities"):
            print(f"Seeded capability: {name}")

        # Seed default agents
        await seed_default_agents()

        print("Seed complete.")


if __name__ == "__main__":
    import asyncio

    asyncio.run(seed())
