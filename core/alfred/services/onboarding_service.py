"""Family Office onboarding inspection, 1-click GCP OAuth guide, and non-destructive settings."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from alfred.domain.feature_models import FeatureFlagsConfig, IdentityConfig, McpServerConfig
from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.workspace_mcp_models import (
    WorkspaceMcpConfig,
    WorkspaceMcpMode,
    compute_workspace_mcp_gcp_apis,
)
from alfred.repositories.json_repository import atomic_write_text
from alfred.repositories.state_store import StateStore
from alfred.services.gcp_bootstrap_service import GcpBootstrapService
from alfred.services.gcp_sdk_helpers import read_client_project_id
from alfred.services.routine_oauth_alert import GOOGLE_ROUTINE_JOBS, is_oauth_failure_details


class OnboardingService:
    """Manage first-run and live re-run onboarding status, OAuth2 guides, and settings.yaml."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings | None = None,
        state_store: StateStore | None = None,
    ) -> None:
        """Initialize the onboarding service.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Optional loaded AlfredSettings (defaults to AlfredSettings.load(paths)).
            state_store: Optional atomic StateStore instance.
        """
        self._paths = paths
        self._settings = settings or AlfredSettings.load(paths)
        self._state_store = state_store or StateStore(paths)

    def _inspect_agent_mcp_status(self) -> dict[str, Any]:
        """Inspect Workspace MCP mode, required APIs, and agent OAuth presence."""
        agent_client_ok = any(
            (self._paths.secrets_dir / name).is_file()
            for name in ("agent_client_secrets.json", "agent_client_secret.json")
        )
        return {
            "workspace_mcp_mode": self._settings.workspace_mcp.mode.value,
            "mcp_apis_required": compute_workspace_mcp_gcp_apis(
                self._settings.features, self._settings.workspace_mcp
            ),
            "agent_oauth_client_configured": agent_client_ok,
            "agent_token_present": (self._paths.secrets_dir / "agent_token.json").is_file(),
        }

    def inspect_live_status(self) -> dict[str, Any]:
        """Inspect live instance state, OAuth scope delta, and knowledge files without raw secrets.

        Returns:
            Dictionary describing FIRST_RUN vs LIVE_RERUN, scope coverage, and active features.
        """
        settings_exists = self._paths.settings_path.is_file()
        client_secrets_exists = any(
            (self._paths.secrets_dir / name).is_file()
            for name in ("client_secrets.json", "client_secret.json")
        )
        token_file = self._paths.secrets_dir / "token.json"
        token_exists = token_file.is_file()
        granted_scopes = self._read_granted_scopes(token_file) if token_exists else []
        required_scopes = self._settings.features.compute_oauth_scopes()
        missing_scopes = [s for s in required_scopes if s not in set(granted_scopes)]
        knowledge_files = (
            sorted(p.name for p in self._paths.knowledge_dir.glob("*.md") if p.is_file())
            if self._paths.knowledge_dir.is_dir()
            else []
        )
        drive_indexed = self._is_drive_indexed()
        mcp_configured = bool(
            (self._paths.secrets_dir / "mcp_oauth.json").is_file()
            or self._settings.mcp.public_url
        )
        is_live = any(
            (settings_exists, client_secrets_exists, token_exists, drive_indexed, knowledge_files)
        )
        agent_mcp = self._inspect_agent_mcp_status()
        agent_token_exists = bool(agent_mcp.get("agent_token_present", False))
        gcloud_status = GcpBootstrapService(self._paths, self._settings).inspect_gcloud()
        project_id = gcloud_status.current_project or self._read_client_project_id()
        oauth_health = self._inspect_oauth_health(token_exists, agent_token_exists)
        return {
            "mode": "LIVE_RERUN" if is_live else "FIRST_RUN",
            "settings_exists": settings_exists,
            "client_secrets_exists": client_secrets_exists,
            "token_exists": token_exists,
            "granted_scopes": granted_scopes,
            "required_scopes": required_scopes,
            "missing_scopes": missing_scopes,
            "enabled_features": self._settings.features.enabled_feature_names(),
            "identity": self._settings.identity.model_dump(mode="json"),
            "knowledge_files": knowledge_files,
            "drive_indexed": drive_indexed,
            "mcp_configured": mcp_configured,
            **agent_mcp,
            "gcloud_installed": gcloud_status.installed,
            "gcloud_account": gcloud_status.active_account,
            "gcp_project_id": project_id,
            **oauth_health,
        }

    def render_oauth_guide(self, features: FeatureFlagsConfig | None = None) -> str:
        """Render a clickable Markdown Google Cloud OAuth2 setup guide strictly for enabled flags.

        Args:
            features: Optional FeatureFlagsConfig override (defaults to active settings.features).

        Returns:
            Markdown guide containing 1-click GCP Console links and exact OAuth2 scope URLs.
        """
        active_features = features or self._settings.features
        apis = active_features.compute_gcp_apis()
        mcp_apis = compute_workspace_mcp_gcp_apis(
            active_features, WorkspaceMcpConfig(mode=WorkspaceMcpMode.AUTO)
        )
        all_apis = [*apis, *(a for a in mcp_apis if a not in apis)]
        scopes = active_features.compute_oauth_scopes()
        api_lines = "\n".join(
            f"- [{api}](https://console.cloud.google.com/apis/library/{api})" for api in all_apis
        )
        scope_lines = "\n".join(f"- `{scope}`" for scope in scopes)
        secrets_dest = self._paths.secrets_dir / "client_secrets.json"
        agent_dest = self._paths.secrets_dir / "agent_client_secrets.json"
        project_id = (
            GcpBootstrapService(self._paths, self._settings).inspect_gcloud().current_project
            or self._read_client_project_id()
        )
        q = f"?project={project_id}" if project_id else ""
        return (
            "# Google Cloud OAuth 2.0 Guide — Alfred Family Office\n\n"
            "## 1. Create or Select the Google Cloud Project\n"
            "- Open: [Create a GCP Project](https://console.cloud.google.com/projectcreate)\n\n"
            "## 2. Enable Only Required REST & Workspace MCP APIs (1-Click Links)\n"
            f"{api_lines or '- (No Google APIs enabled)'}\n\n"
            "## 3. Configure Google Auth Platform, Audience & OAuth 2.0 Scopes\n"
            "- Configure Audience & Publishing Status: "
            f"[Google Auth Audience](https://console.cloud.google.com/auth/audience{q})\n"
            "  - **Warning**: Apps kept in **Testing** mode suffer a **7-day** refresh token "
            "expiration.\n"
            "  - Click **Publish App** to switch Publishing Status to **In production** "
            "(for single-user personal setups, leave the App Logo blank on Branding and skip "
            "public verification during consent).\n"
            "- Configure scopes: "
            "[Google Auth Scopes](https://console.cloud.google.com/auth/scopes)\n"
            f"{scope_lines or '- (No OAuth scopes required)'}\n\n"
            "## 4. Create the Primary & Dedicated AI-Agent OAuth 2.0 Clients\n"
            "- Open: [Google Auth Clients](https://console.cloud.google.com/auth/clients)\n"
            "- Create a **Desktop App** client and save the file "
            f"to `{secrets_dest}` (`client_secrets.json`).\n"
            "- Optional (recommended for Google Workspace MCP v1): create a second client choosing "
            "**Use this client for an AI-powered agent** and save it "
            f"to `{agent_dest}` (`agent_client_secrets.json`).\n\n"
            "## 5. Generate `token.json` & `agent_token.json` (Local or Headless SSH Server)\n"
            "- Primary workstation: `alfred auth-google`\n"
            "- Dedicated Workspace MCP agent: `alfred auth-google --agent --no-browser` "
            "(or `alfred bootstrap-gcp --agent-oauth`)\n"
            "- Remote SSH server: `alfred auth-google --no-browser` "
            "(paste the `http://localhost:...` URL or `code`), or in 2 steps: "
            "`alfred auth-google --print-url` then `alfred auth-google --redirect-url \"<url>\"`.\n"
        )

    def apply_onboarding_settings(
        self,
        features: FeatureFlagsConfig | None = None,
        identity: IdentityConfig | None = None,
        mcp: McpServerConfig | None = None,
        workspace_mcp: WorkspaceMcpConfig | None = None,
    ) -> Path:
        """Persist updated features, identity, mcp, workspace_mcp, and scopes into settings.yaml.

        Leaves existing instance/data/knowledge/*.md files 100% untouched byte-for-byte.

        Args:
            features: Optional updated FeatureFlagsConfig.
            identity: Optional updated IdentityConfig.
            mcp: Optional updated McpServerConfig.
            workspace_mcp: Optional updated WorkspaceMcpConfig.

        Returns:
            Resolved Path to the written instance/config/settings.yaml file.
        """
        eff_features = features if features is not None else self._settings.features
        eff_identity = identity if identity is not None else self._settings.identity
        eff_mcp = mcp if mcp is not None else self._settings.mcp
        eff_ws_mcp = workspace_mcp if workspace_mcp is not None else self._settings.workspace_mcp
        eff_scopes = eff_features.compute_oauth_scopes()

        updated_settings = self._settings.model_copy(
            update={
                "features": eff_features,
                "identity": eff_identity,
                "mcp": eff_mcp,
                "workspace_mcp": eff_ws_mcp,
                "oauth_scopes": eff_scopes,
            }
        )
        payload = self._build_settings_yaml_dict(updated_settings)
        rendered = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
        atomic_write_text(self._paths.settings_path, rendered)
        self._settings = updated_settings
        return self._paths.settings_path

    def _read_client_project_id(self) -> str:
        """Resolve validated GCP project_id from client OAuth JSON files safely."""
        return read_client_project_id(self._paths.secrets_dir)

    def _has_valid_token_payload(self, token_path: Path) -> bool:
        """Return True when token_path parses as a JSON dict with a non-empty token field."""
        if not token_path.is_file():
            return False
        try:
            raw = json.loads(token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(raw, dict):
            return False
        return any(
            isinstance(raw.get(key), str) and bool(str(raw.get(key)).strip())
            for key in ("token", "refresh_token")
        )

    def _inspect_oauth_health(
        self, token_exists: bool, agent_token_exists: bool
    ) -> dict[str, Any]:
        """Inspect local OAuth2 token readability and routine errors without network calls."""
        if not token_exists and not agent_token_exists:
            return {
                "oauth_healthy": False,
                "oauth_error": "No Google OAuth2 token file found; run 'alfred auth-google'.",
            }
        has_valid_cred = (
            self._has_valid_token_payload(self._paths.secrets_dir / "token.json")
            or self._has_valid_token_payload(self._paths.secrets_dir / "agent_token.json")
        )
        if not has_valid_cred:
            return {
                "oauth_healthy": False,
                "oauth_error": (
                    "Google OAuth2 credential file is malformed or incomplete; "
                    "re-run 'alfred auth-google'."
                ),
            }
        last_runs = self._state_store.routines.load().last_runs
        for job_name in sorted(GOOGLE_ROUTINE_JOBS):
            run = last_runs.get(job_name)
            if run is not None and run.status == "ERROR" and is_oauth_failure_details(run.details):
                cleaned = " ".join(run.details.split())[:300]
                return {"oauth_healthy": False, "oauth_error": cleaned}
        return {"oauth_healthy": True, "oauth_error": ""}

    def _read_granted_scopes(self, token_file: Path) -> list[str]:
        """Extract only OAuth scope identifiers from token.json without exposing token secrets."""
        try:
            raw = json.loads(token_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        if not isinstance(raw, dict):
            return []
        raw_scopes = raw.get("scopes")
        if isinstance(raw_scopes, list):
            return [str(s).strip() for s in raw_scopes if str(s).strip()]
        scope_str = raw.get("scope")
        if isinstance(scope_str, str) and scope_str.strip():
            return [part for part in scope_str.split() if part]
        return []

    def _is_drive_indexed(self) -> bool:
        """Return True when drive_metadata_index.json exists and holds indexed Drive state."""
        if not self._paths.drive_index_path.is_file():
            return False
        idx = self._state_store.drive_index.load()
        return bool(
            idx.start_page_token or idx.file_count > 0 or idx.folder_count > 0 or idx.entries
        )

    def _build_settings_yaml_dict(self, cfg: AlfredSettings) -> dict[str, Any]:
        """Serialize AlfredSettings into canonical nested YAML dictionary for settings.yaml."""
        inbox_dump = cfg.inbox_filters.model_dump(mode="json")
        return {
            "project_name": cfg.project_name,
            "timezone": cfg.timezone,
            "language": cfg.language,
            "features": cfg.features.model_dump(mode="json"),
            "identity": cfg.identity.model_dump(mode="json"),
            "models": cfg.models.model_dump(mode="json"),
            "google": {
                "referentiel_drive_folder_name": cfg.referentiel_drive_folder_name,
                "primary_calendar_id": cfg.primary_calendar_id,
                "default_tasklist_id": cfg.default_tasklist_id,
                "oauth_scopes": list(cfg.oauth_scopes),
            },
            "inbox": {
                "archive_processed_emails_by_default": cfg.archive_processed_emails_by_default,
                **inbox_dump,
            },
            "calendar": cfg.calendar.model_dump(mode="json"),
            "security": cfg.security.model_dump(mode="json"),
            "mcp": cfg.mcp.model_dump(mode="json"),
            "workspace_mcp": cfg.workspace_mcp.model_dump(mode="json"),
            "antigravity": {
                "binary_path": cfg.agy_binary,
                "remote_control_service": cfg.agy_remote_control_service,
                "sync_daemon_on_changes": cfg.agy_sync_daemon_on_changes,
                "idle_wal_grace_sec": cfg.agy_idle_wal_grace_sec,
                "workspaces": dict(cfg.workspaces),
            },
            "knowledge": {"max_body_lines": cfg.max_knowledge_body_lines},
            "evolve": {"core_base_branch": cfg.core_base_branch},
            "routines": cfg.routines.model_dump(mode="json"),
            "drive_watcher": cfg.drive_watcher.model_dump(mode="json"),
            "extensions": dict(cfg.extensions_config),
        }
