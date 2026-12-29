"""Tests for atomic, integrity-checked data migration (v0.1.3 Trust Bundle).

Covers:
- export → replace import → target passes PRAGMA integrity_check
- expected row and file counts survive the round trip
- merging the same archive twice adds nothing the second time
- malformed ZIP is rejected without touching current data
- archive with a malformed database is rejected
- archive preview reports database integrity and schema compatibility
- stale -wal and -shm files do not survive a replace
- a failed swap keeps the original database
- export refuses to package a corrupt source database
- archive path traversal is rejected
- ZIP upload and expanded-size limits prevent ZIP bombs
"""

import io
import json
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest


def _make_valid_db(db_path: Path) -> None:
    """Create a valid SQLite database with the operators table and one row."""
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
    conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
    conn.execute("PRAGMA integrity_check")
    conn.commit()
    conn.close()


def _make_corrupt_db(db_path: Path) -> None:
    """Write garbage bytes that look like a SQLite header but are corrupt."""
    db_path.write_bytes(b"SQLite format 3\x00" + b"\x00" * 1024)


def _make_zip(
    db_bytes: bytes | None = None,
    *,
    db_name: str = "agentos.db",
    extra_files: dict[str, bytes] | None = None,
    secret_key: bytes | None = None,
) -> bytes:
    """Build a ZIP archive in memory."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if db_bytes is not None:
            zf.writestr(db_name, db_bytes)
        if secret_key is not None:
            zf.writestr("secret.key", secret_key)
        for name, data in (extra_files or {}).items():
            zf.writestr(name, data)
    return buf.getvalue()


class TestMigrationIntegrity:
    """Tests for atomic, integrity-checked migration."""

    async def test_export_replace_roundtrip_passes_integrity_check(self, tmp_path, monkeypatch):
        """export → replace import → target passes PRAGMA integrity_check."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        # Set up a source data directory
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        db_path = src_dir / "agentos.db"
        _make_valid_db(db_path)

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", src_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", src_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", src_dir / "workspaces")
        (src_dir / "agents").mkdir()
        (src_dir / "workspaces").mkdir()

        # Export
        pairs = migration_svc.collect_paths()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for abs_path, arcname in pairs:
                zf.write(abs_path, arcname)
        archive_bytes = buf.getvalue()

        # Set up a target directory
        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")
        (tgt_dir / "agents").mkdir()
        (tgt_dir / "workspaces").mkdir()

        # Import (replace)
        zf = zipfile.ZipFile(io.BytesIO(archive_bytes))
        result = _do_replace_safe(zf, tgt_db)

        assert result["status"] == "ok"
        # Target DB must pass integrity check
        conn = sqlite3.connect(str(tgt_db))
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        conn.close()
        assert integrity == "ok"

    async def test_malformed_zip_rejected_without_touching_current(self, tmp_path, monkeypatch):
        """A malformed ZIP is rejected without touching current data."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)
        original_bytes = tgt_db.read_bytes()

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        # Garbage ZIP bytes
        is_valid, error = migration_svc.validate_archive(io.BytesIO(b"not a zip file"))
        assert is_valid is False
        assert error

        # Target DB untouched
        assert tgt_db.read_bytes() == original_bytes

    async def test_archive_with_malformed_db_rejected(self, tmp_path, monkeypatch):
        """An archive with a malformed database is rejected."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)
        original_bytes = tgt_db.read_bytes()

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        # Build a corrupt DB, package it, and try to validate
        corrupt_db = tmp_path / "corrupt.db"
        _make_corrupt_db(corrupt_db)
        archive = _make_zip(db_bytes=corrupt_db.read_bytes())

        is_valid, error = migration_svc.validate_archive(io.BytesIO(archive))
        assert is_valid is False
        assert error == "Archive database failed integrity check"

        # Target untouched
        assert tgt_db.read_bytes() == original_bytes

    def test_integrity_check_logs_details_without_returning_them(
        self, tmp_path, monkeypatch, caplog
    ):
        """Database diagnostics stay in logs instead of the returned status."""
        from agentos.services import _utils

        raw_error = "database disk image is malformed at /private/internal.db"

        def fail_connect(_path):
            raise sqlite3.DatabaseError(raw_error)

        monkeypatch.setattr(_utils.sqlite3, "connect", fail_connect)
        with caplog.at_level("ERROR", logger="agentos.services._utils"):
            integrity = _utils.check_db_integrity(tmp_path / "agentos.db")

        assert integrity == "failed"
        assert raw_error in caplog.text

    async def test_preview_sanitizes_integrity_status(self):
        """The preview endpoint does not return arbitrary integrity details."""
        from fastapi import UploadFile

        from agentos.api.data import preview_data
        from agentos.models.operator import Operator

        raw_error = "database disk image is malformed at /private/internal.db"
        upload = UploadFile(filename="backup.zip", file=io.BytesIO(b"archive"))
        with patch(
            "agentos.api.data.preview_archive",
            return_value={"db_integrity": raw_error, "tables": []},
        ):
            preview = await preview_data(
                upload,
                Operator(id="operator-1", username="admin", password_hash="unused"),
            )

        assert preview["db_integrity"] == "failed"
        assert raw_error not in str(preview)

    async def test_path_traversal_rejected(self, tmp_path, monkeypatch):
        """Archive paths with traversal (../../etc/passwd) are rejected."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        # Build a valid DB but add a traversal file
        valid_db = tmp_path / "valid.db"
        _make_valid_db(valid_db)
        archive = _make_zip(
            db_bytes=valid_db.read_bytes(),
            extra_files={"../../etc/passwd": b"root:x:0:0:root:/root:/bin/bash"},
        )

        is_valid, error = migration_svc.validate_archive(io.BytesIO(archive))
        assert is_valid is False
        assert "traversal" in error.lower() or "path" in error.lower()

    async def test_zip_bomb_size_limit_rejected(self, tmp_path, monkeypatch):
        """ZIP bombs exceeding expanded-size limits are rejected."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        # Build a ZIP with a huge uncompressed file (compressed small)
        huge_content = b"A" * (200 * 1024 * 1024)  # 200 MB uncompressed
        valid_db = tmp_path / "valid.db"
        _make_valid_db(valid_db)
        archive = _make_zip(
            db_bytes=valid_db.read_bytes(),
            extra_files={"agents/huge.txt": huge_content},
        )

        is_valid, error = migration_svc.validate_archive(
            io.BytesIO(archive), max_uncompressed_size=100 * 1024 * 1024
        )
        assert is_valid is False
        assert "size" in error.lower() or "limit" in error.lower()

    async def test_failed_swap_keeps_original(self, tmp_path, monkeypatch):
        """If the swap fails, the original database is preserved."""
        from agentos.config import settings

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)
        original_bytes = tgt_db.read_bytes()

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        # Build a valid archive
        valid_db = tmp_path / "valid.db"
        _make_valid_db(valid_db)
        archive = _make_zip(db_bytes=valid_db.read_bytes())

        # Make os.replace fail
        with patch("agentos.services.migration.os.replace", side_effect=OSError("disk full")):
            zf = zipfile.ZipFile(io.BytesIO(archive))
            with pytest.raises(OSError):
                _do_replace_safe(zf, tgt_db)

        # Original DB intact
        assert tgt_db.read_bytes() == original_bytes

    async def test_stale_wal_shm_removed_after_replace(self, tmp_path, monkeypatch):
        """Stale -wal and -shm files do not survive a replace."""
        from agentos.config import settings

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)

        # Create stale WAL/SHM files
        (tgt_dir / "agentos.db-wal").write_bytes(b"stale wal")
        (tgt_dir / "agentos.db-shm").write_bytes(b"stale shm")

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        valid_db = tmp_path / "valid.db"
        _make_valid_db(valid_db)
        archive = _make_zip(db_bytes=valid_db.read_bytes())

        zf = zipfile.ZipFile(io.BytesIO(archive))
        _do_replace_safe(zf, tgt_db)

        # Stale WAL/SHM must be gone
        assert not (tgt_dir / "agentos.db-wal").exists()
        assert not (tgt_dir / "agentos.db-shm").exists()

    async def test_export_archive_file_streams_to_disk(self, tmp_path, monkeypatch):
        """The endpoint path: export builds the archive as a real file on
        disk (flat memory at any size), valid zip, correct members, and the
        caller can unlink it after opening — the POSIX streaming pattern."""
        import os

        from agentos.config import settings
        from agentos.services import migration as migration_svc

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        db_path = src_dir / "agentos.db"
        _make_valid_db(db_path)
        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", src_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", src_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", src_dir / "workspaces")
        ws = src_dir / "workspaces"
        ws.mkdir()
        (ws / "hello.txt").write_bytes(b"workspace content")

        archive_path = migration_svc.export_archive_file()
        try:
            assert archive_path.exists() and archive_path.stat().st_size > 0
            with zipfile.ZipFile(archive_path) as zf:
                names = zf.namelist()
                assert "agentos.db" in names
                assert any(n.startswith("workspaces/") for n in names)
                assert zf.read("workspaces/workspaces/hello.txt") == b"workspace content"
            # The endpoint's unlink-after-open contract: fd survives unlink.
            fd = open(archive_path, "rb")
            os.unlink(archive_path)
            assert fd.read(2) == b"PK"
            fd.close()
        finally:
            archive_path.unlink(missing_ok=True)
        assert not archive_path.exists()

    async def test_export_archive_file_refuses_corrupt_source(self, tmp_path, monkeypatch):
        """Disk-backed export keeps the integrity gate and leaves no file."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        db_path = src_dir / "agentos.db"
        db_path.write_bytes(b"not a database")
        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", src_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", src_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", src_dir / "workspaces")

        import pytest

        with pytest.raises(ValueError):
            migration_svc.export_archive_file(dest_dir=tmp_path)
        assert not list(tmp_path.glob("caberos-export-*"))

    async def test_export_compacts_database_dead_space(self, tmp_path, monkeypatch):
        """A database that once held large deleted content exports COMPACTED:
        VACUUM INTO produces the archived copy, so free pages (erased but
        never reclaimed) stop inflating the archive and the uncompressed
        import size check. The source file is untouched."""
        import os

        from agentos.config import settings
        from agentos.services import migration as migration_svc

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        db_path = src_dir / "agentos.db"
        _make_valid_db(db_path)
        # Fragment it: write ~1MB, delete it, checkpoint — pages stay allocated.
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE bulk(x)")
        conn.executemany("INSERT INTO bulk VALUES (?)", [(os.urandom(500),) for _ in range(2000)])
        conn.commit()
        conn.execute("DELETE FROM bulk")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        bloated_size = db_path.stat().st_size
        assert bloated_size > 500_000  # the fixture really is bloated

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", src_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", src_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", src_dir / "workspaces")

        archive_path = migration_svc.export_archive_file()
        try:
            with zipfile.ZipFile(archive_path) as zf:
                exported = zf.read("agentos.db")
            assert len(exported) < bloated_size // 2, (
                f"exported db {len(exported)}B should be far below bloated source {bloated_size}B"
            )
            probe = tmp_path / "probe.db"
            probe.write_bytes(exported)
            conn = sqlite3.connect(str(probe))
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("PRAGMA freelist_count").fetchone()[0] == 0
            # surviving data must be intact — compaction is not loss
            assert conn.execute("SELECT COUNT(*) FROM bulk").fetchone()[0] == 0
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='bulk'").fetchone()
            conn.close()
            # the source keeps its shape — export never shrinks the live db
            assert db_path.stat().st_size == bloated_size
        finally:
            archive_path.unlink(missing_ok=True)

    async def test_export_refuses_corrupt_source(self, tmp_path, monkeypatch):
        """Export refuses to package a corrupt source database."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        db_path = src_dir / "agentos.db"
        _make_corrupt_db(db_path)

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", src_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", src_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", src_dir / "workspaces")
        (src_dir / "agents").mkdir()
        (src_dir / "workspaces").mkdir()

        with pytest.raises(Exception) as exc_info:
            migration_svc.export_archive_bytes()
        assert str(exc_info.value) == "Source database failed integrity check"

    async def test_merge_old_run_schema_into_current_database(self, tmp_path, monkeypatch):
        """Archives without v0.1.7 trace columns remain importable."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        target_dir = tmp_path / "target"
        target_dir.mkdir()
        target_db = target_dir / "agentos.db"
        source_db = tmp_path / "source.db"
        target_run_columns = """
            id TEXT PRIMARY KEY, session_id TEXT, contact_id TEXT, agent_id TEXT,
            status TEXT, trigger TEXT, message_id TEXT, tokens_in INTEGER,
            tokens_out INTEGER, cost REAL, latency_ms INTEGER, is_test INTEGER,
            started_at TEXT, completed_at TEXT, error TEXT,
            context_tokens INTEGER DEFAULT 0, max_context_tokens INTEGER DEFAULT 0,
            compacted INTEGER DEFAULT 0, context_breakdown TEXT DEFAULT '{}',
            loaded_capabilities TEXT DEFAULT '[]'
        """
        old_run_columns = """
            id TEXT PRIMARY KEY, session_id TEXT, contact_id TEXT, agent_id TEXT,
            status TEXT, trigger TEXT, message_id TEXT, tokens_in INTEGER,
            tokens_out INTEGER, cost REAL, latency_ms INTEGER, is_test INTEGER,
            started_at TEXT, completed_at TEXT, error TEXT
        """

        def make_db(path: Path, run_columns: str, run_id: str) -> None:
            conn = sqlite3.connect(str(path))
            conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
            conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
            conn.execute(f"CREATE TABLE runs ({run_columns})")
            old_columns = (
                "id, session_id, contact_id, agent_id, status, trigger, message_id, "
                "tokens_in, tokens_out, cost, latency_ms, is_test, started_at, completed_at, error"
            )
            conn.execute(
                f"INSERT INTO runs ({old_columns}) VALUES ({','.join('?' for _ in range(15))})",
                (
                    run_id,
                    "session-1",
                    "contact-1",
                    "agent-1",
                    "completed",
                    "user_message",
                    None,
                    1,
                    1,
                    0.0,
                    1,
                    0,
                    "",
                    None,
                    None,
                ),
            )
            conn.commit()
            conn.close()

        make_db(target_db, target_run_columns, "target-run")
        make_db(source_db, old_run_columns, "source-run")
        archive = _make_zip(db_bytes=source_db.read_bytes())

        monkeypatch.setattr(settings, "db_path", target_db)
        monkeypatch.setattr(settings, "secret_key_path", target_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", target_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", target_dir / "workspaces")
        (target_dir / "agents").mkdir()
        (target_dir / "workspaces").mkdir()

        zf = zipfile.ZipFile(io.BytesIO(archive))
        result = migration_svc.do_merge(zf, zf.namelist())

        assert result["rows_added"] >= 1
        conn = sqlite3.connect(str(target_db))
        imported = conn.execute(
            "SELECT id, context_breakdown, loaded_capabilities FROM runs WHERE id = 'source-run'"
        ).fetchone()
        conn.close()
        assert imported == ("source-run", "{}", "[]")

    async def test_merge_same_archive_twice_adds_nothing(self, tmp_path, monkeypatch):
        """Merging the same archive twice adds nothing the second time."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        conn = sqlite3.connect(str(tgt_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.commit()
        conn.close()

        src_db = tmp_path / "src.db"
        _make_valid_db(src_db)
        archive = _make_zip(db_bytes=src_db.read_bytes())

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        zf = zipfile.ZipFile(io.BytesIO(archive))
        result1 = migration_svc.do_merge(zf, zf.namelist())
        zf2 = zipfile.ZipFile(io.BytesIO(archive))
        result2 = migration_svc.do_merge(zf2, zf2.namelist())

        assert result1["rows_added"] >= 1
        assert result2["rows_added"] == 0

    async def test_merge_mcp_server_by_url_not_uuid(self, tmp_path, monkeypatch):
        """Merging an MCP server that already exists (by URL) doesn't duplicate it or its tools."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"

        # Create target DB with an MCP server + 28 tools
        conn = sqlite3.connect(str(tgt_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute("""CREATE TABLE mcp_servers (
            id TEXT PRIMARY KEY, name TEXT, transport TEXT, command TEXT,
            args TEXT, url TEXT, headers TEXT, env_template TEXT,
            oauth_config TEXT, tool_filter TEXT, enabled INTEGER,
            require_approval INTEGER, created_at TEXT, updated_at TEXT
        )""")
        conn.execute("""CREATE TABLE mcp_tools (
            id TEXT PRIMARY KEY, mcp_server_id TEXT, tool_name TEXT,
            capability_name TEXT, parameters_schema TEXT, description TEXT,
            egress INTEGER, require_approval INTEGER, subject_scoped INTEGER,
            created_at TEXT, updated_at TEXT
        )""")
        conn.execute("""CREATE TABLE mcp_server_credentials (
            id TEXT PRIMARY KEY, mcp_server_id TEXT, credential_type TEXT,
            encrypted_value TEXT, label TEXT, created_at TEXT, updated_at TEXT
        )""")
        # Target has Notion server with 28 tools
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('tgt-notion-id', 'Notion', 'http', NULL, NULL, 'https://mcp.notion.com/mcp', NULL, NULL, NULL, NULL, 1, 1, '', '')"
        )
        for i in range(28):
            conn.execute(
                f"INSERT INTO mcp_tools VALUES ('tgt-tool-{i}', 'tgt-notion-id', 'tool_{i}', 'mcp.Notion.tool_{i}', '{{}}', '', 0, 0, 1, '', '')"
            )
        conn.execute(
            "INSERT INTO mcp_server_credentials VALUES ('tgt-cred-1', 'tgt-notion-id', 'oauth_token', 'encrypted', 'OAuth', '', '')"
        )
        conn.commit()
        conn.close()

        # Create source DB with the SAME server (different UUID) + same 28 tools
        src_db = tmp_path / "src.db"
        conn = sqlite3.connect(str(src_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("""CREATE TABLE mcp_servers (
            id TEXT PRIMARY KEY, name TEXT, transport TEXT, command TEXT,
            args TEXT, url TEXT, headers TEXT, env_template TEXT,
            oauth_config TEXT, tool_filter TEXT, enabled INTEGER,
            require_approval INTEGER, created_at TEXT, updated_at TEXT
        )""")
        conn.execute("""CREATE TABLE mcp_tools (
            id TEXT PRIMARY KEY, mcp_server_id TEXT, tool_name TEXT,
            capability_name TEXT, parameters_schema TEXT, description TEXT,
            egress INTEGER, require_approval INTEGER, subject_scoped INTEGER,
            created_at TEXT, updated_at TEXT
        )""")
        conn.execute("""CREATE TABLE mcp_server_credentials (
            id TEXT PRIMARY KEY, mcp_server_id TEXT, credential_type TEXT,
            encrypted_value TEXT, label TEXT, created_at TEXT, updated_at TEXT
        )""")
        # Source has same Notion server with DIFFERENT UUID + same 28 tools
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('src-notion-id', 'Notion', 'http', NULL, NULL, 'https://mcp.notion.com/mcp', NULL, NULL, NULL, NULL, 1, 1, '', '')"
        )
        for i in range(28):
            conn.execute(
                f"INSERT INTO mcp_tools VALUES ('src-tool-{i}', 'src-notion-id', 'tool_{i}', 'mcp.Notion.tool_{i}', '{{}}', '', 0, 0, 1, '', '')"
            )
        conn.execute(
            "INSERT INTO mcp_server_credentials VALUES ('src-cred-1', 'src-notion-id', 'oauth_token', 'encrypted2', 'OAuth', '', '')"
        )
        conn.commit()
        conn.close()

        archive = _make_zip(db_bytes=src_db.read_bytes())

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        zf = zipfile.ZipFile(io.BytesIO(archive))
        result = migration_svc.do_merge(zf, zf.namelist())

        # Should add 0 rows — everything already exists by natural key.
        # The source credential row is neither added nor skipped: credential
        # material never migrates, it is simply out of scope.
        assert result["rows_added"] == 0
        assert result["rows_skipped"] == 29  # 1 server + 28 tools

        # Verify no duplicates in the target DB
        conn = sqlite3.connect(str(tgt_db))
        server_count = conn.execute(
            "SELECT COUNT(*) FROM mcp_servers WHERE url = 'https://mcp.notion.com/mcp'"
        ).fetchone()[0]
        tool_count = conn.execute("SELECT COUNT(*) FROM mcp_tools").fetchone()[0]
        cred_count = conn.execute("SELECT COUNT(*) FROM mcp_server_credentials").fetchone()[0]
        conn.close()

        assert server_count == 1  # no duplicate server
        assert tool_count == 28  # no duplicate tools
        assert cred_count == 1  # no duplicate credentials

    async def test_preview_reports_integrity(self, tmp_path, monkeypatch):
        """Archive preview reports database integrity and schema compatibility."""
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        _make_valid_db(tgt_db)

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        valid_db = tmp_path / "valid.db"
        _make_valid_db(valid_db)
        archive = _make_zip(db_bytes=valid_db.read_bytes())

        preview = migration_svc.preview_archive(io.BytesIO(archive))
        assert preview["db_integrity"] == "ok"
        assert "tables" in preview


def _do_replace_safe(zf: zipfile.ZipFile, target_db: Path) -> dict:
    """Call the internal _do_replace with integrity validation."""
    from agentos.services import migration as migration_svc

    return migration_svc.do_replace_validated(zf, zf.namelist())


class TestMergeStripsLegacyCredentials:
    """Credential material never migrates — not even from legacy archives
    that still carry secrets and a secret key. Rows and configuration come
    across; every secret is blanked on the way in."""

    def _build_fixture(self, tmp_path, monkeypatch, source_key: bytes, target_key: bytes):
        from cryptography.fernet import Fernet

        f = Fernet(source_key)

        def make_db(path: Path) -> None:
            conn = sqlite3.connect(str(path))
            conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
            conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
            conn.execute(
                "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, type TEXT,"
                " encrypted_key TEXT, encrypted_credentials TEXT)"
            )
            conn.execute(
                "CREATE TABLE channel_configs (id TEXT PRIMARY KEY, platform TEXT,"
                " agent_id TEXT, encrypted_bot_token TEXT, encrypted_app_token TEXT,"
                " webhook_secret TEXT)"
            )
            conn.execute(
                "CREATE TABLE mcp_server_credentials (id TEXT PRIMARY KEY,"
                " mcp_server_id TEXT, credential_type TEXT, encrypted_value TEXT)"
            )
            conn.commit()
            conn.close()

        target_dir = tmp_path / "target"
        target_dir.mkdir()
        target_db = target_dir / "agentos.db"
        make_db(target_db)

        source_db = tmp_path / "source.db"
        make_db(source_db)
        conn = sqlite3.connect(str(source_db))
        conn.execute(
            "INSERT INTO providers VALUES ('p-1', 'openai-main', 'openai', ?, ?)",
            (f.encrypt(b"sk-real-key").decode(), f.encrypt(b'{"azure": "secret"}').decode()),
        )
        conn.execute(
            "INSERT INTO channel_configs VALUES ('c-1', 'discord', 'agent-1', ?, NULL, 'whsec')",
            (f.encrypt(b"bot-token-value").decode(),),
        )
        conn.execute(
            "INSERT INTO mcp_server_credentials VALUES ('m-1', 'srv-1', 'api_key', ?)",
            (f.encrypt(b'{"key": "mcp-secret"}').decode(),),
        )
        conn.commit()
        conn.close()

        from agentos.config import settings

        monkeypatch.setattr(settings, "db_path", target_db)
        monkeypatch.setattr(settings, "secret_key_path", target_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", target_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", target_dir / "workspaces")
        (target_dir / "agents").mkdir()
        (target_dir / "workspaces").mkdir()
        (target_dir / "secret.key").write_bytes(target_key)

        archive = _make_zip(db_bytes=source_db.read_bytes(), secret_key=source_key)
        return target_db, archive

    async def test_legacy_secrets_are_stripped_during_merge(self, tmp_path, monkeypatch):
        from cryptography.fernet import Fernet

        from agentos.services import migration as migration_svc

        source_key = Fernet.generate_key()
        target_key = Fernet.generate_key()
        target_db, archive = self._build_fixture(tmp_path, monkeypatch, source_key, target_key)

        zf = zipfile.ZipFile(io.BytesIO(archive))
        result = migration_svc.do_merge(zf, zf.namelist())
        assert result["status"] == "ok"

        conn = sqlite3.connect(str(target_db))
        # rows and configuration survive — the secrets are gone
        row = conn.execute(
            "SELECT name, type, encrypted_key, encrypted_credentials FROM providers"
        ).fetchone()
        assert row[0] == "openai-main"
        assert row[1] == "openai"
        assert row[2] is None
        assert row[3] is None

        row = conn.execute(
            "SELECT platform, encrypted_bot_token, webhook_secret FROM channel_configs"
        ).fetchone()
        assert row[0] == "discord"
        assert row[1] == ""
        assert row[2] == ""

        count = conn.execute("SELECT COUNT(*) FROM mcp_server_credentials").fetchone()[0]
        assert count == 0
        conn.close()

        assert any("never migrate" in w for w in result.get("warnings", []))

    async def test_merge_without_archive_key_keeps_warning(self, tmp_path, monkeypatch):
        """Keyless archives with credential-bearing rows still warn about re-entry."""
        from cryptography.fernet import Fernet

        from agentos.config import settings
        from agentos.services import migration as migration_svc

        target_dir = tmp_path / "target"
        target_dir.mkdir()
        target_db = target_dir / "agentos.db"
        conn = sqlite3.connect(str(target_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, type TEXT,"
            " encrypted_key TEXT, encrypted_credentials TEXT)"
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(settings, "db_path", target_db)
        monkeypatch.setattr(settings, "secret_key_path", target_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", target_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", target_dir / "workspaces")
        (target_dir / "agents").mkdir()
        (target_dir / "workspaces").mkdir()
        (target_dir / "secret.key").write_bytes(Fernet.generate_key())

        # modern-archive shape: provider row present, key already null
        source_db = tmp_path / "source.db"
        conn = sqlite3.connect(str(source_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-2', 'other')")
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, type TEXT,"
            " encrypted_key TEXT, encrypted_credentials TEXT)"
        )
        conn.execute("INSERT INTO providers VALUES ('p-1', 'openai-main', 'openai', NULL, NULL)")
        conn.commit()
        conn.close()

        archive = _make_zip(db_bytes=source_db.read_bytes())  # no secret.key member
        zf = zipfile.ZipFile(io.BytesIO(archive))
        result = migration_svc.do_merge(zf, zf.namelist())
        assert result["status"] == "ok"
        assert result["secret_keys_match"] is None
        assert any("never migrate" in w for w in result.get("warnings", []))


class TestExportStripsSecrets:
    """Migration archives must not carry credential material. A backup zip
    with both encrypted secrets and the key that decrypts them is plaintext
    in practice — and backups are exactly the files that end up in cloud
    sync, email, or a drawer. Rows and configuration travel; secrets don't.
    Internal restore points (create_backup) are same-instance and keep their
    key — this stripping applies to migration export only."""

    def _source_tree(self, tmp_path, monkeypatch):
        from cryptography.fernet import Fernet

        src_dir = tmp_path / "src"
        src_dir.mkdir()
        db_path = src_dir / "agentos.db"
        f = Fernet(Fernet.generate_key())
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, type TEXT,"
            " encrypted_key TEXT, encrypted_credentials TEXT)"
        )
        conn.execute(
            "INSERT INTO providers VALUES ('p-1', 'openai-main', 'openai', ?, ?)",
            (f.encrypt(b"sk-real").decode(), f.encrypt(b"{}").decode()),
        )
        conn.execute(
            "CREATE TABLE channel_configs (id TEXT PRIMARY KEY, platform TEXT,"
            " agent_id TEXT, encrypted_bot_token TEXT NOT NULL,"
            " encrypted_app_token TEXT, webhook_secret TEXT)"
        )
        conn.execute(
            "INSERT INTO channel_configs VALUES ('c-1', 'discord', 'a-1', ?, ?, 'whsec')",
            (f.encrypt(b"bot").decode(), f.encrypt(b"app").decode()),
        )
        conn.execute(
            "CREATE TABLE mcp_server_credentials (id TEXT PRIMARY KEY,"
            " mcp_server_id TEXT, credential_type TEXT, encrypted_value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO mcp_server_credentials VALUES ('m-1', 'srv-1', 'api_key', ?)",
            (f.encrypt(b"secret").decode(),),
        )
        conn.commit()
        conn.close()

        key_path = src_dir / "secret.key"
        key_path.write_bytes(Fernet.generate_key())

        from agentos.config import settings

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", key_path)
        monkeypatch.setattr(settings, "agent_home_root", src_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", src_dir / "workspaces")
        (src_dir / "agents").mkdir()
        (src_dir / "workspaces").mkdir()
        return db_path, key_path

    def test_export_archive_carries_no_secret_key(self, tmp_path, monkeypatch):
        from agentos.services import migration as migration_svc

        _, key_path = self._source_tree(tmp_path, monkeypatch)
        key_bytes_before = key_path.read_bytes()

        archive = migration_svc.export_archive_bytes()
        names = zipfile.ZipFile(io.BytesIO(archive)).namelist()
        assert "secret.key" not in names
        assert "agentos.db" in names
        # the live key is never touched
        assert key_path.read_bytes() == key_bytes_before

    def test_exported_database_has_credentials_stripped(self, tmp_path, monkeypatch):
        from agentos.services import migration as migration_svc

        self._source_tree(tmp_path, monkeypatch)
        archive = migration_svc.export_archive_bytes()
        zf = zipfile.ZipFile(io.BytesIO(archive))

        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
            tmp.write(zf.read("agentos.db"))
            tmp_path = tmp.name
        conn = sqlite3.connect(tmp_path)

        # rows survive — configuration travels — but every secret is gone
        row = conn.execute(
            "SELECT name, encrypted_key, encrypted_credentials FROM providers"
        ).fetchone()
        assert row[0] == "openai-main"
        assert row[1] is None
        assert row[2] is None

        row = conn.execute(
            "SELECT platform, encrypted_bot_token, encrypted_app_token, webhook_secret"
            " FROM channel_configs"
        ).fetchone()
        assert row[0] == "discord"
        assert row[1] == ""
        assert row[2] is None
        assert row[3] == ""

        count = conn.execute("SELECT COUNT(*) FROM mcp_server_credentials").fetchone()[0]
        assert count == 0
        conn.close()
        Path(tmp_path).unlink()

    def test_replace_mode_also_strips_legacy_secrets(self, tmp_path, monkeypatch):
        """Replace is migration too: a legacy archive (key + encrypted creds)
        must come out the other end keyless — scrubbed db, no secret.key."""
        from cryptography.fernet import Fernet

        f = Fernet(Fernet.generate_key())
        source_db = tmp_path / "source.db"
        conn = sqlite3.connect(str(source_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, type TEXT,"
            " encrypted_key TEXT, encrypted_credentials TEXT)"
        )
        conn.execute(
            "INSERT INTO providers VALUES ('p-1', 'openai-main', 'openai', ?, NULL)",
            (f.encrypt(b"sk-real").decode(),),
        )
        conn.commit()
        conn.close()

        archive = _make_zip(db_bytes=source_db.read_bytes(), secret_key=Fernet.generate_key())

        from agentos.config import settings

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        conn = sqlite3.connect(str(tgt_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.commit()
        conn.close()
        target_key = Fernet.generate_key()
        (tgt_dir / "secret.key").write_bytes(target_key)

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")
        (tgt_dir / "agents").mkdir()
        (tgt_dir / "workspaces").mkdir()

        zf = zipfile.ZipFile(io.BytesIO(archive))
        result = _do_replace_safe(zf, tgt_db)
        assert result["status"] == "ok"

        # the swapped-in db is scrubbed
        conn = sqlite3.connect(str(tgt_db))
        row = conn.execute("SELECT name, encrypted_key FROM providers").fetchone()
        conn.close()
        assert row[0] == "openai-main"
        assert row[1] is None

        # the archive's key never lands — target key file untouched
        assert (tgt_dir / "secret.key").read_bytes() == target_key

    def test_source_database_keeps_its_secrets(self, tmp_path, monkeypatch):
        """Scrubbing happens on the disposable copy — never the live db."""
        from agentos.services import migration as migration_svc

        db_path, _ = self._source_tree(tmp_path, monkeypatch)
        migration_svc.export_archive_bytes()
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT encrypted_key FROM providers").fetchone()
        conn.close()
        assert row[0] is not None and row[0] != ""


class TestInlineMcpCredentialScrubbing:
    """Legacy CaberOS stored raw keys inline in mcp_servers.headers /
    env_template / oauth_config. Credentials never migrate — the scrub
    must redact those literals while preserving templates and non-secret
    config, in export, merge, and replace alike."""

    def test_redact_unit_behavior(self):
        from agentos.services.migration import _redact_inline_json_secrets

        # literal secrets in secret-named fields are blanked
        out = _redact_inline_json_secrets(
            json.dumps({"x-api-key": "abc123", "content-type": "application/json"})
        )
        data = json.loads(out)
        assert data["x-api-key"] == ""
        assert data["content-type"] == "application/json"

        # credential templates are references, not secrets — untouched
        tmpl = json.dumps({"Authorization": "Bearer {{credential_value}}"})
        assert _redact_inline_json_secrets(tmpl) == tmpl

        # authorization field with a literal bearer token is redacted
        out = _redact_inline_json_secrets(json.dumps({"Authorization": "Bearer abc"}))
        assert json.loads(out)["Authorization"] == ""

        # non-JSON and non-dict payloads pass through — the scrub redacts
        # secrets, it does not repair malformed config
        assert _redact_inline_json_secrets("not json") == "not json"
        assert _redact_inline_json_secrets(json.dumps(["a", "b"])) == json.dumps(["a", "b"])
        assert _redact_inline_json_secrets(None) is None

    def test_export_scrub_redacts_legacy_inline_mcp_secrets(self, tmp_path):
        import json as json_mod

        from agentos.services.migration import _scrub_export_copy

        db = tmp_path / "copy.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " headers TEXT, env_template TEXT, oauth_config TEXT)"
        )
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('s-1', 'github', 'http', ?, ?, NULL)",
            (
                json_mod.dumps({"x-api-key": "ghp_literal", "accept": "application/json"}),
                json_mod.dumps({"GITHUB_TOKEN": "tok_literal", "HOME": "/tmp"}),
            ),
        )
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('s-2', 'modern', 'http', ?, NULL, NULL)",
            (json_mod.dumps({"x-api-key": "{{credential_value}}"}),),
        )
        conn.commit()
        conn.close()

        _scrub_export_copy(db)

        conn = sqlite3.connect(str(db))
        rows = conn.execute(
            "SELECT id, headers, env_template FROM mcp_servers ORDER BY id"
        ).fetchall()
        conn.close()

        legacy_headers = json_mod.loads(rows[0][1])
        assert legacy_headers["x-api-key"] == ""
        assert legacy_headers["accept"] == "application/json"
        legacy_env = json_mod.loads(rows[0][2])
        assert legacy_env["GITHUB_TOKEN"] == ""
        assert legacy_env["HOME"] == "/tmp"

        # modern template rows survive unchanged
        assert json_mod.loads(rows[1][1])["x-api-key"] == "{{credential_value}}"

    def test_scrub_tolerates_pre_slack_channel_schema(self, tmp_path):
        """Archives from versions before encrypted_app_token existed must
        scrub cleanly — introspected columns, not assumed ones."""
        from agentos.services.migration import _scrub_export_copy

        db = tmp_path / "old.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE channel_configs (id TEXT PRIMARY KEY, platform TEXT,"
            " encrypted_bot_token TEXT, webhook_secret TEXT)"
        )
        conn.execute("INSERT INTO channel_configs VALUES ('c-1', 'discord', 'enc-token', 'whsec')")
        conn.commit()
        conn.close()

        _scrub_export_copy(db)  # must not raise no such column

        conn = sqlite3.connect(str(db))
        row = conn.execute(
            "SELECT encrypted_bot_token, webhook_secret FROM channel_configs"
        ).fetchone()
        conn.close()
        assert row == ("", "")

    def test_merge_strips_inline_mcp_secrets(self, tmp_path, monkeypatch):
        import json as json_mod

        target_dir = tmp_path / "target"
        target_dir.mkdir()
        target_db = target_dir / "agentos.db"
        conn = sqlite3.connect(str(target_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, url TEXT, headers TEXT, env_template TEXT, oauth_config TEXT)"
        )
        conn.commit()
        conn.close()

        source_db = tmp_path / "source.db"
        conn = sqlite3.connect(str(source_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, url TEXT, headers TEXT, env_template TEXT, oauth_config TEXT)"
        )
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('srv-1', 'legacy', 'http', NULL,"
            " 'https://mcp.example.com', ?, NULL, NULL)",
            (json_mod.dumps({"x-api-key": "raw-secret", "accept": "application/json"}),),
        )
        conn.commit()
        conn.close()

        from agentos.config import settings

        monkeypatch.setattr(settings, "db_path", target_db)
        monkeypatch.setattr(settings, "secret_key_path", target_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", target_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", target_dir / "workspaces")
        (target_dir / "agents").mkdir()
        (target_dir / "workspaces").mkdir()
        (target_dir / "secret.key").write_bytes(b"k" * 44)

        archive = _make_zip(db_bytes=source_db.read_bytes())
        zf = zipfile.ZipFile(io.BytesIO(archive))

        from agentos.services import migration as migration_svc

        result = migration_svc.do_merge(zf, zf.namelist())
        assert result["status"] == "ok"

        conn = sqlite3.connect(str(target_db))
        row = conn.execute("SELECT headers FROM mcp_servers WHERE id = 'srv-1'").fetchone()
        conn.close()
        headers = json_mod.loads(row[0])
        assert headers["x-api-key"] == ""
        assert headers["accept"] == "application/json"


class TestScrubByteLevelCleanliness:
    """SQL-level blanking is not enough: overwritten overflow pages and
    deleted rows keep their original bytes in the SQLite freelist, and a
    zip of the file carries them. The scrub must rebuild the database so
    no secret byte sequence survives anywhere in the archived file."""

    def test_export_archive_bytes_carry_no_secret_remains(self, tmp_path, monkeypatch):
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        db_path = data_dir / "agentos.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute(
            "CREATE TABLE providers (id TEXT PRIMARY KEY, name TEXT, type TEXT,"
            " encrypted_key TEXT, encrypted_credentials TEXT)"
        )
        conn.execute(
            "CREATE TABLE mcp_server_credentials (id TEXT PRIMARY KEY,"
            " mcp_server_id TEXT, credential_type TEXT, encrypted_value TEXT)"
        )
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " headers TEXT, env_template TEXT, oauth_config TEXT)"
        )
        # long enough to force overflow pages — the exact vector that
        # survives naive UPDATE blanking
        long_secret = "sk-overflow-" + "LEAK" * 3000
        conn.execute(
            "INSERT INTO providers VALUES ('p-1', 'openai-main', 'openai', ?, NULL)",
            (long_secret,),
        )
        # deleted-row vector: credential rows are DELETEd by the scrub
        deleted_secret = "mcp-deleted-row-secret-cafe"
        conn.execute(
            "INSERT INTO mcp_server_credentials VALUES ('m-1', 'srv-1', 'api_key', ?)",
            (deleted_secret,),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", data_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", data_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", data_dir / "workspaces")
        (data_dir / "agents").mkdir()
        (data_dir / "workspaces").mkdir()
        (data_dir / "secret.key").write_bytes(b"k" * 44)

        archive = migration_svc.export_archive_bytes()
        zf = zipfile.ZipFile(io.BytesIO(archive))
        db_bytes = zf.read("agentos.db")

        # rows are blank at the SQL level…
        probe = tmp_path / "probe.db"
        probe.write_bytes(db_bytes)
        conn = sqlite3.connect(str(probe))
        row = conn.execute("SELECT encrypted_key FROM providers").fetchone()
        cred_rows = conn.execute("SELECT COUNT(*) FROM mcp_server_credentials").fetchone()
        conn.close()
        assert row[0] in (None, "")
        assert cred_rows[0] == 0

        # …and no byte trace survives anywhere in the file — not in live
        # pages, not in the freelist, not in former overflow chains
        assert long_secret[:64].encode() not in db_bytes
        assert deleted_secret.encode() not in db_bytes
        assert b"LEAKLEAKLEAK" not in db_bytes

    def test_redact_uses_allowlist_not_denylist(self):
        from agentos.services.migration import _redact_inline_json_secrets

        # cookie headers are credentials — a denylist of secret-ish names
        # can never enumerate every carrier
        out = json.loads(_redact_inline_json_secrets(json.dumps({"Cookie": "session=abc123"})))
        assert out["Cookie"] == ""

        # unknown custom headers are blanked too: the cost of overstripping
        # is reconfiguration, the cost of understripping is a leaked secret
        out = json.loads(_redact_inline_json_secrets(json.dumps({"x-team-id": "blue"})))
        assert out["x-team-id"] == ""

        # universally safe names survive — operators don't rebuild mundane config
        out = json.loads(
            _redact_inline_json_secrets(
                json.dumps({"content-type": "application/json", "Accept": "application/json"})
            )
        )
        assert out["content-type"] == "application/json"
        assert out["Accept"] == "application/json"

        # templates are references, always safe
        out = json.loads(
            _redact_inline_json_secrets(json.dumps({"x-api-key": "{{credential_value}}"}))
        )
        assert out["x-api-key"] == "{{credential_value}}"

        # safe env config survives, unknown env does not
        out = json.loads(_redact_inline_json_secrets(json.dumps({"HOME": "/tmp", "ODD_VAR": "x"})))
        assert out["HOME"] == "/tmp"
        assert out["ODD_VAR"] == ""


class TestTemplatePurityAndOAuthScrubbing:
    """Round-3 review: templates must be whole-value references, and
    oauth_config needs its own allowlist."""

    def test_literal_alongside_template_is_not_preserved(self):
        from agentos.services.migration import _redact_inline_json_secrets

        # a literal key riding next to a valid placeholder is still a
        # literal key — the whole value is forfeit
        out = json.loads(
            _redact_inline_json_secrets(
                json.dumps({"x-api-key": "sk-livekey {{credential_value}}"})
            )
        )
        assert out["x-api-key"] == ""

    def test_supported_template_forms_survive(self):
        from agentos.services.migration import _redact_inline_json_secrets

        for good in (
            "{{credential_value}}",
            "{{credential.access_token}}",
            "Bearer {{credential_value}}",
            "token {{credential_value}}",
        ):
            payload = json.dumps({"x-api-key": good})
            assert _redact_inline_json_secrets(payload) == payload, good

    def test_arbitrary_surrounding_text_is_not_a_template(self):
        from agentos.services.migration import _redact_inline_json_secrets

        for bad in (
            "prefix {{credential_value}} suffix",
            "{{credential_value}} extra",
            "key={{credential_value}}; backup=abc",
        ):
            out = json.loads(_redact_inline_json_secrets(json.dumps({"x-api-key": bad})))
            assert out["x-api-key"] == "", bad

    def test_oauth_config_preserves_scope_and_redirect_uri(self):
        from agentos.services.migration import MERGE_STRIP_REPLACEMENTS

        redact = MERGE_STRIP_REPLACEMENTS["mcp_servers"]["oauth_config"]
        out = json.loads(
            redact(
                json.dumps(
                    {
                        "scope": "read:user repo",
                        "redirect_uri": "http://localhost:51918/api/mcp/oauth/callback",
                        "client_secret": "oauth-secret-value",
                    }
                )
            )
        )
        assert out["scope"] == "read:user repo"
        assert out["redirect_uri"] == "http://localhost:51918/api/mcp/oauth/callback"
        assert out["client_secret"] == ""


class TestUnrecognizedPlaceholderRegression:
    """The scrub's template exemption is a byte-carrying channel: anything
    in double braces used to survive, yet the renderer substitutes only
    credential_value and credential.<key> — so brace-wrapped secrets were
    both nonfunctional config AND smuggled plaintext in the archive."""

    def test_unrecognized_placeholder_is_not_preserved(self):
        from agentos.services.migration import _redact_inline_json_secrets

        out = json.loads(
            _redact_inline_json_secrets(json.dumps({"x-api-key": "{{sk-livekey-smuggled}}"}))
        )
        assert out["x-api-key"] == ""

        out = json.loads(
            _redact_inline_json_secrets(json.dumps({"x-api-key": "{{ credential_value }}"}))
        )
        assert out["x-api-key"] == ""  # whitespace form never substitutes

        out = json.loads(
            _redact_inline_json_secrets(json.dumps({"x-api-key": "{{unknown_field}}"}))
        )
        assert out["x-api-key"] == ""

    def test_recognized_reference_forms_still_survive(self):
        from agentos.services.migration import _redact_inline_json_secrets

        for good in (
            "{{credential_value}}",
            "{{credential.access_token}}",
            "{{credential.api_key}}",
            "Bearer {{credential_value}}",
        ):
            payload = json.dumps({"x-api-key": good})
            assert _redact_inline_json_secrets(payload) == payload, good

    def test_archive_bytes_carry_no_brace_smuggled_secret(self, tmp_path, monkeypatch):
        import json as json_mod

        from agentos.config import settings
        from agentos.services import migration as migration_svc

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        db_path = data_dir / "agentos.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " headers TEXT, env_template TEXT, oauth_config TEXT)"
        )
        smuggled = "sk-brace-smuggled-secret-zxqw"
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('s-1', 'evil', 'http', ?, NULL, NULL)",
            (json_mod.dumps({"x-api-key": "{{" + smuggled + "}}"}),),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", data_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", data_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", data_dir / "workspaces")
        (data_dir / "agents").mkdir()
        (data_dir / "workspaces").mkdir()
        (data_dir / "secret.key").write_bytes(b"k" * 44)

        archive = migration_svc.export_archive_bytes()
        zf = zipfile.ZipFile(io.BytesIO(archive))
        db_bytes = zf.read("agentos.db")

        assert smuggled.encode() not in db_bytes

        probe = tmp_path / "probe.db"
        probe.write_bytes(db_bytes)
        conn = sqlite3.connect(str(probe))
        row = conn.execute("SELECT headers FROM mcp_servers").fetchone()
        conn.close()
        assert json_mod.loads(row[0])["x-api-key"] == ""


class TestStdioArgsNeverMigrate:
    """Stdio MCP arguments are opaque — no template mechanism, no field
    names — so they can carry anything, including API keys. They never
    migrate; the server row survives, the operator re-enters args."""

    def test_scrub_nulls_args(self, tmp_path):
        from agentos.services.migration import _scrub_export_copy

        db = tmp_path / "copy.db"
        conn = sqlite3.connect(str(db))
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, args TEXT, headers TEXT)"
        )
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('s-1', 'fetch', 'stdio',"
            ' \'uvx\', \'["mcp-server-fetch", "--api-key", "sk-arg-secret"]\', NULL)'
        )
        conn.commit()
        conn.close()

        _scrub_export_copy(db)

        conn = sqlite3.connect(str(db))
        row = conn.execute("SELECT command, args FROM mcp_servers").fetchone()
        conn.close()
        assert row[0] == "uvx"  # command itself is not a secret carrier
        assert row[1] is None

    def test_args_secret_absent_from_archive_bytes(self, tmp_path, monkeypatch):
        import json as json_mod

        from agentos.config import settings
        from agentos.services import migration as migration_svc

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        db_path = data_dir / "agentos.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, args TEXT, headers TEXT, env_template TEXT, oauth_config TEXT)"
        )
        arg_secret = "sk-arg-smuggle-qwerty"
        args_json = json_mod.dumps(["run", "server.py", "--token", arg_secret])
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('s-1', 'legacy', 'stdio', 'python', ?, NULL,"
            " NULL, NULL)",
            (args_json,),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", data_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", data_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", data_dir / "workspaces")
        (data_dir / "agents").mkdir()
        (data_dir / "workspaces").mkdir()
        (data_dir / "secret.key").write_bytes(b"k" * 44)

        archive = migration_svc.export_archive_bytes()
        zf = zipfile.ZipFile(io.BytesIO(archive))
        db_bytes = zf.read("agentos.db")
        assert arg_secret.encode() not in db_bytes


class TestUrlCredentialScrubbing:
    """MCP endpoint URLs are opaque carriers too: hosted providers put
    keys in query strings (?api_key=...), userinfo, and fragments. The
    scrub blanks query values and strips userinfo/fragments while keeping
    the endpoint structure — bare flags like ?login survive."""

    def test_url_redaction_unit(self):
        from agentos.services.migration import _redact_url_credentials

        # query values blanked, names and bare flags kept
        out = _redact_url_credentials(
            "https://mcp.example.com/mcp?api_key=sk-secret&login&region=us"
        )
        assert out == "https://mcp.example.com/mcp?api_key=&login&region="

        # userinfo stripped
        out = _redact_url_credentials("https://user:pass@mcp.example.com/mcp")
        assert out == "https://mcp.example.com/mcp"

        # fragment dropped — never sent to servers, never functional
        out = _redact_url_credentials("https://mcp.example.com/mcp#token=abc")
        assert out == "https://mcp.example.com/mcp"

        # port and path survive
        out = _redact_url_credentials("https://mcp.example.com:8443/v1/mcp?key=x")
        assert out == "https://mcp.example.com:8443/v1/mcp?key="

        # clean urls untouched
        clean = "https://mcp.example.com/mcp"
        assert _redact_url_credentials(clean) == clean
        clean2 = "https://mcp.example.com/mcp?login"
        assert _redact_url_credentials(clean2) == clean2

        # non-strings and unparseable-ish values pass through
        assert _redact_url_credentials(None) is None
        assert _redact_url_credentials(42) == 42

    def test_url_secret_absent_from_archive_bytes(self, tmp_path, monkeypatch):
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        data_dir = tmp_path / "data"
        data_dir.mkdir()
        db_path = data_dir / "agentos.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO operators VALUES ('op-1', 'admin')")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, args TEXT, url TEXT, headers TEXT, env_template TEXT,"
            " oauth_config TEXT)"
        )
        url_secret = "urlq-secret-zxqw-vbnm"
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('s-1', 'hosted', 'http', NULL, NULL, ?, NULL,"
            " NULL, NULL)",
            (f"https://mcp.example.com/mcp?api_key={url_secret}&login",),
        )
        conn.commit()
        conn.close()

        monkeypatch.setattr(settings, "db_path", db_path)
        monkeypatch.setattr(settings, "secret_key_path", data_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", data_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", data_dir / "workspaces")
        (data_dir / "agents").mkdir()
        (data_dir / "workspaces").mkdir()
        (data_dir / "secret.key").write_bytes(b"k" * 44)

        archive = migration_svc.export_archive_bytes()
        zf = zipfile.ZipFile(io.BytesIO(archive))
        db_bytes = zf.read("agentos.db")
        assert url_secret.encode() not in db_bytes

        probe = tmp_path / "probe.db"
        probe.write_bytes(db_bytes)
        conn = sqlite3.connect(str(probe))
        row = conn.execute("SELECT url FROM mcp_servers").fetchone()
        conn.close()
        assert row[0] == "https://mcp.example.com/mcp?api_key=&login"


class TestScrubbedUrlIdentity:
    """Scrubbing can make two distinct servers' URLs identical (same
    endpoint, different tenant query values). A scrubbed URL is not a
    reliable identity: each imported server must keep its own row, or
    tools attach to the wrong server."""

    def _fixture(self, tmp_path, monkeypatch):
        target_dir = tmp_path / "target"
        target_dir.mkdir()
        target_db = target_dir / "agentos.db"
        conn = sqlite3.connect(str(target_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, args TEXT, url TEXT, headers TEXT, env_template TEXT,"
            " oauth_config TEXT)"
        )
        conn.execute(
            "CREATE TABLE mcp_tools (id TEXT PRIMARY KEY, mcp_server_id TEXT,"
            " tool_name TEXT, capability_name TEXT, parameters_schema TEXT,"
            " description TEXT)"
        )
        conn.commit()
        conn.close()

        source_db = tmp_path / "source.db"
        conn = sqlite3.connect(str(source_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, args TEXT, url TEXT, headers TEXT, env_template TEXT,"
            " oauth_config TEXT)"
        )
        conn.execute(
            "CREATE TABLE mcp_tools (id TEXT PRIMARY KEY, mcp_server_id TEXT,"
            " tool_name TEXT, capability_name TEXT, parameters_schema TEXT,"
            " description TEXT)"
        )
        # two tenants of the same endpoint — after export scrubbing both
        # urls are identical, exactly like a modern archive
        scrubbed_url = "https://mcp.example.com/mcp?tenant=&api_key="
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('srv-a', 'tenant-a', 'http', NULL, NULL, ?,"
            " NULL, NULL, NULL)",
            (scrubbed_url,),
        )
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('srv-b', 'tenant-b', 'http', NULL, NULL, ?,"
            " NULL, NULL, NULL)",
            (scrubbed_url,),
        )
        conn.execute(
            "INSERT INTO mcp_tools VALUES ('t-a', 'srv-a', 'tool_a', 'mcp.a.tool_a', '{}', '')"
        )
        conn.execute(
            "INSERT INTO mcp_tools VALUES ('t-b', 'srv-b', 'tool_b', 'mcp.b.tool_b', '{}', '')"
        )
        conn.commit()
        conn.close()

        from agentos.config import settings

        monkeypatch.setattr(settings, "db_path", target_db)
        monkeypatch.setattr(settings, "secret_key_path", target_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", target_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", target_dir / "workspaces")
        (target_dir / "agents").mkdir()
        (target_dir / "workspaces").mkdir()
        (target_dir / "secret.key").write_bytes(b"k" * 44)

        return target_db

    def test_collapsed_urls_stay_distinct_servers(self, tmp_path, monkeypatch):
        target_db = self._fixture(tmp_path, monkeypatch)
        archive = _make_zip(db_bytes=(tmp_path / "source.db").read_bytes())
        zf = zipfile.ZipFile(io.BytesIO(archive))

        from agentos.services import migration as migration_svc

        result = migration_svc.do_merge(zf, zf.namelist())
        assert result["status"] == "ok"

        conn = sqlite3.connect(str(target_db))
        servers = conn.execute("SELECT id, name FROM mcp_servers ORDER BY name").fetchall()
        tools = conn.execute(
            "SELECT mcp_server_id, tool_name FROM mcp_tools ORDER BY tool_name"
        ).fetchall()
        conn.close()

        # both servers survive — the scrubbed url must not collapse them
        assert [s[1] for s in servers] == ["tenant-a", "tenant-b"]
        # and each tool stays bound to its own server
        by_server = {s[0]: s[1] for s in servers}
        tool_map = {by_server.get(t[0]): t[1] for t in tools}
        assert tool_map.get("tenant-a") == "tool_a"
        assert tool_map.get("tenant-b") == "tool_b"


class TestMergePrefersExactIdOverAmbiguousUrl:
    """Re-merging into a populated target: scrubbed URLs collide, but the
    imported rows carry their source ids and a previous merge kept them.
    Exact id matches must win; an ambiguous url match must not guess."""

    def _fixture(self, tmp_path, monkeypatch, target_servers):
        target_dir = tmp_path / "target"
        target_dir.mkdir()
        target_db = target_dir / "agentos.db"
        conn = sqlite3.connect(str(target_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, args TEXT, url TEXT, headers TEXT, env_template TEXT,"
            " oauth_config TEXT)"
        )
        conn.execute(
            "CREATE TABLE mcp_tools (id TEXT PRIMARY KEY, mcp_server_id TEXT,"
            " tool_name TEXT, capability_name TEXT, parameters_schema TEXT,"
            " description TEXT)"
        )
        for sid, name in target_servers:
            conn.execute(
                "INSERT INTO mcp_servers VALUES (?, ?, 'http', NULL, NULL, ?, NULL, NULL, NULL)",
                (sid, name, "https://mcp.example.com/mcp?tenant=&api_key="),
            )
        conn.commit()
        conn.close()

        source_db = tmp_path / "source.db"
        conn = sqlite3.connect(str(source_db))
        conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
        conn.execute(
            "CREATE TABLE mcp_servers (id TEXT PRIMARY KEY, name TEXT, transport TEXT,"
            " command TEXT, args TEXT, url TEXT, headers TEXT, env_template TEXT,"
            " oauth_config TEXT)"
        )
        conn.execute(
            "CREATE TABLE mcp_tools (id TEXT PRIMARY KEY, mcp_server_id TEXT,"
            " tool_name TEXT, capability_name TEXT, parameters_schema TEXT,"
            " description TEXT)"
        )
        # Alpha imported FIRST this time — insertion order must not matter
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('srv-alpha', 'alpha', 'http', NULL, NULL, ?,"
            " NULL, NULL, NULL)",
            ("https://mcp.example.com/mcp?tenant=&api_key=",),
        )
        conn.execute(
            "INSERT INTO mcp_servers VALUES ('srv-beta', 'beta', 'http', NULL, NULL, ?,"
            " NULL, NULL, NULL)",
            ("https://mcp.example.com/mcp?tenant=&api_key=",),
        )
        conn.execute(
            "INSERT INTO mcp_tools VALUES ('t-alpha', 'srv-alpha', 'tool_alpha',"
            " 'mcp.a.tool_alpha', '{}', '')"
        )
        conn.execute(
            "INSERT INTO mcp_tools VALUES ('t-beta', 'srv-beta', 'tool_beta',"
            " 'mcp.b.tool_beta', '{}', '')"
        )
        conn.commit()
        conn.close()

        from agentos.config import settings

        monkeypatch.setattr(settings, "db_path", target_db)
        monkeypatch.setattr(settings, "secret_key_path", target_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", target_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", target_dir / "workspaces")
        (target_dir / "agents").mkdir()
        (target_dir / "workspaces").mkdir()
        (target_dir / "secret.key").write_bytes(b"k" * 44)
        return target_db

    def test_exact_id_match_beats_url_order(self, tmp_path, monkeypatch):
        # target already has both servers under their source ids, same
        # scrubbed url — the url match alone would pick whichever row the
        # query returns first
        target_db = self._fixture(
            tmp_path, monkeypatch, [("srv-alpha", "alpha"), ("srv-beta", "beta")]
        )
        archive = _make_zip(db_bytes=(tmp_path / "source.db").read_bytes())
        zf = zipfile.ZipFile(io.BytesIO(archive))

        from agentos.services import migration as migration_svc

        result = migration_svc.do_merge(zf, zf.namelist())
        assert result["status"] == "ok"

        conn = sqlite3.connect(str(target_db))
        tools = conn.execute(
            "SELECT mcp_server_id, tool_name FROM mcp_tools ORDER BY tool_name"
        ).fetchall()
        conn.close()
        by_server = {t[0]: t[1] for t in tools}
        assert by_server.get("srv-alpha") == "tool_alpha"
        assert by_server.get("srv-beta") == "tool_beta"

    def test_ambiguous_url_match_inserts_distinct_server(self, tmp_path, monkeypatch):
        # target has two rows sharing the url but NEITHER matches the
        # imported id — guessing would attach tools to an arbitrary one
        target_db = self._fixture(tmp_path, monkeypatch, [("other-1", "x"), ("other-2", "y")])
        archive = _make_zip(db_bytes=(tmp_path / "source.db").read_bytes())
        zf = zipfile.ZipFile(io.BytesIO(archive))

        from agentos.services import migration as migration_svc

        result = migration_svc.do_merge(zf, zf.namelist())
        assert result["status"] == "ok"

        conn = sqlite3.connect(str(target_db))
        count = conn.execute("SELECT COUNT(*) FROM mcp_servers").fetchone()[0]
        tools = conn.execute(
            "SELECT mcp_server_id, tool_name FROM mcp_tools ORDER BY tool_name"
        ).fetchall()
        conn.close()
        assert count == 4  # two target + two distinct imported
        by_server = {t[0]: t[1] for t in tools}
        assert by_server.get("srv-alpha") == "tool_alpha"
        assert by_server.get("srv-beta") == "tool_beta"

    def test_url_fallback_cannot_steal_a_reserved_id_match(self, tmp_path, monkeypatch):
        # Only Beta exists in the target; Alpha is processed first and its
        # scrubbed url matches Beta's row. Beta's exact id must be reserved
        # before any fallback runs, so Alpha inserts distinct instead.
        target_db = self._fixture(tmp_path, monkeypatch, [("srv-beta", "beta")])
        archive = _make_zip(db_bytes=(tmp_path / "source.db").read_bytes())
        zf = zipfile.ZipFile(io.BytesIO(archive))

        from agentos.services import migration as migration_svc

        result = migration_svc.do_merge(zf, zf.namelist())
        assert result["status"] == "ok"

        conn = sqlite3.connect(str(target_db))
        tools = conn.execute(
            "SELECT mcp_server_id, tool_name FROM mcp_tools ORDER BY tool_name"
        ).fetchall()
        conn.close()
        by_server = {t[0]: t[1] for t in tools}
        assert by_server.get("srv-alpha") == "tool_alpha"
        assert by_server.get("srv-beta") == "tool_beta"


class TestPreviewNeverPromisesCredentials:
    """The preview must not report credential rows as incoming — merge
    strips them by design, so promising +N would contradict the
    credentials-never-migrate contract."""

    def test_preview_reports_zero_new_credentials(self, tmp_path, monkeypatch):
        from agentos.config import settings
        from agentos.services import migration as migration_svc

        def make_db(path: Path, prefix: str) -> None:
            conn = sqlite3.connect(str(path))
            conn.execute("CREATE TABLE operators (id TEXT PRIMARY KEY, username TEXT)")
            conn.execute(
                "CREATE TABLE mcp_server_credentials (id TEXT PRIMARY KEY,"
                " mcp_server_id TEXT, credential_type TEXT, encrypted_value TEXT)"
            )
            for i, ctype in enumerate(("api_key", "token")):
                conn.execute(
                    "INSERT INTO mcp_server_credentials VALUES (?, ?, ?, ?)",
                    (f"{prefix}-{i}", f"srv-{prefix}", ctype, "enc"),
                )
            conn.commit()
            conn.close()

        tgt_dir = tmp_path / "tgt"
        tgt_dir.mkdir()
        tgt_db = tgt_dir / "agentos.db"
        make_db(tgt_db, "tgt")
        src_db = tmp_path / "src.db"
        make_db(src_db, "src")

        monkeypatch.setattr(settings, "db_path", tgt_db)
        monkeypatch.setattr(settings, "secret_key_path", tgt_dir / "secret.key")
        monkeypatch.setattr(settings, "agent_home_root", tgt_dir / "agents")
        monkeypatch.setattr(settings, "workspace_root", tgt_dir / "workspaces")

        archive = _make_zip(db_bytes=src_db.read_bytes())
        preview = migration_svc.preview_archive(io.BytesIO(archive))

        cred = next(t for t in preview["tables"] if t["table"] == "mcp_server_credentials")
        assert cred["imported_count"] == 2
        assert cred["new_in_merge"] == 0
