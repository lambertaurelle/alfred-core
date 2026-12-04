"""Domain models and schemas for centralized Google OAuth2 auth broker operations."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class AuthCredentialMode(StrEnum):
    """Supported Google OAuth2 client/token topology modes."""

    UNIFIED_SINGLE_TOKEN = "unified_single_token"
    SEPARATE_AGENT_CLIENT = "separate_agent_client"


class AuthStatusReport(BaseModel):
    """Immutable sanitized diagnostic snapshot produced by AuthBrokerService.inspect_status."""

    model_config = ConfigDict(frozen=True)

    healthy: bool
    calling_workspace: str = "alfred-life"
    credential_mode: AuthCredentialMode = AuthCredentialMode.UNIFIED_SINGLE_TOKEN
    primary_present: bool = False
    agent_present: bool = False
    distinct_agent_client: bool = False
    tokens_synchronized: bool = True
    probed: bool = False
    missing_scopes: list[str] = Field(default_factory=list)
    gcp_project_id: str = ""
    error_code: str = ""
    error_detail: str = ""
    audience_url: str = ""
    broker_agent: str = "auth-broker"
    recommended_command: str = "alfred auth-google --print-url"


class AuthFailureEnvelope(BaseModel):
    """Immutable sanitized stderr alert payload emitted when an OAuth failure is intercepted."""

    model_config = ConfigDict(frozen=True)

    code: str = "AUTH_BROKER_ALERT"
    calling_workspace: str = "alfred-life"
    command: str = ""
    error_code: str = ""
    summary: str = ""
    audience_url: str = ""
    broker_agent: str = "auth-broker"
    headless_start_command: str = "alfred auth-google --print-url"
    headless_complete_command: str = 'alfred auth-google --redirect-url "<redirect_url>"'
