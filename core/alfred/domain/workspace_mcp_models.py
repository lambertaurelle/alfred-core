"""Domain models and strict URL validation for Google Workspace MCP v1 integration."""

from __future__ import annotations

import ipaddress
import re
from enum import StrEnum
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from alfred.domain.feature_models import FeatureFlagsConfig

_DNS_HOSTNAME_RE = re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*$")


class WorkspaceMcpMode(StrEnum):
    """Execution routing mode between Google Workspace MCP v1 and REST APIs."""

    AUTO = "auto"
    MCP_PREFERRED = "mcp_preferred"
    REST_ONLY = "rest_only"


WORKSPACE_MCP_ENDPOINTS: dict[str, str] = {
    "gmail": "https://gmailmcp.googleapis.com/mcp/v1",
    "drive": "https://drivemcp.googleapis.com/mcp/v1",
    "calendar": "https://calendarmcp.googleapis.com/mcp/v1",
    "tasks": "https://tasksmcp.googleapis.com/mcp/v1",
    "contacts": "https://people.googleapis.com/mcp/v1",
    "docs": "https://docsmcp.googleapis.com/mcp/v1",
    "sheets": "https://sheetsmcp.googleapis.com/mcp/v1",
    "slides": "https://slidesmcp.googleapis.com/mcp/v1",
}

WORKSPACE_MCP_GCP_APIS_MAP: dict[str, tuple[str, ...]] = {
    "drive_knowledge_sync": ("drivemcp.googleapis.com",),
    "drive_watcher": ("drivemcp.googleapis.com",),
    "gmail_drafts_and_send": ("gmailmcp.googleapis.com",),
    "inbox_auto_triage": ("gmailmcp.googleapis.com",),
    "calendar_management": ("calendarmcp.googleapis.com",),
    "tasks_management": ("tasksmcp.googleapis.com",),
    "contacts_lookup": ("people.googleapis.com",),
    "google_docs_suite": (
        "docsmcp.googleapis.com",
        "sheetsmcp.googleapis.com",
        "slidesmcp.googleapis.com",
    ),
}


def _parse_timeout_seconds(raw_val: object) -> float:
    """Validate and parse positive timeout_seconds configuration value."""
    if isinstance(raw_val, bool):
        raise ValueError("timeout_seconds cannot be a boolean.")
    if isinstance(raw_val, (int, float)):
        val = float(raw_val)
    elif isinstance(raw_val, str):
        val = float(raw_val.strip())
    else:
        raise ValueError("timeout_seconds must be a positive number.")
    if val <= 0.0 or val > 300.0:
        raise ValueError("timeout_seconds must be > 0 and <= 300.")
    return val


def validate_mcp_endpoint_url(url: str) -> str:
    """Enforce strict HTTPS Google Workspace MCP v1 endpoint URL security invariants.

    Args:
        url: Candidate MCP endpoint URL string.

    Returns:
        Validated HTTPS MCP endpoint URL string.

    Raises:
        ValueError: If URL uses non-HTTPS scheme, userinfo, non-443 port, IP/non-googleapis host,
            whitespace, or non-'/mcp/' path.
    """
    if not isinstance(url, str) or not url or any(ch.isspace() for ch in url):
        raise ValueError("MCP endpoint URL must be a non-empty string without whitespace.")
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise ValueError(f"MCP endpoint must use strict https:// scheme: '{url}'")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError(f"MCP endpoint cannot include userinfo credentials: '{url}'")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"MCP endpoint contains an invalid TCP port: '{url}'") from exc
    if port is not None and port != 443:
        raise ValueError(f"MCP endpoint forbids explicit non-443 port {port}: '{url}'")
    host = (parsed.hostname or "").lower()
    if not host or host.endswith(".") or not _DNS_HOSTNAME_RE.fullmatch(host):
        raise ValueError(f"MCP endpoint contains an invalid hostname: '{url}'")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError(f"MCP endpoint cannot target raw IP addresses: '{url}'")
    if not host.endswith(".googleapis.com") or len(host) <= len(".googleapis.com"):
        raise ValueError(f"MCP endpoint host must belong to *.googleapis.com: '{url}'")
    if not parsed.path.startswith("/mcp/") or ".." in parsed.path.split("/"):
        raise ValueError(f"MCP endpoint path must start with '/mcp/': '{url}'")
    return url


