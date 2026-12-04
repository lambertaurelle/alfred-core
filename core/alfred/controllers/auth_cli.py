"""CLI subcommand registration and handlers for Google OAuth2 auth and broker diagnostics."""

from __future__ import annotations

import argparse
import json
from typing import Any

from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.repositories.state_store import StateStore
from alfred.services.auth_broker_service import AuthBrokerService
from alfred.services.google_auth import GoogleOAuthService

AUTH_COMMANDS = frozenset({"auth-google", "auth-status"})


def register_auth_parsers(sub: Any) -> None:
    """Register auth-google and auth-status subcommands on the top-level CLI parser.

    Args:
        sub: Argparse subparsers collection attached to top-level alfred parser.
    """
    p_auth = sub.add_parser("auth-google")
    p_auth.add_argument("--port", type=int, default=0)
    p_auth.add_argument("--no-browser", action="store_true")
    p_auth.add_argument("--print-url", action="store_true")
    p_auth.add_argument("--redirect-url", default="")
    p_auth.add_argument("--agent", action="store_true")

    p_stat = sub.add_parser("auth-status")
    p_stat.add_argument("--workspace", default="")
    p_stat.add_argument("--probe", action="store_true")
    p_stat.add_argument("--json", action="store_true")


def dispatch_auth_command(
    cmd: str,
    oauth_service: GoogleOAuthService | None,
    auth_broker: AuthBrokerService | None,
    paths: AlfredPaths | None,
    settings: AlfredSettings,
    state_store: StateStore,
    args: argparse.Namespace,
) -> int:
    """Execute auth-google or auth-status and print sanitized JSON/status output.

    Args:
        cmd: Subcommand name from AUTH_COMMANDS.
        oauth_service: Optional GoogleOAuthService for interactive/headless OAuth consent.
        auth_broker: Optional AuthBrokerService for status diagnostics and sync inspection.
        paths: Optional resolved AlfredPaths filesystem layout.
        settings: Active AlfredSettings configuration.
        state_store: Local atomic StateStore facade.
        args: Parsed CLI namespace.

    Returns:
        POSIX exit status code (0).
    """
    eff_paths = paths or AlfredPaths.from_env()
    real_oauth = oauth_service if isinstance(oauth_service, GoogleOAuthService) else None
    broker = auth_broker or AuthBrokerService(
        eff_paths, settings, state_store, oauth_service=real_oauth
    )
    if cmd == "auth-status":
        report = broker.inspect_status(
            calling_workspace=str(args.workspace),
            probe=bool(args.probe),
        )
        if bool(args.json):
            print(report.model_dump_json(indent=2))
        else:
            status_word = "HEALTHY" if report.healthy else "UNHEALTHY"
            print(
                f"[{report.calling_workspace}] OAuth2 {status_word} "
                f"(mode={report.credential_mode.value}, "
                f"synchronized={report.tokens_synchronized}, "
                f"project={report.gcp_project_id or 'unset'})"
            )
            if report.error_detail:
                print(f"Detail: {report.error_detail}")
            if not report.healthy:
                print(f"Next: {report.recommended_command}")
        return 0
    return _handle_auth_google(oauth_service, broker, args)


def _handle_auth_google(
    oauth_service: GoogleOAuthService | None,
    broker: AuthBrokerService,
    args: argparse.Namespace,
) -> int:
    """Execute interactive, print-url, or redirect-url OAuth2 consent flow."""
    if oauth_service is None:
        raise RuntimeError("GoogleOAuthService is not wired on CliController.")
    port = int(args.port)
    print_url = bool(args.print_url)
    redirect_url = str(args.redirect_url).strip()
    agent = bool(args.agent)
    if print_url and redirect_url:
        raise ValueError("Cannot pass both --print-url and --redirect-url simultaneously.")
    if print_url:
        eff_port = port if port > 0 else 8085
        auth_url = (
            oauth_service.start_headless_auth(port=eff_port, agent=True)
            if agent
            else oauth_service.start_headless_auth(port=eff_port)
        )
        payload = {
            "auth_url": auth_url,
            "redirect_uri": f"http://localhost:{eff_port}/",
            "status": "PENDING_CODE",
        }
        print(json.dumps(payload, indent=2))
        return 0
    if redirect_url:
        token_path = (
            oauth_service.complete_headless_auth(redirect_url, agent=True)
            if agent
            else oauth_service.complete_headless_auth(redirect_url)
        )
    else:
        open_browser = not bool(args.no_browser)
        token_path = (
            oauth_service.bootstrap_interactive_token(
                port=port, open_browser=open_browser, agent=True
            )
            if agent
            else oauth_service.bootstrap_interactive_token(port=port, open_browser=open_browser)
        )
    synced = broker.inspect_status(probe=False).tokens_synchronized
    print(
        json.dumps(
            {
                "token_path": str(token_path),
                "status": "OK",
                "tokens_synchronized": synced,
            },
            indent=2,
        )
    )
    return 0
