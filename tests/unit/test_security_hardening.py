"""Regression tests for security and hardening fixes."""
import os
import stat

import pytest
from fastapi import HTTPException


class TestRateLimitClientNormalization:
    def test_known_clients_are_normalized(self):
        from codedna.daemon.middleware import normalize_client_id

        assert normalize_client_id("CLI") == "cli"
        assert normalize_client_id(" vscode-extension ") == "vscode-extension"

    def test_unknown_clients_share_one_bucket(self):
        from codedna.daemon.middleware import normalize_client_id

        assert normalize_client_id("random-1") == "unknown"
        assert normalize_client_id("random-2") == "unknown"
        assert normalize_client_id(None) == "unknown"


class TestLoopbackDetection:
    def test_loopback_and_nonloopback_hosts(self):
        from codedna.daemon.middleware import LocalhostOnlyMiddleware

        middleware = LocalhostOnlyMiddleware(app=lambda scope, receive, send: None)
        assert middleware._is_loopback("127.0.0.1")
        assert middleware._is_loopback("127.10.20.30")
        assert middleware._is_loopback("::1")
        assert middleware._is_loopback("localhost")
        assert not middleware._is_loopback("192.168.1.20")
        assert not middleware._is_loopback("127.evil.example")
        assert not middleware._is_loopback("")


class TestScanFileBoundaries:
    def test_read_content_for_tracked_repo(self, sample_git_repo, temp_dir):
        from codedna.daemon.routes import _read_scan_content
        from codedna.db.schema import add_repo
        from codedna.db.session import get_raw_connection, init_database

        init_database()
        conn = get_raw_connection()
        try:
            repo_id = add_repo(conn, str(sample_git_repo), "test_repo", "python")
            assert "def main" in _read_scan_content(conn, repo_id, str(sample_git_repo / "main.py"))

            outside = temp_dir / "secret.py"
            outside.write_text("SECRET = 1\n")
            with pytest.raises(HTTPException) as exc_info:
                _read_scan_content(conn, repo_id, str(outside))
            assert exc_info.value.status_code == 400
            assert exc_info.value.detail["code"] == "FILE_OUTSIDE_REPO"

            oversized = sample_git_repo / "big.py"
            oversized.write_text("x = 1\n" * 200_000)
            assert _read_scan_content(conn, repo_id, str(oversized)) == ""
        finally:
            conn.close()

    def test_missing_file_and_untracked_repo_return_empty(self):
        from codedna.daemon.routes import _read_scan_content
        from codedna.db.session import get_raw_connection, init_database

        init_database()
        conn = get_raw_connection()
        try:
            assert _read_scan_content(conn, "unknown", "/no/such/file.py") == ""
        finally:
            conn.close()


class TestScannerLimits:
    @pytest.mark.asyncio
    async def test_over_limit_content_is_degraded(self):
        from codedna.daemon.scanner_client import MAX_SCAN_CONTENT_BYTES, invoke_scanner

        result = await invoke_scanner(
            "scan_file", "python", "x" * (MAX_SCAN_CONTENT_BYTES + 1)
        )
        assert result.degraded is True
        assert result.score is None
        assert "maximum size" in (result.error or "")


class TestConfigWriting:
    def test_save_config_is_atomic_and_owner_only(self, tmp_path, monkeypatch):
        from codedna.config import load_config_file, save_config_file

        monkeypatch.setenv("HOME", str(tmp_path))
        save_config_file({"daemon": {"port": 9000}})
        assert load_config_file()["daemon"]["port"] == 9000
        if os.name == "posix":
            mode = stat.S_IMODE(os.stat(tmp_path / ".codedna" / "config.json").st_mode)
            assert mode == 0o600
