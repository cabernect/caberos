"""Provider management API routes (D39, D40).

Providers are first-class configured entities. Keys are encrypted at rest,
never returned in plaintext. Model discovery is dynamic where available
(OpenAI, Google, Ollama), free-text fallback otherwise (Anthropic).
"""

import json
import logging
import uuid
from datetime import UTC
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..agent_service import get_active_config, save_agent
from ..auth import require_operator
from ..db import get_db, retry_locked_transaction
from ..harness.litellm_adapter import LiteLLMAdapter
from ..models.agent import Agent
from ..models.operator import Operator, OperatorAuditLog
from ..models.provider import Provider
from ..notifications import create_notification
from ..providers.search import search_provider
from ..providers.search_endpoints import SELF_HOSTED, validate_self_hosted
from ..providers.service_types import SEARCH_PROVIDER_TYPES, SERVICE_PROVIDER_TYPES, provider_scope
from ..secret_store import decrypt, encrypt

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/providers", tags=["providers"])


def classify_provider_error(error: str) -> tuple[str, str]:
    message = error.lower()
    if "429" in message or "rate limit" in message or "too many requests" in message:
        return "rate_limit", "The provider rate limit was reached. Wait and try again."
    if any(
        term in message
        for term in ("401", "403", "unauthorized", "invalid api key", "authentication")
    ):
        return "authentication", "Check the provider credentials in Settings."
    if any(term in message for term in ("timeout", "timed out", "connection", "ssl", "dns")):
        return "network", "Check your network connection and provider endpoint."
    return "internal", "The provider returned an unexpected error. Check the gateway logs."


class ProviderCreate(BaseModel):
    name: str
    type: str  # openai, anthropic, google, ollama, azure, ...
    api_key: SecretStr | None = None
    base_url: str | None = None
    org_id: str | None = None
    extra_params: dict | None = None
    # Per-type extra credentials (azure api_version, bedrock aws_*).
    # Encrypted at rest — secrets never belong in plaintext extra_params.
    credentials: dict[str, str] | None = None


class ProviderUpdate(BaseModel):
    name: str | None = None
    api_key: SecretStr | None = None
    remove_api_key: bool = False  # blank/omitted input preserves the stored key
    base_url: str | None = None
    org_id: str | None = None
    extra_params: dict | None = None
    # Per-key merge: non-empty value sets, "" deletes, absent key unchanged.
    credentials: dict[str, str] | None = None


class ProviderOut(BaseModel):
    id: str
    name: str
    type: str
    scope: Literal["model", "search", "speech"] = "model"
    has_key: bool
    base_url: str | None = None
    org_id: str | None = None
    extra_params: dict = {}
    custom_models: list[str] = []
    # Credential key NAMES only — values never leave the encrypted blob.
    credential_fields: list[str] = []

    @classmethod
    def from_model(cls, p: Provider) -> "ProviderOut":
        credential_fields: list[str] = []
        if p.encrypted_credentials:
            try:
                credential_fields = sorted(json.loads(decrypt(p.encrypted_credentials)))
            except Exception:
                credential_fields = []
        return cls(
            id=p.id,
            name=p.name,
            type=p.type,
            scope=provider_scope(p.type),
            has_key=p.encrypted_key is not None,
            base_url=p.base_url,
            org_id=p.org_id,
            extra_params=json.loads(p.extra_params) if p.extra_params else {},
            custom_models=json.loads(p.custom_models) if p.custom_models else [],
            credential_fields=credential_fields,
        )


class SearchTestIn(BaseModel):
    consent: bool = False


