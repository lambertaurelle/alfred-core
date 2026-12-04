"""Google Workspace OAuth2 credential loader, auto-refresher, and interactive bootstrap."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from google.auth.exceptions import RefreshError

from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.workspace_mcp_models import WorkspaceMcpMode
from alfred.repositories.json_repository import atomic_write_text
from alfred.services.auth_broker_helpers import (
    extract_client_pair,
    extract_raw_scopes,
    perform_unified_token_sync,
    read_client_config_pair,
    read_json_dict,
)
from alfred.services.auth_broker_service import acquire_google_oauth_lock


class GoogleOAuthService:
    """Manage OAuth2 token loading, expiry refresh persistence, and InstalledAppFlow consent."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings,
        input_fn: Callable[[str], str] | None = None,
    ) -> None:
        """Initialize the Google OAuth2 credential manager.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Runtime structural settings including oauth_scopes.
            input_fn: Optional input callback for interactive SSH/headless redirect prompts.
        """
        self._paths = paths
        self._settings = settings
        self._input_fn = input_fn

    def has_agent_oauth_client(self) -> bool:
        """Return True when a dedicated agent Desktop OAuth2 client file is present."""
        return any(
            (self._paths.secrets_dir / name).is_file()
            for name in ("agent_client_secrets.json", "agent_client_secret.json")
        )

    def has_distinct_agent_oauth_client(self) -> bool:
        """Return True when an agent OAuth2 client file has distinct non-empty credentials."""
        ag_cid, ag_csec = self._first_valid_client_pair(
            ("agent_client_secrets.json", "agent_client_secret.json")
        )
        if not ag_cid or not ag_csec:
            return False
        prim_cid, prim_csec = self._first_valid_client_pair(
            ("client_secrets.json", "client_secret.json")
        )
        if prim_cid and prim_csec:
            return (ag_cid, ag_csec) != (prim_cid, prim_csec)
        return True

    def has_agent_token(self) -> bool:
        """Return True when a dedicated agent OAuth2 token file exists in secrets_dir."""
        return (self._paths.secrets_dir / "agent_token.json").is_file()

    def is_mcp_active(self) -> bool:
        """Return True when Google Workspace MCP v1 routing is active under current settings."""
        mode = self._settings.workspace_mcp.mode
        if mode == WorkspaceMcpMode.REST_ONLY:
            return False
        if mode == WorkspaceMcpMode.MCP_PREFERRED:
            return True
        return self.has_agent_token()

    def load_credentials(self, agent: bool = False) -> Any:
        """Load OAuth2 credentials from primary or agent token JSON with cross-token failover.

        Args:
            agent: When True, load and refresh dedicated agent credentials instead of primary.

        Returns:
            Valid google.oauth2.credentials.Credentials object.

        Raises:
            RuntimeError: If primary and failover credentials fail or lack required scopes.
            RefreshError: If primary token refresh fails and failover cannot recover.
        """
        try:
            return self._load_single_credentials(agent=agent)
        except (RuntimeError, RefreshError) as primary_exc:
            return self._failover_credentials(target_agent=agent, primary_exc=primary_exc)

    def _load_single_credentials(self, agent: bool = False) -> Any:
        """Load and refresh a single OAuth2 token file without cross-token failover."""
        token_name = "agent_token.json" if agent else "token.json"
        auth_cmd = "alfred auth-google --agent" if agent else "alfred auth-google"
        client_hint = "agent_client_secrets.json" if agent else "client_secrets.json"
        token_file = self._paths.secrets_dir / token_name
        if not token_file.exists():
            raise RuntimeError(
                f"Google OAuth2 {token_name} is missing; run '{auth_cmd}' after placing "
                f"{client_hint} inside instance/secrets/."
            )
        if read_json_dict(token_file) is None:
            raise RuntimeError(
                f"Malformed Google OAuth2 {token_name}: expected JSON object; re-run '{auth_cmd}'."
            )
        creds = self._read_credentials_from_file(token_file, token_name)
        if not creds.valid:
            creds = self._refresh_locked_credentials(token_file, token_name, auth_cmd, agent=agent)
        return creds

    def _read_credentials_from_file(self, token_file: Path, token_name: str) -> Any:
        """Deserialize google.oauth2.credentials.Credentials from token_file safely."""
        from google.oauth2.credentials import Credentials

        creds_cls: Any = Credentials
        try:
            return creds_cls.from_authorized_user_file(
                str(token_file),
                scopes=self._settings.oauth_scopes,
            )
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Malformed Google OAuth2 {token_name}: {exc}") from exc

    def _refresh_locked_credentials(
        self,
        token_file: Path,
        token_name: str,
        auth_cmd: str,
        *,
        agent: bool,
    ) -> Any:
        """Acquire OAuth lock, re-read disk state, refresh if still needed, & sync secondary."""
        with acquire_google_oauth_lock(self._paths.state_dir):
            creds = self._read_credentials_from_file(token_file, token_name)
            if creds.valid:
                return creds
            if creds.expired and creds.refresh_token:
                from google.auth.transport.requests import Request

                creds.refresh(Request())
                self._write_secret_file(token_file, str(creds.to_json()))
                if not agent:
                    perform_unified_token_sync(
                        self._paths, self.has_distinct_agent_oauth_client(), source_agent=False
                    )
                return creds
            raise RuntimeError(
                f"Google OAuth2 {token_name} is invalid/expired without refresh_token; "
                f"re-run '{auth_cmd}'."
            )

    def _failover_credentials(self, target_agent: bool, primary_exc: BaseException) -> Any:
        """Attempt failover to the alternate OAuth token after verifying scopes and healing."""
        alt_agent = not target_agent
        try:
            alt_creds = self._load_single_credentials(agent=alt_agent)
        except (RuntimeError, RefreshError):
            raise primary_exc from None
        target_name = "agent_token.json" if target_agent else "token.json"
        alt_name = "agent_token.json" if alt_agent else "token.json"
        target_file = self._paths.secrets_dir / target_name
        alt_file = self._paths.secrets_dir / alt_name
        if not self._alternate_covers_required_scopes(alt_file, alt_creds):
            raise primary_exc from None
        if self._can_self_heal_target(target_file, alt_file, target_agent):
            with acquire_google_oauth_lock(self._paths.state_dir):
                self._write_secret_file(target_file, str(alt_creds.to_json()))
        return alt_creds

    def _alternate_covers_required_scopes(self, alt_file: Path, alt_creds: Any) -> bool:
        """Return True when alternate token JSON and Credentials cover all required scopes."""
        required_scopes = set(self._settings.oauth_scopes)
        alt_raw = read_json_dict(alt_file)
        raw_mem = getattr(alt_creds, "scopes", None)
        mem_scopes = (
            {str(s).strip() for s in raw_mem if str(s).strip()}
            if isinstance(raw_mem, (list, tuple, set, frozenset))
            else None
        )
        if alt_raw is not None and ("scopes" in alt_raw or "scope" in alt_raw):
            raw_scopes = extract_raw_scopes(alt_raw)
            if not required_scopes.issubset(raw_scopes):
                return False
        elif required_scopes and (mem_scopes is None or not required_scopes.issubset(mem_scopes)):
            return False
        if mem_scopes:
            return required_scopes.issubset(mem_scopes)
        return True

    def _can_self_heal_target(
        self, target_file: Path, alt_file: Path, target_agent: bool
    ) -> bool:
        """Return True only when alternate token shares the target OAuth2 client identity."""
        alt_cid, alt_csec = extract_client_pair(read_json_dict(alt_file))
        if not alt_cid or not alt_csec:
            return False
        target_raw = read_json_dict(target_file) if target_file.exists() else None
        if target_raw is not None:
            t_cid, t_csec = extract_client_pair(target_raw)
            if t_cid or t_csec:
                return (t_cid, t_csec) == (alt_cid, alt_csec)
        candidates = (
            ("agent_client_secrets.json", "agent_client_secret.json")
            if target_agent
            else ("client_secrets.json", "client_secret.json")
        )
        for name in candidates:
            cfg_path = self._paths.secrets_dir / name
            if cfg_path.is_file():
                cfg_cid, cfg_csec = read_client_config_pair(cfg_path)
                return bool(
                    cfg_cid and cfg_csec and (cfg_cid, cfg_csec) == (alt_cid, alt_csec)
                )
        return not (target_agent and self.has_agent_oauth_client())

    def _first_valid_client_pair(self, candidates: tuple[str, ...]) -> tuple[str, str]:
        """Return the first non-empty (client_id, client_secret) pair from candidate files."""
        for name in candidates:
            cfg_path = self._paths.secrets_dir / name
            if cfg_path.is_file():
                cid, csec = read_client_config_pair(cfg_path)
                if cid and csec:
                    return cid, csec
        return "", ""

    def load_mcp_access_token(self) -> str:
        """Load an active OAuth2 bearer access token for Google Workspace MCP HTTP calls.

        Returns:
            Non-empty OAuth2 bearer token string.

        Raises:
            RuntimeError: If credentials are unavailable or lack an access token.
        """
        primary_exists = (self._paths.secrets_dir / "token.json").is_file()
        use_agent = (
            self._settings.workspace_mcp.use_separate_agent_oauth
            and self.has_agent_token()
            and (self.has_distinct_agent_oauth_client() or not primary_exists)
        )
        creds = self.load_credentials(agent=True) if use_agent else self.load_credentials()
        token = getattr(creds, "token", None)
        if not isinstance(token, str) or not token.strip():
            raise RuntimeError("Loaded Google OAuth2 credentials lack a valid access token.")
        return token.strip()

    def build_api_client(self, api_name: str, api_version: str) -> Any:
        """Build an authenticated Google Workspace discovery client with refreshed credentials.

        Args:
            api_name: Discovery service name ('drive', 'sheets', 'gmail', 'calendar').
            api_version: Discovery service version ('v3', 'v4', 'v1').

        Returns:
            Initialized Google API discovery resource.
        """
        from googleapiclient.discovery import build

        creds = self.load_credentials()
        return build(api_name, api_version, credentials=creds)

    def start_headless_auth(self, port: int = 8085, agent: bool = False) -> str:
        """Generate a PKCE OAuth2 authorization URL and persist pending CSRF/verifier state.

        Args:
            port: Local loopback port encoded into the redirect URI (defaults to 8085 if <= 0).
            agent: When True, use agent_client_secrets.json (if present) & agent_oauth_pending.json.

        Returns:
            Google OAuth2 consent URL for the operator to open in any browser.

        Raises:
            FileNotFoundError: If no matching OAuth client JSON file exists.
        """
        eff_port = port if port > 0 else 8085
        secrets_file = self._resolve_client_secrets_file(agent=agent)
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow = InstalledAppFlow.from_client_secrets_file(
            str(secrets_file),
            self._settings.oauth_scopes,
        )
        redirect_uri = f"http://localhost:{eff_port}/"
        flow.redirect_uri = redirect_uri
        auth_url, state = flow.authorization_url(access_type="offline", prompt="consent")
        raw_verifier = getattr(flow, "code_verifier", None)
        code_verifier = str(raw_verifier) if raw_verifier is not None else None
        pending_name = "agent_oauth_pending.json" if agent else "oauth_pending.json"
        pending_file = self._paths.secrets_dir / pending_name
        pending_payload: dict[str, Any] = {
            "state": str(state),
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "scopes": list(self._settings.oauth_scopes),
        }
        self._write_secret_file(pending_file, json.dumps(pending_payload, indent=2) + "\n")
        return str(auth_url)

    def complete_headless_auth(self, redirect_url_or_code: str, agent: bool = False) -> Path:
        """Complete a two-step PKCE OAuth2 flow from a redirected localhost URL or raw code.

        Args:
            redirect_url_or_code: Full localhost redirect URL or raw authorization code string.
            agent: When True, persist credentials to instance/secrets/agent_token.json.

        Returns:
            Resolved Path to the persisted token.json or agent_token.json file.

        Raises:
            FileNotFoundError: If pending state or client secrets JSON is missing.
            ValueError: If anti-CSRF state validation fails or authorization code is invalid.
            RuntimeError: If pending OAuth JSON is malformed or incomplete.
        """
        pending_name = "agent_oauth_pending.json" if agent else "oauth_pending.json"
        pending_file = self._paths.secrets_dir / pending_name
        expected_state, redirect_uri, scopes, code_verifier = self._load_pending_oauth(
            pending_file
        )
        code = self._extract_auth_code(redirect_url_or_code, expected_state)
        secrets_file = self._resolve_client_secrets_file(agent=agent)
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_file), scopes)
        flow.redirect_uri = redirect_uri
        if code_verifier is not None:
            flow.code_verifier = code_verifier
        flow.fetch_token(code=code)
        token_name = "agent_token.json" if agent else "token.json"
        token_file = self._paths.secrets_dir / token_name
        with acquire_google_oauth_lock(self._paths.state_dir):
            self._write_secret_file(token_file, str(flow.credentials.to_json()))
            pending_file.unlink(missing_ok=True)
            if not agent:
                perform_unified_token_sync(
                    self._paths, self.has_distinct_agent_oauth_client(), source_agent=False
                )
        return token_file

    def bootstrap_interactive_token(
        self,
        port: int = 0,
        open_browser: bool = True,
        agent: bool = False,
    ) -> Path:
        """Run interactive OAuth2 InstalledAppFlow and save token.json or agent_token.json.

        Uses two-step PKCE paste flow when open_browser is False in an interactive SSH/TTY
        session (or when input_fn is injected), otherwise runs the local loopback server.

        Args:
            port: Local loopback callback port (0 selects an available ephemeral port).
            open_browser: Whether to open the authorization URL in a local browser.
            agent: When True, authorize the dedicated AI-agent OAuth client into agent_token.json.

        Returns:
            Resolved Path to the persisted token.json or agent_token.json file.

        Raises:
            FileNotFoundError: If no matching OAuth client JSON file exists.
            ValueError: If pasted redirect URL/code is empty or fails state validation.
        """
        if not open_browser and (self._input_fn is not None or sys.stdin.isatty()):
            eff_port = port if port > 0 else 8085
            auth_url = self.start_headless_auth(port=eff_port, agent=agent)
            print(
                "\n=== Google OAuth2 Authentication (Headless / SSH Mode) ===\n"
                "1. Open the following URL in your local browser:\n"
                f"   {auth_url}\n\n"
                "2. After consent, the browser will show an error on\n"
                f"   http://localhost:{eff_port}/?state=...&code=... (expected over SSH).\n"
                "3. Copy the full URL from the address bar (or the code) below:\n"
            )
            reader = self._input_fn if self._input_fn is not None else input
            pasted = reader("Redirect URL or OAuth2 code: ").strip()
            if not pasted:
                raise ValueError("Empty OAuth2 redirect URL or authorization code.")
            return self.complete_headless_auth(pasted, agent=agent)

        secrets_file = self._resolve_client_secrets_file(agent=agent)
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow = InstalledAppFlow.from_client_secrets_file(
            str(secrets_file),
            self._settings.oauth_scopes,
        )
        creds = flow.run_local_server(port=port, open_browser=open_browser)
        token_name = "agent_token.json" if agent else "token.json"
        token_file = self._paths.secrets_dir / token_name
        with acquire_google_oauth_lock(self._paths.state_dir):
            self._write_secret_file(token_file, str(creds.to_json()))
            if not agent:
                perform_unified_token_sync(
                    self._paths, self.has_distinct_agent_oauth_client(), source_agent=False
                )
        return token_file

    def _load_pending_oauth(self, pending_file: Path) -> tuple[str, str, list[str], str | None]:
        """Load and validate pending PKCE state, redirect URI, scopes, and verifier."""
        if not pending_file.is_file():
            raise FileNotFoundError(
                f"Missing {pending_file}; run 'alfred auth-google --print-url' first."
            )
        try:
            raw_pending = json.loads(pending_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Malformed OAuth2 pending state in {pending_file}: {exc}") from exc
        if not isinstance(raw_pending, dict):
            raise RuntimeError(
                f"Malformed OAuth2 pending state in {pending_file}: expected JSON object."
            )
        expected_state = str(raw_pending.get("state", "")).strip()
        redirect_uri = str(raw_pending.get("redirect_uri", "")).strip()
        raw_scopes = raw_pending.get("scopes")
        if (
            not expected_state
            or not redirect_uri
            or not isinstance(raw_scopes, list)
            or not raw_scopes
        ):
            raise RuntimeError(f"Incomplete OAuth2 pending state in {pending_file}.")
        raw_verifier = raw_pending.get("code_verifier")
        code_verifier = str(raw_verifier) if raw_verifier is not None else None
        return expected_state, redirect_uri, [str(s) for s in raw_scopes], code_verifier

    def _extract_auth_code(self, redirect_url_or_code: str, expected_state: str) -> str:
        """Extract authorization code from a redirect URL/query string or raw code."""
        raw_input = redirect_url_or_code.strip()
        if not raw_input:
            raise ValueError("Empty OAuth2 redirect URL or authorization code.")
        has_url_syntax = any(
            token in raw_input for token in ("://", "?", "&", "code=", "state=", "error=")
        )
        if not has_url_syntax:
            return raw_input
        query_str = (
            urlsplit(raw_input).query
            if ("://" in raw_input or "?" in raw_input)
            else raw_input
        )
        params = parse_qs(query_str, keep_blank_values=False)
        if params.get("error"):
            err = params["error"][0]
            raise ValueError(f"OAuth2 authorization error returned by Google: {err}")
        returned_state = params.get("state", [""])[0].strip()
        if returned_state != expected_state:
            raise ValueError("Invalid OAuth2 state token (CSRF verification failed).")
        code = params.get("code", [""])[0].strip()
        if not code:
            raise ValueError("Missing OAuth2 authorization code in redirect URL.")
        return code

    def _write_secret_file(self, target_path: Path, content: str) -> None:
        """Atomically persist secret file content with strict 0600 POSIX permissions."""
        atomic_write_text(target_path, content)
        os.chmod(target_path, 0o600)

    def _resolve_client_secrets_file(self, agent: bool = False) -> Path:
        """Locate agent_client_secrets.json (when agent=True) or client_secrets.json."""
        candidates = (
            (
                "agent_client_secrets.json",
                "agent_client_secret.json",
                "client_secrets.json",
                "client_secret.json",
            )
            if agent
            else ("client_secrets.json", "client_secret.json")
        )
        for candidate_name in candidates:
            candidate = self._paths.secrets_dir / candidate_name
            if candidate.exists():
                return candidate
        hint = "agent_client_secrets.json" if agent else "client_secrets.json"
        raise FileNotFoundError(
            f"Missing {hint} in {self._paths.secrets_dir}; "
            "download Desktop OAuth2 client credentials from Google Cloud Console."
        )