class WorkspaceMcpConfig(BaseModel):
    """Runtime configuration for official Google Workspace MCP v1 Streamable HTTP transport."""

    model_config = ConfigDict(frozen=True)

    mode: WorkspaceMcpMode = WorkspaceMcpMode.AUTO
    use_separate_agent_oauth: bool = True
    fallback_to_rest_on_error: bool = True
    timeout_seconds: float = Field(default=30.0, gt=0.0, le=300.0)
    endpoint_overrides: dict[str, str] = Field(default_factory=dict)

    @field_validator("endpoint_overrides", mode="before")
    @classmethod
    def _validate_endpoint_overrides(cls, value: object) -> dict[str, str]:
        """Validate every configured surface URL override before accepting config."""
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise ValueError("endpoint_overrides must be a mapping of surface to HTTPS URL.")
        return {
            str(surface).strip().lower(): validate_mcp_endpoint_url(str(url))
            for surface, url in value.items()
        }

    @classmethod
    def from_dict(cls, raw: object) -> WorkspaceMcpConfig:
        """Parse WorkspaceMcpConfig from settings YAML under 'workspace_mcp'.

        Args:
            raw: Optional mapping extracted from settings YAML under 'workspace_mcp'.

        Returns:
            Validated WorkspaceMcpConfig value object.
        """
        if not isinstance(raw, dict):
            return cls()
        raw_mode = raw.get("mode", WorkspaceMcpMode.AUTO.value)
        mode = WorkspaceMcpMode(str(raw_mode).strip().lower())
        raw_overrides = raw.get("endpoint_overrides", {})
        overrides = (
            {
                str(k).strip().lower(): validate_mcp_endpoint_url(str(v))
                for k, v in raw_overrides.items()
            }
            if isinstance(raw_overrides, dict)
            else {}
        )
        return cls(
            mode=mode,
            use_separate_agent_oauth=bool(raw.get("use_separate_agent_oauth", True)),
            fallback_to_rest_on_error=bool(raw.get("fallback_to_rest_on_error", True)),
            timeout_seconds=_parse_timeout_seconds(raw.get("timeout_seconds", 30.0)),
            endpoint_overrides=overrides,
        )

    def resolve_endpoint(self, surface: str) -> str:
        """Resolve and validate the HTTPS MCP v1 endpoint URL for a Google Workspace surface.

        Args:
            surface: Workspace MCP surface key ('gmail', 'drive', 'calendar', 'tasks', ...).

        Returns:
            Validated HTTPS endpoint URL.

        Raises:
            ValueError: If surface is unknown or an override violates HTTPS security rules.
        """
        key = surface.strip().lower()
        if key in self.endpoint_overrides:
            return validate_mcp_endpoint_url(self.endpoint_overrides[key])
        if key not in WORKSPACE_MCP_ENDPOINTS:
            raise ValueError(f"Unknown Google Workspace MCP surface: '{surface}'")
        return validate_mcp_endpoint_url(WORKSPACE_MCP_ENDPOINTS[key])


def compute_workspace_mcp_gcp_apis(
    features: FeatureFlagsConfig,
    mcp_cfg: WorkspaceMcpConfig,
) -> list[str]:
    """Compute deduplicated Google Workspace MCP API domains required for active features.

    Args:
        features: Active FeatureFlagsConfig instance.
        mcp_cfg: WorkspaceMcpConfig controlling whether MCP routing is enabled.

    Returns:
        Ordered list of *mcp.googleapis.com / people.googleapis.com API hostnames (empty when
        mode is REST_ONLY).
    """
    if mcp_cfg.mode == WorkspaceMcpMode.REST_ONLY:
        return []
    seen: set[str] = set()
    ordered: list[str] = []
    for feat_name in features.enabled_feature_names():
        for api in WORKSPACE_MCP_GCP_APIS_MAP.get(feat_name, ()):
            if api not in seen:
                seen.add(api)
                ordered.append(api)
    return ordered
