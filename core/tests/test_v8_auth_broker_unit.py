"""Unit tests for centralized auth broker models, locking, credential sync, and alerts."""

from __future__ import annotations

import json
import os
import pwd
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from pydantic import ValidationError

from alfred.domain.feature_models import FeatureFlagsConfig
from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.routine_models import RoutineExecutionState, RoutineJobRun
from alfred.domain.workspace_mcp_models import WorkspaceMcpConfig, WorkspaceMcpMode
from alfred.repositories.state_store import StateStore
from alfred.services.agy_housekeeping_service import AgyHousekeepingService
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.google_auth import GoogleOAuthService
from scripts.security_pre_tool_hook import PROTECTED_SECRET_TOKENS


def _refresh_err(message: str) -> BaseException:
    """Construct a google.auth RefreshError without mypy untyped-call noise."""
    err_cls: Any = RefreshError
    err: BaseException = err_cls(message)
    return err


def _write_token(
    target: Path,
    *,
    token: str,
    refresh_token: str,
    expiry: str = "2099-12-31T23:59:59Z",
    client_id: str | None = "cid-shared-1",
    client_secret: str | None = "csec-shared-1",
    scopes: list[str] | None = None,
) -> Path:
    """Write a synthetic OAuth2 token JSON file with strict 0600 permissions."""
    target.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "token": token,
        "refresh_token": refresh_token,
        "token_uri": "https://oauth2.googleapis.com/token",
        "expiry": expiry,
    }
    if client_id is not None:
        payload["client_id"] = client_id
    if client_secret is not None:
        payload["client_secret"] = client_secret
    if scopes is not None:
        payload["scopes"] = list(scopes)
    target.write_text(json.dumps(payload), encoding="utf-8")
    target.chmod(0o600)
    return target


def _write_client(
    target: Path,
    *,
    client_id: str = "cid-shared-1",
    client_secret: str = "csec-shared-1",
    project_id: str = "alfred-unit-proj-01",
    section: str = "installed",
) -> Path:
    """Write a synthetic Google OAuth2 client configuration JSON file."""
    target.parent.mkdir(parents=True, exist_ok=True)
    body = {"client_id": client_id, "client_secret": client_secret, "project_id": project_id}
    target.write_text(json.dumps({section: body}), encoding="utf-8")
    target.chmod(0o600)
    return target


def test_auth_models_enum_defaults_frozen_and_roundtrip() -> None:
    """Verify AuthCredentialMode, AuthStatusReport, and AuthFailureEnvelope defaults & schema."""
    from alfred.domain.auth_models import (
        AuthCredentialMode,
        AuthFailureEnvelope,
        AuthStatusReport,
    )

    assert AuthCredentialMode.UNIFIED_SINGLE_TOKEN.value == "unified_single_token"
    assert AuthCredentialMode.SEPARATE_AGENT_CLIENT.value == "separate_agent_client"

    status = AuthStatusReport(healthy=True)
    assert status.calling_workspace == "alfred-life"
    assert status.credential_mode == AuthCredentialMode.UNIFIED_SINGLE_TOKEN
    assert status.primary_present is False and status.agent_present is False
    assert status.distinct_agent_client is False and status.tokens_synchronized is True
    assert status.probed is False and status.missing_scopes == []
    assert status.gcp_project_id == "" and status.error_code == "" and status.error_detail == ""
    assert status.audience_url == "" and status.broker_agent == "auth-broker"
    assert status.recommended_command == "alfred auth-google --print-url"

    f_healthy = "healthy"
    with pytest.raises(ValidationError):
        setattr(status, f_healthy, False)
    restored_status = AuthStatusReport.model_validate_json(status.model_dump_json())
    assert restored_status == status

    env = AuthFailureEnvelope(
        calling_workspace="alfred-inbox",
        error_code="invalid_grant",
        summary="Refresh token expired.",
        audience_url="https://console.cloud.google.com/auth/audience",
    )
    assert env.code == "AUTH_BROKER_ALERT"
    assert env.command == ""
    assert env.broker_agent == "auth-broker"
    assert env.headless_start_command == "alfred auth-google --print-url"
    assert env.headless_complete_command == 'alfred auth-google --redirect-url "<redirect_url>"'
    f_code = "code"
    with pytest.raises(ValidationError):
        setattr(env, f_code, "OTHER")
    assert AuthFailureEnvelope.model_validate_json(env.model_dump_json()) == env