@router.post("/{provider_id}/test-search")
async def test_search_provider(
    provider_id: str,
    data: SearchTestIn,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not data.consent:
        raise HTTPException(
            status_code=422, detail="Explicit consent is required for a remote test."
        )
    provider = await db.get(Provider, provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    if provider.type not in SEARCH_PROVIDER_TYPES:
        raise HTTPException(status_code=422, detail="This provider has no search test adapter.")
    result = await search_provider(provider, "CaberOS connection test", 1)

    async def _audit() -> None:
        # The network call already returned — this op is DB-only. Re-add the
        # audit row inside the retry since a lock rollback discards it.
        db.add(
            OperatorAuditLog(
                operator_id=operator.id,
                action="provider.search_test",
                target=json.dumps(
                    {
                        "provider_id": provider.id,
                        "ok": "error" not in result,
                        "service_usage": result.get("service_usage"),
                    }
                ),
            )
        )
        await db.commit()

    await retry_locked_transaction(_audit, db, "provider search test audit")
    return {
        "ok": "error" not in result,
        "error": result.get("error"),
        "service_usage": result.get("service_usage"),
    }


class ModelInfo(BaseModel):
    id: str
    name: str
    supports_vision: bool = False
    supports_thinking: bool = False
    thinking_efforts: list[str] = []
    max_context_tokens: int | None = None
    context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    # W11 additive fields — optional so older rows stay valid.
    display_name: str | None = None
    availability: str | None = None  # available | unavailable | unknown
    lifecycle: str | None = None
    provenance: dict | None = None
    pricing: dict | None = None
    revision: int | None = None
    snapshot_revision: str | None = None
    discovery_error: str | None = None
    stale: bool | None = None
    last_confirmed_at: str | None = None
    # Declared catalog identity (user-set mapping for alias providers like
    # azure deployments) — ids only when explicitly mapped.
    catalog_provider_id: str | None = None
    catalog_model_id: str | None = None
    catalog_mapping_explicit: bool = False
    # Consumer gate — "chat" or "media". Discovery reports every model the
    # provider lists; pickers filter on this instead of id patterns.
    model_kind: str | None = None
    output_modalities: list[str] | None = None


@router.get("")
async def list_providers(
    scope: Literal["model", "search", "speech", "all"] = "model",
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> list[ProviderOut]:
    result = await db.execute(select(Provider).order_by(Provider.name))
    return [
        ProviderOut.from_model(p)
        for p in result.scalars().all()
        if scope == "all" or provider_scope(p.type) == scope
    ]


@router.post("")
async def create_provider(
    data: ProviderCreate,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> ProviderOut:
    base_url, extra_params = data.base_url, data.extra_params or {}
    if data.type in SERVICE_PROVIDER_TYPES:
        if (
            data.org_id
            or data.credentials
            or (data.type != SELF_HOSTED and (base_url or extra_params))
        ):
            raise HTTPException(
                status_code=422,
                detail="Service providers use fixed endpoints. "
                "Only self-hosted Firecrawl accepts a server URL.",
            )
        if data.type == SELF_HOSTED:
            try:
                base_url, extra_params = validate_self_hosted(base_url, extra_params)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from None
    credentials = {k: v for k, v in (data.credentials or {}).items() if v}
    api_key = data.api_key.get_secret_value().strip() if data.api_key else ""
    provider_id = str(uuid.uuid4())

    async def _create() -> Provider:
        # Re-stage inside the retry — a lock rollback discards pending rows.
        created = Provider(
            id=provider_id,
            name=data.name,
            type=data.type,
            encrypted_key=encrypt(api_key) if api_key else None,
            encrypted_credentials=(encrypt(json.dumps(credentials)) if credentials else None),
            base_url=base_url,
            org_id=data.org_id,
            extra_params=json.dumps(extra_params),
        )
        db.add(created)
        db.add(
            OperatorAuditLog(operator_id=operator.id, action="provider.create", target=created.id)
        )
        await db.commit()
        return created

    provider = await retry_locked_transaction(_create, db, "create provider")
    await db.refresh(provider)
    from ..providers.model_catalog import schedule_provider_refresh

    if provider_scope(provider.type) == "model":
        schedule_provider_refresh(provider.id)
    return ProviderOut.from_model(provider)


@router.get("/{provider_id}")
async def get_provider(
    provider_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> ProviderOut:
    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    return ProviderOut.from_model(provider)


@router.put("/{provider_id}")
async def update_provider(
    provider_id: str,
    data: ProviderUpdate,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> ProviderOut:
    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    api_key = data.api_key.get_secret_value().strip() if data.api_key else ""
    if data.remove_api_key and api_key:
        raise HTTPException(status_code=422, detail="Replace or remove the key, not both.")

    async def _update() -> Provider:
        # Re-fetch inside the retry — a lock rollback expires ORM state and
        # discards the mutations, so fetch + validate + write all re-apply.
        row = await db.get(Provider, provider_id, populate_existing=True)
        if row is None:
            raise HTTPException(status_code=404, detail="Provider not found")

        self_hosted_config = None
        if row.type in SERVICE_PROVIDER_TYPES:
            if (
                data.org_id is not None
                or data.credentials is not None
                or (
                    row.type != SELF_HOSTED
                    and (data.base_url is not None or data.extra_params is not None)
                )
            ):
                raise HTTPException(
                    status_code=422,
                    detail="Cloud search connections accept name and key changes only.",
                )
            if row.type == SELF_HOSTED:
                new_url = data.base_url if data.base_url is not None else row.base_url
                changed_url = new_url != row.base_url
                options = (
                    data.extra_params
                    if data.extra_params is not None
                    else ({} if changed_url else json.loads(row.extra_params or "{}"))
                )
                try:
                    self_hosted_config = validate_self_hosted(new_url, options)
                except ValueError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from None
        if data.name is not None:
            row.name = data.name
        if data.remove_api_key:
            row.encrypted_key = None
        elif api_key:
            row.encrypted_key = encrypt(api_key)
        if data.base_url is not None:
            row.base_url = data.base_url
        if data.org_id is not None:
            row.org_id = data.org_id
        if data.extra_params is not None:
            row.extra_params = json.dumps(data.extra_params)
        if self_hosted_config is not None:
            row.base_url, options = self_hosted_config
            row.extra_params = json.dumps(options)
        if data.credentials is not None:
            # Per-key merge — blank edit fields keep the stored value, an
            # explicit "" deletes the key, absent keys are untouched.
            creds: dict[str, str] = {}
            if row.encrypted_credentials:
                try:
                    creds = json.loads(decrypt(row.encrypted_credentials))
                except Exception:
                    creds = {}
            for k, v in data.credentials.items():
                if v:
                    creds[k] = v
                else:
                    creds.pop(k, None)
            row.encrypted_credentials = encrypt(json.dumps(creds)) if creds else None

        db.add(OperatorAuditLog(operator_id=operator.id, action="provider.update", target=row.id))
        await db.commit()
        return row

    provider = await retry_locked_transaction(_update, db, "update provider")
    await db.refresh(provider)
    from ..providers.model_catalog import schedule_provider_refresh

    if provider_scope(provider.type) == "model":
        schedule_provider_refresh(provider.id)
    return ProviderOut.from_model(provider)


@router.delete("/{provider_id}")
async def delete_provider(
    provider_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    # Find all agents whose active config references this provider.
    # Clear their model config so they don't point to a deleted provider.
    affected_agents: list[str] = []
    agent_result = await db.execute(select(Agent))
    for agent in agent_result.scalars().all():
        config = await get_active_config(db, agent.id)
        if config and config.model.provider_id == provider_id:
            config.model.provider_id = ""
            config.model.name = ""
            await save_agent(db, config)
            affected_agents.append(agent.id)

    async def _delete() -> None:
        # Re-fetch inside the retry — a lock rollback expires ORM state.
        row = await db.get(Provider, provider_id, populate_existing=True)
        if row is not None:
            await db.delete(row)
        await db.commit()

    await retry_locked_transaction(_delete, db, "delete provider")
    return {"status": "deleted", "affected_agents": affected_agents}


async def _require_model_connection(
    provider_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> None:
    provider = await db.get(Provider, provider_id)
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    if provider_scope(provider.type) != "model":
        raise HTTPException(status_code=422, detail="This is a tool service, not a model provider.")


@router.get("/{provider_id}/models", dependencies=[Depends(_require_model_connection)])
async def list_models(
    provider_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Local resolved offerings (D40) — never fetches, never validates.

    Populated by the scheduled/explicit discovery path; a provider with
    no discovery yet reports unknown availability rather than a fake
    empty list.
    """
    from ..providers.catalog import get_catalog_snapshot
    from ..providers.model_catalog import (
        list_offerings,
        model_kind,
        provider_refresh_in_progress,
    )

    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    offerings = await list_offerings(db, provider_id)
    by_id = {o.model_id: o for o in offerings}
    custom = json.loads(provider.custom_models) if provider.custom_models else []
    # Custom names without an offering yet surface as unknown too.

    # Snapshot freshness gate — a stale active pointer still serves, but
    # the UI should show it as aged, not live.
    snapshot = get_catalog_snapshot()
    snapshot_status = snapshot.status()
    snapshot_sha = snapshot_status.get("revision")
    fetched_at = snapshot_status.get("fetched_at")
    snapshot_stale = None
    if fetched_at:
        try:
            from datetime import datetime

            snapshot_stale = (
                datetime.now(UTC) - datetime.fromisoformat(fetched_at)
            ).total_seconds() >= 86400
        except Exception:
            snapshot_stale = None

    models: list[ModelInfo] = []
    for offering in offerings:
        resolved = json.loads(offering.resolved_json or "{}")
        prov = resolved.pop("provenance", {}) or {}
        modalities = resolved.get("modalities")
        outputs = (
            list(modalities.get("output") or [])
            if isinstance(modalities, dict) and modalities.get("output")
            else None
        )
        models.append(
            ModelInfo(
                id=offering.model_id,
                name=offering.model_id,  # exact request id — never a display alias
                display_name=resolved.get("display_name"),
                supports_vision=resolved.get("supports_vision", False),
                supports_thinking=resolved.get("supports_thinking", False),
                thinking_efforts=resolved.get("thinking_efforts", []),
                max_context_tokens=resolved.get("max_context_tokens"),
                context_window_tokens=resolved.get("context_window_tokens"),
                max_output_tokens=resolved.get("max_output_tokens"),
                availability=offering.discovery_state,
                lifecycle=resolved.get("lifecycle"),
                provenance=prov or None,
                pricing=resolved.get("pricing"),
                revision=offering.revision,
                snapshot_revision=offering.snapshot_revision or None,
                discovery_error=offering.discovery_error,
                stale=snapshot_stale,
                last_confirmed_at=(
                    offering.discovered_at.isoformat() if offering.discovered_at else None
                ),
                catalog_provider_id=(
                    offering.catalog_provider_id if offering.catalog_mapping_explicit else None
                ),
                catalog_model_id=(
                    offering.catalog_model_id if offering.catalog_mapping_explicit else None
                ),
                catalog_mapping_explicit=bool(offering.catalog_mapping_explicit),
                model_kind=model_kind(offering.model_id, outputs),
                output_modalities=outputs,
            )
        )
    for name in custom:
        if name not in by_id:
            models.append(
                ModelInfo(
                    id=name,
                    name=name,
                    availability="unknown",
                    model_kind=model_kind(name, None),
                )
            )

    # Composite revision: snapshot SHA + provider config fingerprint +
    # summed row revisions — a collision on max(row.rev) can't hide a
    # snapshot or config change.
    import hashlib as _hashlib

    rev_material = "|".join(
        [
            str(snapshot_sha or "none"),
            provider.type or "",
            provider.base_url or "",
            ",".join(f"{o.model_id}:{o.revision}" for o in offerings),
        ]
    )
    return {
        "discovery": "dynamic",
        "models": models,
        "revision": _hashlib.sha256(rev_material.encode()).hexdigest(),
        "fetched_at": fetched_at,
        "snapshot_revision": snapshot_sha,
        "refresh_in_progress": provider_refresh_in_progress(provider_id),
    }


@router.get("/{provider_id}/catalog-models", dependencies=[Depends(_require_model_connection)])
async def list_catalog_models(
    provider_id: str,
    catalog_provider: str | None = None,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Candidate catalog identities for declaring an offering's mapping.

    Alias providers (azure deployments, bedrock inference profiles) carry
    operator-chosen names, never model ids — the operator declares which
    catalog model the name actually serves. Local snapshot read only.
    """
    from ..providers.catalog import get_catalog_snapshot
    from ..providers.catalog_policy import default_catalog_provider, project_model

    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    snapshot = get_catalog_snapshot()
    providers = [
        {"id": pid, "name": info["name"], "models": info["models"]}
        for pid, info in sorted(snapshot.providers().items())
    ]
    selected = catalog_provider or default_catalog_provider(provider.type)
    models = []
    if selected:
        for mid, raw in snapshot.models(selected).items():
            projected = project_model(raw)
            modalities = projected.get("modalities")
            models.append(
                {
                    "id": mid,
                    "name": projected.get("display_name") or mid,
                    "context_window_tokens": projected.get("context_window_tokens"),
                    "supports_thinking": projected.get("supports_thinking"),
                    "supports_vision": projected.get("supports_vision"),
                    "output_modalities": (
                        modalities.get("output") if isinstance(modalities, dict) else None
                    ),
                }
            )
        models.sort(key=lambda m: m["id"])
    return {
        "catalog_provider_id": selected,
        "providers": providers,
        "models": models,
    }


@router.post("/{provider_id}/models/refresh", dependencies=[Depends(_require_model_connection)])
async def refresh_models(
    provider_id: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Explicit provider discovery — schedules the bounded job."""
    from ..providers.model_catalog import schedule_provider_refresh

    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Provider not found")
    schedule_provider_refresh(provider_id)
    return {"scheduled": True}


class ModelMetadataIn(BaseModel):
    fields: dict = {}
    catalog_provider_id: str | None = None
    catalog_model_id: str | None = None
    clear_catalog_mapping: bool = False


@router.put(
    "/{provider_id}/models/{model_name:path}/metadata",
    dependencies=[Depends(_require_model_connection)],
)
async def set_model_metadata(
    provider_id: str,
    model_name: str,
    body: ModelMetadataIn,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Operator-declared overrides + explicit catalog mapping.

    Overrides are validated per field — invalid values 400, they never
    coerce into model facts. The mapping is the only way a non-official
    provider claims a catalog offering.
    """
    from ..providers.model_catalog import update_override

    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    async def _save() -> Any:
        # update_override re-runs its stored-offering read + merge inside
        # the op, so a lock rollback re-stages the upsert cleanly.
        offering = await update_override(
            db,
            provider_id,
            model_name,
            body.fields,
            catalog_provider_id=body.catalog_provider_id,
            catalog_model_id=body.catalog_model_id,
            clear_catalog_mapping=body.clear_catalog_mapping,
        )
        await db.commit()
        return offering

    try:
        offering = await retry_locked_transaction(_save, db, "set model metadata")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    resolved = json.loads(offering.resolved_json or "{}")
    return {"resolved": resolved, "revision": offering.revision}


async def _pick_probe_model(db: AsyncSession, provider_id: str) -> str | None:
    """Cheapest tool-capable, non-deprecated catalog model for a key probe.

    The probe's job is proving the key completes a real call — a cheap
    tool-capable text model exercises the same endpoint shape agent runs
    use, instead of whatever happens to sort first alphabetically.
    """
    from ..providers.model_catalog import list_offerings

    best: tuple[float, float, str] | None = None
    first_id: str | None = None
    # list_offerings (not the raw table) — catalog/custom models are virtual
    # views materialized per provider, so a fresh provider has no stored rows.
    for offering in await list_offerings(db, provider_id):
        if first_id is None:
            first_id = offering.model_id
        resolved = json.loads(offering.resolved_json or "{}")
        if resolved.get("lifecycle") == "deprecated" or resolved.get("tool_call") is not True:
            continue
        pricing = resolved.get("pricing") or {}
        input_price = pricing.get("input")
        if not isinstance(input_price, (int, float)):
            continue
        candidate = (float(input_price), float(pricing.get("output") or 0), offering.model_id)
        if best is None or candidate < best:
            best = candidate
    return best[2] if best else first_id


@router.post("/{provider_id}/validate", dependencies=[Depends(_require_model_connection)])
async def validate_model(
    provider_id: str,
    body: dict,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Validate a model config with a cheap 1-token completion (D40)."""
    model_name = body.get("model_name") or await _pick_probe_model(db, provider_id)
    if not model_name:
        raise HTTPException(status_code=400, detail="model_name is required")

    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    adapter = LiteLLMAdapter(db)
    try:
        await adapter.validate_model(provider_id, model_name)
        return {"valid": True, "probed_model": model_name}
    except Exception as error:
        log.exception("Provider model validation failed for provider %s", provider.id)
        error_type, guidance = classify_provider_error(str(error))
        # Scalars captured before the network call — the provider row may be
        # expired by a lock rollback inside the op.
        provider_name = provider.name
        provider_pk = provider.id

        async def _notify() -> None:
            await create_notification(
                db,
                notification_type=f"provider_{error_type}",
                severity="error",
                title=f"Provider {error_type.replace('_', ' ')}: {provider_name}",
                message=guidance,
                action_path="/settings",
                entity_id=provider_pk,
            )
            await db.commit()

        await retry_locked_transaction(_notify, db, "provider validation notification")
        return {"valid": False, "error": guidance, "probed_model": model_name}


class CustomModelIn(BaseModel):
    model_name: str


@router.post("/{provider_id}/models", dependencies=[Depends(_require_model_connection)])
async def add_custom_model(
    provider_id: str,
    body: CustomModelIn,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Add a custom model name to a provider (for providers without discovery)."""
    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    name = body.model_name.strip()

    async def _save() -> list:
        # Re-fetch + re-merge inside the retry — a lock rollback expires ORM
        # state and discards the pending custom_models write.
        row = await db.get(Provider, provider_id, populate_existing=True)
        if row is None:
            raise HTTPException(status_code=404, detail="Provider not found")
        models = json.loads(row.custom_models) if row.custom_models else []
        if name and name not in models:
            models.append(name)
            row.custom_models = json.dumps(models)
            await db.commit()
        return models

    models = await retry_locked_transaction(_save, db, "add custom model")
    return {"custom_models": models}


@router.delete(
    "/{provider_id}/models/{model_name:path}", dependencies=[Depends(_require_model_connection)]
)
async def remove_custom_model(
    provider_id: str,
    model_name: str,
    operator: Operator = Depends(require_operator),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Remove a custom model from a provider."""
    result = await db.execute(select(Provider).where(Provider.id == provider_id))
    provider = result.scalar_one_or_none()
    if provider is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    async def _save() -> list:
        # Re-fetch + re-merge inside the retry — a lock rollback expires ORM
        # state and discards the pending custom_models write.
        row = await db.get(Provider, provider_id, populate_existing=True)
        if row is None:
            raise HTTPException(status_code=404, detail="Provider not found")
        models = json.loads(row.custom_models) if row.custom_models else []
        if model_name in models:
            models.remove(model_name)
            row.custom_models = json.dumps(models)
            await db.commit()
        return models

    models = await retry_locked_transaction(_save, db, "remove custom model")
    return {"custom_models": models}
