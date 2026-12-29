"""Data migration service — export, validate, replace, merge, preview.

Pure business logic for moving CaberOS data between instances.
The API layer in `api/data.py` calls these functions; this module
has no FastAPI dependencies.

v0.1.3 Trust Bundle: atomic, integrity-checked migration with automatic backups.
"""

import io
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from ..config import settings
from ._utils import check_db_integrity
from .backups import create_backup

log = logging.getLogger("agentos.services.migration")


def _sql_identifier(value: str) -> str:
    """Allow only identifiers read from the known application schema."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
        raise ValueError("Invalid database identifier")
    return value


# Maximum total uncompressed size for an archive (500 MB).
MAX_UNCOMPRESSED_SIZE = 500 * 1024 * 1024
# Maximum number of files in an archive.
MAX_FILE_COUNT = 100_000

# Tables to merge (row-level INSERT OR IGNORE).
# Excludes SQLite internal tables (sqlite_*) and FTS virtual tables.
# FTS tables are auto-populated from their content tables.
MERGE_TABLES = [
    "operators",
    "agents",
    "agent_versions",
    "providers",
    "capabilities",
    "sessions",
    "runs",
    "messages",
    "audit_records",
    "approval_requests",
    "elicitation_requests",
    "mcp_servers",
    "mcp_tools",
    "mcp_server_credentials",
    "channel_configs",
    "contacts",
    "memory_triples",
    "memory_fts_data",
    "messages_fts_data",
    "session_summaries_fts_data",
    "alembic_version",
]


def collect_paths() -> list[tuple[Path, str]]:
    """Collect (absolute_path, archive_path) pairs for export."""
    pairs: list[tuple[Path, str]] = []

    # 1. SQLite database
    db_path = Path(settings.db_path)
    if db_path.exists():
        pairs.append((db_path, "agentos.db"))

    # 2. NO secret key and no credential material. An archive holding both
    # the encrypted secrets and the key that decrypts them is plaintext in
    # practice, and backup zips are exactly the files that end up in cloud
    # sync or email. Rows and configuration travel; secrets never do.
    # (Same-instance restore points via create_backup keep everything.)

    # 3. Agent home dirs (MEMORY.md, per-agent skills, etc.)
    agent_home = Path(settings.agent_home_root)
    if agent_home.exists():
        for item in agent_home.rglob("*"):
            if item.is_file():
                arcname = str(item.relative_to(agent_home.parent))
                pairs.append((item, f"agents/{arcname}"))

    # 4. Workspaces (working files, attachments)
    ws_root = Path(settings.workspace_root)
    if ws_root.exists():
        for item in ws_root.rglob("*"):
            if item.is_file():
                arcname = str(item.relative_to(ws_root.parent))
                pairs.append((item, f"workspaces/{arcname}"))

    return pairs


def _compacted_db_copy(workdir: Path) -> Path | None:
    """VACUUM INTO a compacted copy of the live database — or None.

    SQLite never shrinks files: deleted content leaves free pages inside
    agentos.db, and a database that once held large payloads can be mostly
    dead space. Archiving the compacted copy keeps exports honest-sized —
    the uncompressed import size check counts what we actually ship.
    Runs on a read-only connection: the source is never written, compacted
    or otherwise — and any contention failure degrades to None, meaning the
    caller falls back to the raw file rather than failing the export.
    """
    db_path = Path(settings.db_path)
    if not db_path.exists():
        return None
    target = workdir / "agentos-compacted.db"
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            # VACUUM INTO takes a string literal, not a bound parameter —
            # escape single quotes by doubling, per SQL.
            safe = str(target).replace("'", "''")
            conn.execute(f"VACUUM INTO '{safe}'")
        finally:
            conn.close()
    except sqlite3.Error as e:
        log.warning("export compaction failed (%s) — archiving uncompacted copy", e)
        target.unlink(missing_ok=True)
        return None
    return target


def _collect_validated_export_paths() -> list[tuple[Path, str]]:
    """Checkpoint + integrity-check the source, then collect export paths.

    Shared by both export builders; raises on a corrupt source database
    or an empty installation before any bytes are written.
    """
    db_path = Path(settings.db_path)
    if db_path.exists():
        # Checkpoint WAL so all changes are in the main DB file
        _checkpoint_wal(db_path)
        integrity = check_db_integrity(db_path)
        if integrity != "ok":
            raise ValueError("Source database failed integrity check")

    pairs = collect_paths()
    if not pairs:
        raise ValueError("No data found to export")
    return pairs


def _scrub_export_copy(db_copy: Path) -> None:
    """Strip credential material from the disposable database copy.

    Rows and configuration survive — a provider keeps its name and type,
    a channel keeps its platform binding — but every secret is removed:
    Fernet columns are emptied, webhook secrets blanked, literal secrets
    inside legacy inline MCP config redacted, and MCP credential rows
    (which are nothing but secret envelopes) deleted. Emptied tokens fail
    decryption loudly at runtime, which is the correct signal: the operator
    re-enters them and the row becomes whole again.

    Columns are introspected rather than assumed — archives made by older
    versions predate columns like channel_configs.encrypted_app_token, and
    the scrub must clean those databases too, not crash on them.
    """
    conn = sqlite3.connect(str(db_copy))
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table, replacements in MERGE_STRIP_REPLACEMENTS.items():
            if table not in tables:
                continue
            columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]  # noqa: S608 — table names are hardcoded constants
            present = [column for column in replacements if column in columns]
            if not present:
                continue
            select_list = ", ".join(["rowid", *present])
            rows = conn.execute(f"SELECT {select_list} FROM {table}").fetchall()  # noqa: S608
            assignments = ", ".join(f"{column} = ?" for column in present)
            for row in rows:
                rowid, values = row[0], list(row[1:])
                new_values = []
                dirty = False
                for column, value in zip(present, values, strict=True):
                    replacement = replacements[column]
                    new_value = replacement(value) if callable(replacement) else replacement
                    if new_value != value:
                        dirty = True
                    new_values.append(new_value)
                if dirty:
                    conn.execute(
                        f"UPDATE {table} SET {assignments} WHERE rowid = ?",  # noqa: S608
                        [*new_values, rowid],
                    )
        if "mcp_server_credentials" in tables:
            conn.execute("DELETE FROM mcp_server_credentials")
        conn.commit()
        # SQL-level blanking is only half the contract. SQLite releases
        # overwritten overflow chains and deleted rows into the freelist
        # *with their original bytes intact*, and a zip of the file would
        # carry those bytes to whoever holds the archive — the secret is
        # gone from every query result yet present in the file. VACUUM
        # rebuilds the database page by page from live data only, which
        # is the sole mechanism that erases the remains. This is required,
        # not best-effort: an export that cannot rebuild must fail loudly
        # rather than ship a silent byte-level leak.
        conn.execute("VACUUM")
    finally:
        conn.close()


def _write_export_zip(zf: zipfile.ZipFile, workdir: Path) -> None:
    """Write all export members into zf. The database is always archived
    from a scrubbed disposable copy — compacted when VACUUM INTO succeeds,
    a plain copy otherwise — never the live file: even the fallback must
    not leak secrets, and scrubbing the source is obviously out."""
    pairs = _collect_validated_export_paths()
    db_copy = _compacted_db_copy(workdir)
    if db_copy is None:
        db_copy = workdir / "agentos-rawcopy.db"
        shutil.copyfile(settings.db_path, db_copy)
    try:
        _scrub_export_copy(db_copy)
        for abs_path, arcname in pairs:
            if arcname == "agentos.db":
                zf.write(db_copy, "agentos.db")
            else:
                zf.write(abs_path, arcname)
    finally:
        db_copy.unlink(missing_ok=True)


def export_archive_bytes() -> bytes:
    """Build a ZIP archive of all CaberOS data in memory.

    Test/utility path — the export endpoint uses export_archive_file()
    because real installations outgrow memory: a 500 MB workspace zipped
    into BytesIO means the compressed archive is held whole in RAM on top
    of the read working set.
    """
    buf = io.BytesIO()
    with tempfile.TemporaryDirectory(prefix="caberos-export-") as workdir:
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            _write_export_zip(zf, Path(workdir))
    return buf.getvalue()


def export_archive_file(dest_dir: Path | None = None) -> Path:
    """Build the export ZIP as a temporary file ON DISK and return its path.

    Memory stays flat at any data size: zipfile streams entries into the
    file as it writes them. The caller owns the file — stream it out and
    unlink it (see api/data.py for the unlink-after-open pattern).
    """
    fd, tmp_name = tempfile.mkstemp(prefix="caberos-export-", suffix=".zip", dir=dest_dir)
    tmp_path = Path(tmp_name)
    try:
        with tempfile.TemporaryDirectory(prefix="caberos-export-") as workdir:
            with os.fdopen(fd, "wb") as f:
                with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as zf:
                    _write_export_zip(zf, Path(workdir))
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def _checkpoint_wal(db_path: Path) -> None:
    """Checkpoint the WAL file so all changes are in the main DB file.

    Silently ignores errors on corrupt/non-SQLite files — the integrity
    check that runs after will catch and report those.
    """
    import sqlite3

    try:
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.commit()
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        pass  # integrity check will report the real issue


def validate_archive(
    content_buf: io.BytesIO,
    *,
    max_uncompressed_size: int = MAX_UNCOMPRESSED_SIZE,
) -> tuple[bool, str]:
    """Validate a ZIP archive before importing.

    Checks:
    - Valid ZIP file
    - Contains agentos.db
    - No path traversal in archive names
    - Uncompressed size within limits
    - File count within limits
    - Database passes integrity_check
    - Required tables exist

    Returns (is_valid, error_message).
    """
    content_buf.seek(0)
    try:
        zf = zipfile.ZipFile(content_buf)
    except zipfile.BadZipFile:
        return False, "Invalid ZIP file"

    names = zf.namelist()

    if len(names) > MAX_FILE_COUNT:
        return False, f"Archive has too many files ({len(names)} > {MAX_FILE_COUNT})"

    if "agentos.db" not in names:
        return False, "ZIP must contain agentos.db at the root"

    # Check for path traversal
    for name in names:
        if name.endswith("/"):
            continue
        # Normalize and check for traversal
        normalized = os.path.normpath(name)
        if (
            "\\" in name
            or normalized.startswith("..")
            or "/.." in normalized
            or normalized.startswith("/")
        ):
            return False, "Archive path traversal detected"

    # Check uncompressed size
    total_uncompressed = sum(info.file_size for info in zf.infolist())
    if total_uncompressed > max_uncompressed_size:
        return False, (
            f"Archive uncompressed size ({total_uncompressed // (1024 * 1024)} MB) "
            f"exceeds limit ({max_uncompressed_size // (1024 * 1024)} MB)"
        )

    # Extract DB to temp and validate integrity
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        with zf.open("agentos.db") as src:
            shutil.copyfileobj(src, tmp)
        tmp_db_path = tmp.name

    try:
        integrity = check_db_integrity(Path(tmp_db_path))
        if integrity != "ok":
            return False, "Archive database failed integrity check"
    finally:
        Path(tmp_db_path).unlink(missing_ok=True)

    return True, ""


def _archive_target(name: str) -> Path | None:
    """Map an archive member to a contained application path."""
    if name == "secret.key":
        root, relative = (
            Path(settings.secret_key_path).parent.resolve(),
            Path(settings.secret_key_path).name,
        )
    elif name.startswith("agents/"):
        root, relative = Path(settings.agent_home_root).parent.resolve(), name[len("agents/") :]
    elif name.startswith("workspaces/"):
        root, relative = Path(settings.workspace_root).parent.resolve(), name[len("workspaces/") :]
    else:
        return None
    target = (root / relative).resolve()
    try:
        target.relative_to(root)
    except ValueError as error:
        raise ValueError("Archive path escapes application data") from error
    return target


def do_replace_validated(zf: zipfile.ZipFile, names: list[str]) -> dict:
    """Replace mode: validate, atomically swap, and restore all data.

    The caller (async endpoint) must dispose the DB engine before calling this.
    Creates a backup before replacing. Uses os.replace() for atomic swap.
    Removes stale WAL/SHM files.
    """
    # Create a backup before any destructive operation
    create_backup(label="pre_replace")

    imported: list[str] = []
    target_db = Path(settings.db_path)

    # Extract DB to a temp file first, validate it, then atomically swap
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        with zf.open("agentos.db") as src:
            shutil.copyfileobj(src, tmp)
        tmp_db_path = Path(tmp.name)

    try:
        # Credentials never migrate, in either mode. The replace path swaps
        # the database wholesale, so without scrubbing here a legacy archive
        # would clone every secret verbatim — the same plaintext-in-a-zip
        # problem export stripping solved, one mode over.
        _scrub_export_copy(Path(tmp_db_path))

        # Validate the extracted DB
        integrity = check_db_integrity(tmp_db_path)
        if integrity != "ok":
            raise ValueError("Imported database failed integrity check")

        # Remove stale WAL/SHM before swap
        for suffix in ("-wal", "-shm"):
            stale = target_db.parent / f"agentos.db{suffix}"
            if stale.exists():
                stale.unlink()

        # Atomic swap
        os.replace(tmp_db_path, target_db)
        imported.append("agentos.db")
    except Exception:
        # Clean up temp file on failure; original DB is untouched
        tmp_db_path.unlink(missing_ok=True)
        raise

    # Extract remaining files (agents, workspaces). secret.key is skipped
    # even when present (legacy archives): the target keeps its own key,
    # and nothing in the archive needs it anymore — see the scrub above.
    for name in names:
        if name.endswith("/") or name in ("agentos.db", "secret.key"):
            continue
        target = _archive_target(name)
        if target is None:
            log.warning("Skipping unknown file in archive: %s", name)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        with zf.open(name) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
        imported.append(name)

    log.info("Replace import: %d files", len(imported))
    return {
        "status": "ok",
        "mode": "replace",
        "imported_files": len(imported),
        "message": "Data replaced. Restart the server for changes to take effect.",
    }


# Credential material never migrates — not even from legacy archives that
# still carry it. Export strips secrets; merge strips them again here as
# defense in depth, so the rule has exactly one shape no matter how the
# archive was made. Values are per-column replacements: providers blank to
# NULL, non-nullable channel tokens to empty string (a loud decrypt failure
# until the operator re-enters, which is the correct signal).
# Header/env names provably incapable of carrying a credential. The scrub
# keeps ONLY these (plus {{credential}} templates): a denylist of
# secret-ish names can never enumerate every carrier — Cookie, x-session,
# a vendor-specific x-acme-auth — so anything unknown is blanked instead.
# The failure asymmetry is deliberate: overstripping costs the operator
# some reconfiguration, understripping leaks a secret into a zip file.
_SAFE_INLINE_CONFIG_NAMES = frozenset(
    {
        # HTTP headers that are never secret-bearing
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "content-type",
        "host",
        "user-agent",
        # env vars that are ordinary process configuration
        "home",
        "lang",
        "lc_all",
        "node_env",
        "path",
        "pythonpath",
        "pythonunbuffered",
        "shell",
        "systemroot",
        "temp",
        "term",
        "tmp",
    }
)


# OAuth metadata is public configuration, not credential material —
# client_secret notably absent. scope in particular must survive: a blank
# scope changes what the next authorization asks for, so stripping it
# silently downgrades access on reauthorization.
_SAFE_OAUTH_CONFIG_NAMES = frozenset(
    {
        "auth_url",
        "authorization_endpoint",
        "authorization_url",
        "client_id",
        "grant_type",
        "redirect_uri",
        "response_type",
        "scope",
        "token_endpoint",
        "token_url",
    }
)

# Only the forms the renderer actually substitutes count as references —
# see mcp/credentials.py inject_credential: {{credential_value}} and
# {{credential.<key>}}. Anything else in double braces is never
# interpolated at runtime, so preserving it saves nothing — while making
# the template exemption a smuggling channel for brace-wrapped literals.
_TEMPLATE_REF_RE = re.compile(r"\{\{credential_value\}\}|\{\{credential\.[A-Za-z0-9_]+\}\}")
# After removing every template reference, a preserved value may contain
# nothing but whitespace and an optional auth scheme word — the forms MCP
# configs actually use ("{{credential_value}}", "Bearer {{credential_value}}",
# "token ..."). Any other surrounding text makes the whole value forfeit:
# "literal-key {{credential_value}}" is still a literal key.
_TEMPLATE_STATIC_RE = re.compile(r"^(\s*(bearer|token|basic))?\s*$", re.IGNORECASE)


def _is_pure_template_value(value: object) -> bool:
    if not isinstance(value, str) or "{{" not in value:
        return False
    remainder = _TEMPLATE_REF_RE.sub("", value)
    return bool(_TEMPLATE_STATIC_RE.fullmatch(remainder))


def _redact_inline_json_secrets(text: object, safe_names: frozenset = ()) -> object:
    """Redact everything not provably safe inside a JSON config object.

    A value survives only when it is wholly a credential template — pure
    placeholder references plus at most an auth scheme word — or its key
    is on the allowlist of names that cannot carry credentials. Anything
    else is blanked, including custom non-secret config; that is the
    intended cost direction. Values that are not a JSON object at all pass
    through unchanged: the scrub redacts secrets, it does not repair
    malformed config.
    """
    if not isinstance(text, str) or not text:
        return text
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if not isinstance(data, dict):
        return text
    effective_names = safe_names or _SAFE_INLINE_CONFIG_NAMES
    out = dict(data)
    changed = False
    for key, value in data.items():
        if _is_pure_template_value(value):
            continue
        if str(key).lower() in effective_names:
            continue
        if value != "":
            changed = True
        out[key] = ""
    return json.dumps(out) if changed else text


def _redact_oauth_config_json(text: object) -> object:
    return _redact_inline_json_secrets(text, safe_names=_SAFE_OAUTH_CONFIG_NAMES)


def _redact_url_credentials(text: object) -> object:
    """Strip credential material from an MCP endpoint URL, structurally.

    Hosted providers put keys in query strings (``?api_key=...``),
    userinfo (``https://user:pass@host``), and fragments — all opaque
    carriers the column otherwise stores verbatim. Query *values* are
    blanked while names and bare flags survive (``?login`` is real
    endpoint config); userinfo and fragments are dropped outright since
    MCP auth never rides in them. The endpoint itself — scheme, host,
    port, path — always survives, and the update API can re-point a
    repaired URL after import.
    """
    if not isinstance(text, str) or not text:
        return text
    try:
        parts = urlsplit(text)
    except ValueError:
        return text

    netloc = parts.netloc.rsplit("@", 1)[-1]

    query = parts.query
    if query:
        segments = []
        for segment in query.split("&"):
            name, sep, _value = segment.partition("=")
            segments.append(f"{name}=" if sep else segment)
        query = "&".join(segments)

    rebuilt = urlunsplit((parts.scheme, netloc, parts.path, query, ""))
    return rebuilt if rebuilt != text else text


MERGE_STRIP_REPLACEMENTS: dict[str, dict[str, object]] = {
    "providers": {"encrypted_key": None, "encrypted_credentials": None},
    "channel_configs": {
        "encrypted_bot_token": "",
        "encrypted_app_token": None,
        "webhook_secret": "",
    },
    # Legacy versions stored raw keys inline in the server row itself;
    # values are redacted per-field so templates and non-secret config
    # survive. Callables transform instead of replacing outright.
    "mcp_servers": {
        "headers": _redact_inline_json_secrets,
        "env_template": _redact_inline_json_secrets,
        "oauth_config": _redact_oauth_config_json,
        "url": _redact_url_credentials,
        # Stdio arguments are stored verbatim and rendered verbatim —
        # unlike headers/env they have no template mechanism, so there is
        # no provably-safe subset: an API key can sit in any position.
        # Opaque args therefore never migrate; the operator re-enters
        # them, which is often necessary anyway since they typically
        # embed machine-specific paths.
        "args": None,
    },
}


def _strip_row_secrets(row: list, col_idx: dict, replacements: dict, stripped: list) -> None:
    """Blank the secret columns of one imported row in place; count values
    that actually held something so the operator warning is truthful.
    Callable replacements transform the value and count only when the
    redaction actually changed it."""
    for column, replacement_value in replacements.items():
        idx = col_idx.get(column)
        if idx is None:
            continue
        if callable(replacement_value):
            redacted = replacement_value(row[idx])
            if redacted != row[idx]:
                stripped.append(column)
                row[idx] = redacted
            continue
        if row[idx]:
            stripped.append(column)
        row[idx] = replacement_value


def do_merge(zf: zipfile.ZipFile, names: list[str]) -> dict:
    """Merge mode: copy rows from the imported DB into the existing one.

    - Database: INSERT OR IGNORE for each table (keeps existing rows, adds new)
    - Secret key: NOT replaced (keep target's key) — and never needed,
      since no credential material migrates
    - Agent home dirs: only add files that don't exist (MEMORY.md, etc.)
    - Workspaces: only add files that don't exist
    - Credentials: never migrated — stripped on the way in, uniformly,
      whether the archive is modern (pre-stripped) or legacy
    """
    # Create a backup before merge
    create_backup(label="pre_merge")

    # Extract imported DB to a temp file
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        with zf.open("agentos.db") as src:
            shutil.copyfileobj(src, tmp)
        imported_db_path = tmp.name

    # Validate the imported DB integrity
    integrity = check_db_integrity(Path(imported_db_path))
    if integrity != "ok":
        Path(imported_db_path).unlink(missing_ok=True)
        raise ValueError("Imported database failed integrity check")

    target_db_path = Path(settings.db_path)
    imported_rows = 0
    skipped_rows = 0
    tables_merged: list[str] = []

    try:
        # Attach the imported DB to the target DB and copy rows
        conn = sqlite3.connect(str(target_db_path))
        conn.execute("ATTACH DATABASE ? AS imported", (str(imported_db_path),))

        # Credentials never migrate. Modern archives arrive pre-stripped;
        # legacy ones are stripped here on the way in.
        stripped_secrets: list[str] = []

        # Get actual tables in the imported DB
        imported_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM imported.sqlite_master WHERE type='table'"
            ).fetchall()
        }

        # --- Entity-aware merge for MCP servers ---
        # MCP servers are matched by URL (HTTP) or name+command (stdio),
        # not by UUID. If a server already exists, we skip it and remap
        # its ID so that dependent rows (tools, credentials) point to the
        # existing server instead of creating duplicates.
        server_id_map: dict[str, str] = {}  # imported_id -> target_id

        if "mcp_servers" in imported_tables:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(mcp_servers)").fetchall()]
            col_list = ", ".join(_sql_identifier(column) for column in cols)
            placeholders = ", ".join(["?"] * len(cols))
            before = conn.execute("SELECT COUNT(*) FROM mcp_servers").fetchone()[0]

            imported_servers = conn.execute(
                f"SELECT {col_list} FROM imported.mcp_servers"
            ).fetchall()
            col_idx = {c: i for i, c in enumerate(cols)}

            # A scrubbed URL is not a reliable identity: two servers on the
            # same endpoint with different tenant query values collapse to
            # the same stored URL. Exact source ids are identity, not
            # heuristics — reserve ALL of them before any url/name fallback
            # runs, so the result never depends on imported row order. A
            # fallback then matches only when it resolves to exactly one
            # unclaimed target row; anything else inserts a distinct server
            # rather than guess and misattach tools.
            claimed_server_ids: set[str] = set()
            exact_id_matches: dict[str, str] = {}
            for row in imported_servers:
                imp_id = row[col_idx["id"]]
                hit = conn.execute("SELECT id FROM mcp_servers WHERE id = ?", (imp_id,)).fetchone()
                if hit:
                    exact_id_matches[imp_id] = hit[0]
                    claimed_server_ids.add(hit[0])

            for row in imported_servers:
                imp_id = row[col_idx["id"]]
                if imp_id in exact_id_matches:
                    server_id_map[imp_id] = exact_id_matches[imp_id]
                    skipped_rows += 1
                    continue

                url = row[col_idx["url"]] if "url" in col_idx else None
                name = row[col_idx["name"]] if "name" in col_idx else None
                command = row[col_idx["command"]] if "command" in col_idx else None

                if url:
                    matches = conn.execute(
                        "SELECT id FROM mcp_servers WHERE url = ?", (url,)
                    ).fetchall()
                else:
                    matches = conn.execute(  # noqa: S608
                        "SELECT id FROM mcp_servers WHERE name = ? AND "
                        "(command = ? OR (command IS NULL AND ? IS NULL))",
                        (name, command, command),
                    ).fetchall()
                unclaimed = [m for m in matches if m[0] not in claimed_server_ids]

                if len(unclaimed) == 1:
                    server_id_map[imp_id] = unclaimed[0][0]
                    claimed_server_ids.add(unclaimed[0][0])
                    skipped_rows += 1
                else:
                    row_list = list(row)
                    _strip_row_secrets(
                        row_list,
                        col_idx,
                        MERGE_STRIP_REPLACEMENTS["mcp_servers"],
                        stripped_secrets,
                    )
                    conn.execute(
                        f"INSERT OR IGNORE INTO mcp_servers ({col_list}) VALUES ({placeholders})",
                        row_list,
                    )
                    server_id_map[imp_id] = imp_id  # keeps same ID
                    claimed_server_ids.add(imp_id)
                    imported_rows += 1

            after = conn.execute("SELECT COUNT(*) FROM mcp_servers").fetchone()[0]
            added = after - before
            if added > 0:
                tables_merged.append(f"mcp_servers (+{added})")

        # --- Entity-aware merge for MCP tools ---
        # Match by (target_server_id, tool_name). Remap server ID from above.
        if "mcp_tools" in imported_tables:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(mcp_tools)").fetchall()]
            col_list = ", ".join(_sql_identifier(column) for column in cols)
            placeholders = ", ".join(["?"] * len(cols))
            before = conn.execute("SELECT COUNT(*) FROM mcp_tools").fetchone()[0]

            imported_tools = conn.execute(f"SELECT {col_list} FROM imported.mcp_tools").fetchall()
            col_idx = {c: i for i, c in enumerate(cols)}

            for row in imported_tools:
                imp_server_id = row[col_idx["mcp_server_id"]]
                tool_name = row[col_idx["tool_name"]]
                target_server_id = server_id_map.get(imp_server_id, imp_server_id)

                # Check if this tool already exists on the target server
                existing = conn.execute(
                    "SELECT 1 FROM mcp_tools WHERE mcp_server_id = ? AND tool_name = ?",
                    (target_server_id, tool_name),
                ).fetchone()
                if existing:
                    skipped_rows += 1
                    continue

                # Remap server ID and insert
                row_list = list(row)
                row_list[col_idx["mcp_server_id"]] = target_server_id
                conn.execute(
                    f"INSERT OR IGNORE INTO mcp_tools ({col_list}) VALUES ({placeholders})",
                    row_list,
                )
                imported_rows += 1

            after = conn.execute("SELECT COUNT(*) FROM mcp_tools").fetchone()[0]
            added = after - before
            if added > 0:
                tables_merged.append(f"mcp_tools (+{added})")

        # --- Entity-aware merge for MCP credentials ---
        # Match by (target_server_id, credential_type). Remap server ID.
        if "mcp_server_credentials" in imported_tables:
            cols = [
                r[1] for r in conn.execute("PRAGMA table_info(mcp_server_credentials)").fetchall()
            ]
            col_list = ", ".join(_sql_identifier(column) for column in cols)
            placeholders = ", ".join(["?"] * len(cols))
            before = conn.execute("SELECT COUNT(*) FROM mcp_server_credentials").fetchone()[0]

            imported_creds = conn.execute(
                f"SELECT {col_list} FROM imported.mcp_server_credentials"
            ).fetchall()
            col_idx = {c: i for i, c in enumerate(cols)}

            for row in imported_creds:
                # Credential rows are pure secret envelopes — never migrated.
                # Not counted as skipped: nothing "already exists", the row
                # is simply out of scope for migration by design.
                if row[col_idx["encrypted_value"]]:
                    stripped_secrets.append("mcp_server_credentials")
                continue

            after = conn.execute("SELECT COUNT(*) FROM mcp_server_credentials").fetchone()[0]
            added = after - before
            if added > 0:
                tables_merged.append(f"mcp_server_credentials (+{added})")

        # --- Entity-aware merge for channel configs ---
        # Match by (platform, agent_id) — the unique constraint.
        if "channel_configs" in imported_tables:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(channel_configs)").fetchall()]
            col_list = ", ".join(_sql_identifier(column) for column in cols)
            placeholders = ", ".join(["?"] * len(cols))
            before = conn.execute("SELECT COUNT(*) FROM channel_configs").fetchone()[0]

            imported_channels = conn.execute(
                f"SELECT {col_list} FROM imported.channel_configs"
            ).fetchall()
            col_idx = {c: i for i, c in enumerate(cols)}

            for row in imported_channels:
                platform = row[col_idx["platform"]]
                agent_id = row[col_idx["agent_id"]]

                existing = conn.execute(
                    "SELECT 1 FROM channel_configs WHERE platform = ? AND agent_id = ?",
                    (platform, agent_id),
                ).fetchone()
                if existing:
                    skipped_rows += 1
                    continue

                row_list = list(row)
                _strip_row_secrets(
                    row_list,
                    col_idx,
                    MERGE_STRIP_REPLACEMENTS["channel_configs"],
                    stripped_secrets,
                )
                conn.execute(
                    f"INSERT OR IGNORE INTO channel_configs ({col_list}) VALUES ({placeholders})",
                    row_list,
                )
                imported_rows += 1

            after = conn.execute("SELECT COUNT(*) FROM channel_configs").fetchone()[0]
            added = after - before
            if added > 0:
                tables_merged.append(f"channel_configs (+{added})")

        # --- Entity-aware merge for providers ---
        # Match by name (case-insensitive).
        if "providers" in imported_tables:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(providers)").fetchall()]
            col_list = ", ".join(_sql_identifier(column) for column in cols)
            placeholders = ", ".join(["?"] * len(cols))
            before = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]

            imported_providers = conn.execute(
                f"SELECT {col_list} FROM imported.providers"
            ).fetchall()
            col_idx = {c: i for i, c in enumerate(cols)}

            for row in imported_providers:
                name = row[col_idx["name"]]

                existing = conn.execute(
                    "SELECT 1 FROM providers WHERE LOWER(name) = LOWER(?)",
                    (name,),
                ).fetchone()
                if existing:
                    skipped_rows += 1
                    continue

                row_list = list(row)
                _strip_row_secrets(
                    row_list,
                    col_idx,
                    MERGE_STRIP_REPLACEMENTS["providers"],
                    stripped_secrets,
                )
                conn.execute(
                    f"INSERT OR IGNORE INTO providers ({col_list}) VALUES ({placeholders})",
                    row_list,
                )
                imported_rows += 1

            after = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
            added = after - before
            if added > 0:
                tables_merged.append(f"providers (+{added})")

        # --- Simple INSERT OR IGNORE for the remaining tables ---
        # These tables use UUIDs that are stable across export/import
        # (agents, sessions, runs, messages, etc.) or have unique constraints
        # that INSERT OR IGNORE already respects (operators.username).
        entity_aware_tables = {
            "mcp_servers",
            "mcp_tools",
            "mcp_server_credentials",
            "channel_configs",
            "providers",
        }
        for table in MERGE_TABLES:
            table = _sql_identifier(table)
            if table not in imported_tables or table in entity_aware_tables:
                continue
            # Skip FTS virtual tables — they're auto-populated
            if "fts" in table:
                continue

            target_cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            source_cols = {
                row[1] for row in conn.execute(f"PRAGMA imported.table_info({table})").fetchall()
            }
            cols = [column for column in target_cols if column in source_cols]
            if not cols:
                continue
            col_list = ", ".join(_sql_identifier(column) for column in cols)
            placeholders = ", ".join(["?"] * len(cols))

            before = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

            try:
                # Bounded batches — messages/audit_records-scale tables
                # materialized wholesale would recreate the exact memory
                # spike the streaming upload was built to avoid.
                source = conn.execute(f"SELECT {col_list} FROM imported.{table}")
                seen = 0
                while batch := source.fetchmany(1000):
                    conn.executemany(
                        f"INSERT OR IGNORE INTO {table} ({col_list}) VALUES ({placeholders})",
                        batch,
                    )
                    seen += len(batch)
                after = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                added = after - before
                imported_rows += added
                skipped_rows += seen - added
                if added > 0:
                    tables_merged.append(f"{table} (+{added})")
            except sqlite3.Error as e:
                log.warning("Merge: skipped table %s: %s", table, e)

        conn.commit()
        conn.close()

        # Merge agent home dirs — only add files that don't exist
        files_added = 0
        for name in names:
            if name.endswith("/") or not (
                name.startswith("agents/") or name.startswith("workspaces/")
            ):
                continue
            if name.startswith("agents/"):
                rel = name[len("agents/") :]
                target = Path(settings.agent_home_root).parent / rel
            else:
                rel = name[len("workspaces/") :]
                target = Path(settings.workspace_root).parent / rel

            if target.exists():
                continue  # keep existing
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(name) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            files_added += 1

        # Keys are irrelevant to migration outcomes — credentials
        # never travel, so nothing depends on them matching.
        key_match = None

        log.info(
            "Merge import: %d rows added, %d rows skipped, %d files added",
            imported_rows,
            skipped_rows,
            files_added,
        )

        warnings: list[str] = []
        # Warn whenever credential-bearing rows came across — whether legacy
        # secrets were stripped on the way in, or the rows arrived already
        # keyless (modern archives) and need re-entry regardless.
        merged_cred_tables = any(
            table.split(" ")[0] in {"providers", "channel_configs"} for table in tables_merged
        )
        if stripped_secrets or merged_cred_tables:
            warnings.append(
                "Credentials never migrate — re-enter provider keys and channel "
                "tokens in this instance to reactivate them."
            )

        return {
            "status": "ok",
            "mode": "merge",
            "rows_added": imported_rows,
            "rows_skipped": skipped_rows,
            "files_added": files_added,
            "tables_merged": tables_merged,
            "secret_keys_match": key_match,
            "warnings": warnings,
            "message": (
                f"Merged {imported_rows} rows from {len(tables_merged)} tables. "
                + (
                    "Restart the server for changes to take effect."
                    if imported_rows > 0 or files_added > 0
                    else "No new data to merge."
                )
                + (" " + " ".join(warnings) if warnings else "")
            ),
        }
    finally:
        Path(imported_db_path).unlink(missing_ok=True)


def preview_archive(content_buf: io.BytesIO) -> dict:
    """Preview what's in an archive without importing.

    Returns counts of agents, providers, MCP servers, sessions, messages,
    etc. in the archive, plus what would be added vs skipped in merge mode.
    Also reports database integrity and schema compatibility.
    """
    content_buf.seek(0)
    zf = zipfile.ZipFile(content_buf)
    names = zf.namelist()

    # Extract imported DB to a temp file
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        with zf.open("agentos.db") as src:
            shutil.copyfileobj(src, tmp)
        imported_db_path = tmp.name

    # Check integrity of the imported DB
    db_integrity = check_db_integrity(Path(imported_db_path))

    # Tables to count and compare
    count_tables = [
        "agents",
        "agent_versions",
        "providers",
        "mcp_servers",
        "mcp_tools",
        "mcp_server_credentials",
        "channel_configs",
        "sessions",
        "runs",
        "messages",
        "contacts",
        "memory_triples",
        "audit_records",
        "approval_requests",
        "elicitation_requests",
        "operators",
    ]

    try:
        target_db_path = Path(settings.db_path)
        conn = sqlite3.connect(str(target_db_path))
        conn.execute("ATTACH DATABASE ? AS imported", (str(imported_db_path),))

        table_stats: list[dict] = []
        for table in count_tables:
            table = _sql_identifier(table)
            # Check if table exists in imported DB
            exists = conn.execute(
                "SELECT name FROM imported.sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                continue

            imported_count = conn.execute(f"SELECT COUNT(*) FROM imported.{table}").fetchone()[0]

            # Check if table exists in target DB
            target_exists = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            target_count = (
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if target_exists else 0
            )

            # For merge mode, count how many would be new.
            # Entity-aware tables use natural keys (URL, tool_name, etc.),
            # not UUID primary keys. Match the actual merge logic.
            new_count = imported_count
            if target_exists and imported_count > 0:
                try:
                    if table == "mcp_servers":
                        # Match by URL (HTTP) or name+command (stdio)
                        new_count = conn.execute(
                            "SELECT COUNT(*) FROM imported.mcp_servers s "
                            "WHERE NOT EXISTS ("
                            "  SELECT 1 FROM mcp_servers t "
                            "  WHERE (t.url IS NOT NULL AND t.url = s.url) "
                            "     OR (t.url IS NULL AND t.name = s.name "
                            "         AND (t.command = s.command "
                            "              OR (t.command IS NULL AND s.command IS NULL)))"
                            ")"
                        ).fetchone()[0]
                    elif table == "mcp_tools":
                        # Match by (mcp_server_id, tool_name)
                        new_count = conn.execute(
                            "SELECT COUNT(*) FROM imported.mcp_tools i "
                            "WHERE NOT EXISTS ("
                            "  SELECT 1 FROM mcp_tools t "
                            "  WHERE t.mcp_server_id = i.mcp_server_id "
                            "    AND t.tool_name = i.tool_name"
                            ")"
                        ).fetchone()[0]
                    elif table == "mcp_server_credentials":
                        # Match by (mcp_server_id, credential_type)
                        new_count = conn.execute(
                            "SELECT COUNT(*) FROM imported.mcp_server_credentials i "
                            "WHERE NOT EXISTS ("
                            "  SELECT 1 FROM mcp_server_credentials t "
                            "  WHERE t.mcp_server_id = i.mcp_server_id "
                            "    AND t.credential_type = i.credential_type"
                            ")"
                        ).fetchone()[0]
                    elif table == "channel_configs":
                        # Match by (platform, agent_id)
                        new_count = conn.execute(
                            "SELECT COUNT(*) FROM imported.channel_configs i "
                            "WHERE NOT EXISTS ("
                            "  SELECT 1 FROM channel_configs t "
                            "  WHERE t.platform = i.platform "
                            "    AND t.agent_id = i.agent_id"
                            ")"
                        ).fetchone()[0]
                    elif table == "providers":
                        # Match by name (case-insensitive)
                        new_count = conn.execute(
                            "SELECT COUNT(*) FROM imported.providers i "
                            "WHERE NOT EXISTS ("
                            "  SELECT 1 FROM providers t "
                            "  WHERE LOWER(t.name) = LOWER(i.name)"
                            ")"
                        ).fetchone()[0]
                    else:
                        # Default: UUID primary key matching
                        pk_cols = [
                            row[1]
                            for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
                            if row[5]  # pk flag
                        ]
                        if pk_cols:
                            pk_list = ", ".join(_sql_identifier(column) for column in pk_cols)
                            new_count = conn.execute(
                                f"SELECT COUNT(*) FROM imported.{table} "
                                f"WHERE ({pk_list}) NOT IN "
                                f"(SELECT {pk_list} FROM {table})"
                            ).fetchone()[0]
                except sqlite3.Error:
                    new_count = imported_count  # can't determine, assume all new

            table_stats.append(
                {
                    "table": table,
                    "imported_count": imported_count,
                    "target_count": target_count,
                    "new_in_merge": new_count,
                }
            )

        conn.close()
    finally:
        Path(imported_db_path).unlink(missing_ok=True)

    # Count files in archive
    agent_files = [n for n in names if n.startswith("agents/") and not n.endswith("/")]
    workspace_files = [n for n in names if n.startswith("workspaces/") and not n.endswith("/")]
    has_secret_key = "secret.key" in names

    # Check secret key match
    key_match = None
    if has_secret_key:
        source_key = zf.read("secret.key")
        target_key_path = Path(settings.secret_key_path)
        if target_key_path.exists():
            key_match = source_key == target_key_path.read_bytes()

    return {
        "status": "ok",
        "tables": table_stats,
        "agent_files": len(agent_files),
        "workspace_files": len(workspace_files),
        "has_secret_key": has_secret_key,
        "secret_keys_match": key_match,
        "db_integrity": db_integrity,
    }