def test_acquire_google_oauth_lock_reentrant_and_thread_exclusive(tmp_path: Path) -> None:
    """Verify acquire_google_oauth_lock supports same-thread reentrancy & thread exclusion."""
    from alfred.services.auth_broker_service import acquire_google_oauth_lock

    paths = AlfredPaths.from_env(tmp_path)
    lock_path = paths.state_dir / "locks" / "alfred_google_oauth.lock"
    events: list[str] = []

    with acquire_google_oauth_lock(paths.state_dir):
        assert lock_path.is_file()
        with acquire_google_oauth_lock(paths.state_dir):
            events.append("reentrant_ok")
    assert events == ["reentrant_ok"]

    def _worker(idx: int) -> None:
        """Enter lock, sleep briefly, and record serialized entry/exit markers."""
        with acquire_google_oauth_lock(paths.state_dir):
            events.append(f"enter_{idx}")
            time.sleep(0.02)
            events.append(f"exit_{idx}")

    events.clear()
    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
    assert len(events) == 8
    for pos in range(0, 8, 2):
        idx = events[pos].split("_")[1]
        assert events[pos + 1] == f"exit_{idx}"


def test_google_oauth_concurrent_refresh_serializes_and_rereads_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Serialize concurrent load_credentials calls so Credentials.refresh executes once."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    token_file = _write_token(
        paths.secrets_dir / "token.json",
        token="expired_tok",
        refresh_token="ref_tok_once",
        expiry="2020-01-01T00:00:00Z",
        scopes=settings.oauth_scopes,
    )
    refresh_calls = 0
    refresh_guard = threading.Lock()
    barrier = threading.Barrier(4)

    def _fake_refresh(self: Credentials, _request: Any) -> None:
        """Refresh token once after a short delay to expose unserialized races."""
        nonlocal refresh_calls
        with refresh_guard:
            refresh_calls += 1
        time.sleep(0.04)
        self.token = "fresh_concurrent_tok"
        self.expiry = datetime(2099, 12, 31)

    monkeypatch.setattr(Credentials, "refresh", _fake_refresh)
    results: list[str] = []
    res_lock = threading.Lock()

    def _load() -> None:
        """Synchronize threads at barrier and call load_credentials."""
        barrier.wait(timeout=5.0)
        creds = GoogleOAuthService(paths, settings).load_credentials(agent=False)
        with res_lock:
            results.append(str(creds.token))

    threads = [threading.Thread(target=_load) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)

    assert refresh_calls == 1
    assert results == ["fresh_concurrent_tok"] * 4
    assert json.loads(token_file.read_text(encoding="utf-8"))["token"] == "fresh_concurrent_tok"
    assert (token_file.stat().st_mode & 0o777) == 0o600


def test_has_distinct_agent_oauth_client_and_mcp_token_resolution(tmp_path: Path) -> None:
    """Verify distinct agent client detection and unified primary MCP resolution."""
    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings(workspace_mcp=WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO))
    oauth = GoogleOAuthService(paths, settings)
    assert oauth.has_distinct_agent_oauth_client() is False

    _write_client(paths.secrets_dir / "client_secrets.json", client_id="cid-1", client_secret="s1")
    ag_cfg = _write_client(
        paths.secrets_dir / "agent_client_secrets.json", client_id="cid-1", client_secret="s1"
    )
    assert oauth.has_distinct_agent_oauth_client() is False

    ag_cfg.write_text('{"installed": {"client_id": "", "client_secret": ""}}', encoding="utf-8")
    assert oauth.has_distinct_agent_oauth_client() is False

    _write_token(paths.secrets_dir / "token.json", token="prim_tok", refresh_token="prim_ref")
    _write_token(paths.secrets_dir / "agent_token.json", token="stale_ag", refresh_token="ag_ref")
    assert oauth.load_mcp_access_token() == "prim_tok"

    _write_client(ag_cfg, client_id="cid-agent-distinct", client_secret="sec-agent-distinct")
    assert oauth.has_distinct_agent_oauth_client() is True
    assert oauth.load_mcp_access_token() == "stale_ag"

    (paths.secrets_dir / "client_secrets.json").unlink()
    assert oauth.has_distinct_agent_oauth_client() is True

    ag_cfg.unlink()
    (paths.secrets_dir / "token.json").unlink()
    assert oauth.has_distinct_agent_oauth_client() is False
    assert oauth.load_mcp_access_token() == "stale_ag"


def test_auth_broker_sync_unified_credentials_and_workspace_resolution(tmp_path: Path) -> None:
    """Verify AuthBrokerService.sync_unified_credentials and resolve_calling_workspace."""
    from alfred.services.auth_broker_service import AuthBrokerService

    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings()
    broker = AuthBrokerService(paths, settings, StateStore(paths))

    assert broker.resolve_calling_workspace() == "alfred-life"
    assert broker.resolve_calling_workspace("inbox") == "alfred-inbox"
    assert broker.resolve_calling_workspace("alfred-drive") == "alfred-drive"
    cal_cwd = "/tmp/root/alfred-calendar"
    assert broker.resolve_calling_workspace("", cwd=cal_cwd) == "alfred-calendar"

    prim = _write_token(
        paths.secrets_dir / "token.json", token="prim_t", refresh_token="prim_r", client_id="c1"
    )
    ag = _write_token(
        paths.secrets_dir / "agent_token.json",
        token="old_ag_t",
        refresh_token="old_ag_r",
        client_id=None,
        client_secret=None,
    )
    assert broker.sync_unified_credentials(source_agent=False) is True
    assert json.loads(ag.read_text(encoding="utf-8"))["refresh_token"] == "prim_r"
    assert (ag.stat().st_mode & 0o777) == 0o600

    prim.unlink()
    _write_client(paths.secrets_dir / "client_secrets.json", client_id="c1", client_secret="s1")
    _write_token(
        ag, token="ag_heal_t", refresh_token="ag_heal_r", client_id="c1", client_secret="s1"
    )
    assert broker.sync_unified_credentials(source_agent=True) is True
    assert json.loads(prim.read_text(encoding="utf-8"))["refresh_token"] == "ag_heal_r"
    assert (prim.stat().st_mode & 0o777) == 0o600

    _write_token(ag, token="diff_t", refresh_token="diff_r", client_id="c-other")
    assert broker.sync_unified_credentials(source_agent=False) is False
    assert json.loads(ag.read_text(encoding="utf-8"))["refresh_token"] == "diff_r"


def test_auth_broker_inspect_status_divergence_and_probe_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify inspect_status divergence detection, probe error capture, & secret redaction."""
    from alfred.domain.auth_models import AuthCredentialMode
    from alfred.services.auth_broker_service import AuthBrokerService

    paths = AlfredPaths.from_env(tmp_path)
    settings = AlfredSettings(features=FeatureFlagsConfig())
    store = StateStore(paths)
    _write_client(
        paths.secrets_dir / "client_secrets.json",
        client_id="cid-1",
        client_secret="RAW_UNIT_CLIENT_SECRET",
        project_id="alfred-unit-proj-01",
    )
    _write_token(
        paths.secrets_dir / "token.json",
        token="RAW_UNIT_ACCESS_TOKEN",
        refresh_token="RAW_UNIT_REFRESH_TOKEN",
        expiry="2020-01-01T00:00:00Z",
        scopes=settings.oauth_scopes,
    )
    _write_token(
        paths.secrets_dir / "agent_token.json",
        token="RAW_UNIT_AGENT_TOKEN",
        refresh_token="DIFFERENT_REFRESH_TOKEN",
        expiry="2099-12-31T23:59:59Z",
        scopes=settings.oauth_scopes,
    )
    broker = AuthBrokerService(paths, settings, store)

    div_report = broker.inspect_status(calling_workspace="drive", probe=False)
    assert div_report.healthy is True and div_report.calling_workspace == "alfred-drive"
    assert div_report.credential_mode == AuthCredentialMode.UNIFIED_SINGLE_TOKEN
    assert div_report.tokens_synchronized is False
    assert div_report.gcp_project_id == "alfred-unit-proj-01"
    assert "project=alfred-unit-proj-01" in div_report.audience_url

    def _fail_refresh(_self: Credentials, _req: Any) -> None:
        """Raise invalid_grant embedding secret values and protected filenames."""
        raise _refresh_err(
            "invalid_grant on instance/secrets/token.json and client_secrets.json "
            "RAW_UNIT_REFRESH_TOKEN RAW_UNIT_CLIENT_SECRET " + ("x" * 350)
        )

    monkeypatch.setattr(Credentials, "refresh", _fail_refresh)
    probed = broker.inspect_status(calling_workspace="alfred-inbox", probe=True)
    assert probed.probed is True and probed.healthy is False and probed.error_code
    assert len(probed.error_detail) <= 300
    serialized = probed.model_dump_json()
    for secret in ("RAW_UNIT_CLIENT_SECRET", "RAW_UNIT_ACCESS_TOKEN", "RAW_UNIT_REFRESH_TOKEN"):
        assert secret not in serialized
    for prot in PROTECTED_SECRET_TOKENS:
        assert prot not in serialized.lower()


def test_auth_broker_is_oauth_exception_and_failure_envelope(tmp_path: Path) -> None:
    """Verify is_oauth_exception classification and sanitized AuthFailureEnvelope."""
    from alfred.services.auth_broker_service import AuthBrokerService

    paths = AlfredPaths.from_env(tmp_path)
    broker = AuthBrokerService(paths, AlfredSettings(), StateStore(paths))
    assert broker.is_oauth_exception(_refresh_err("invalid_grant")) is True
    assert broker.is_oauth_exception(TimeoutError("network timeout")) is False
    env = broker.build_failure_envelope(
        RuntimeError(
            "Google OAuth2 token.json invalid with RAW_UNIT_ACCESS_TOKEN "
            "and client_secrets.json"
        ),
        calling_workspace="inbox",
        command="poll-inbox",
    )
    assert env.code == "AUTH_BROKER_ALERT" and env.calling_workspace == "alfred-inbox"
    serialized = env.model_dump_json()
    assert "RAW_UNIT_ACCESS_TOKEN" not in serialized
    for prot in PROTECTED_SECRET_TOKENS:
        assert prot not in serialized.lower()


def test_resolve_routine_alert_workspace_and_markdown() -> None:
    """Verify routine OAuth alert workspace routing and action Markdown instructions."""
    from alfred.services.routine_oauth_alert import (
        build_oauth_reauth_alert_markdown,
        resolve_routine_alert_workspace,
    )

    inbox_err = [RoutineJobRun(job_name="inbox_poll", status="ERROR", details="invalid_grant")]
    drive_err = [RoutineJobRun(job_name="drive_watcher", status="ERROR", details="invalid_grant")]
    delta_err = [
        RoutineJobRun(job_name="drive_delta_sync", status="ERROR", details="invalid_grant")
    ]
    backup_err = [
        RoutineJobRun(job_name="instance_drive_backup", status="ERROR", details="invalid_grant")
    ]
    assert resolve_routine_alert_workspace(inbox_err) == "alfred-inbox"
    assert resolve_routine_alert_workspace(drive_err) == "alfred-drive"
    assert resolve_routine_alert_workspace(delta_err) == "alfred-drive"
    assert resolve_routine_alert_workspace(backup_err) == "alfred-onboard"
    assert resolve_routine_alert_workspace([*inbox_err, *drive_err]) == "alfred-onboard"

    md = build_oauth_reauth_alert_markdown(
        inbox_err, project_id="alfred-unit-proj-01", target_workspace="alfred-inbox"
    )
    for expected in (
        "alfred-inbox",
        "auth-broker",
        "alfred auth-status",
        "alfred auth-google --print-url",
        "Publish App",
        "In production",
        "?project=alfred-unit-proj-01",
    ):
        assert expected in md


def test_pytest_sandbox_locate_agy_guard_and_housekeeping_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify pytest agy sandbox isolation, _locate_agy_binary guard, & alert protection."""
    from alfred.services.agy_archive_store import resolve_safe_agy_data_dir

    real_home = pwd.getpwuid(os.getuid()).pw_dir
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "unit::sandbox")
    monkeypatch.setenv("HOME", real_home)
    paths = AlfredPaths.from_env(tmp_path / "repo")
    assert resolve_safe_agy_data_dir(paths, None) == paths.state_dir / "_pytest_agy_sandbox"
    assert resolve_safe_agy_data_dir(paths, tmp_path / "custom_agy") == tmp_path / "custom_agy"

    fake_bin = tmp_path / "bin" / "agy"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin.parent))
    store = StateStore(paths)
    agy = AgySessionManager(paths, AlfredSettings(agy_binary="agy"), store)
    assert agy.agy_data_dir == paths.state_dir / "_pytest_agy_sandbox"
    assert agy._locate_agy_binary() is None

    store.routines.save(
        RoutineExecutionState(
            oauth_alert_active=True,
            oauth_alert_session_id="sid-main",
            oauth_alert_workspace="alfred-inbox",
            oauth_alert_sessions={"alfred-inbox": "sid-main", "alfred-drive": "sid-drv"},
        )
    )
    hk = AgyHousekeepingService(paths, AlfredSettings(), store, agy_data_dir=tmp_path / "hk_agy")
    assert {"sid-main", "sid-drv"}.issubset(hk._fixed_protected_ids())
