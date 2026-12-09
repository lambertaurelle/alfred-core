"""Dependency injection factory wiring Alfred V8.0 repositories, services, and CLI controller."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.repositories.state_store import StateStore
from alfred.services.agy_housekeeping_service import AgyHousekeepingService
from alfred.services.agy_session_manager import AgySessionManager
from alfred.services.auth_broker_service import AuthBrokerService
from alfred.services.calendar_service import CalendarService
from alfred.services.contacts_service import ContactsService
from alfred.services.delegation_service import DelegationService
from alfred.services.drive_governance_service import DriveGovernanceService
from alfred.services.drive_service import DriveService
from alfred.services.drive_watcher_service import DriveWatcherService
from alfred.services.evolve_worktree_service import EvolveWorktreeService
from alfred.services.gmail_draft_composer_service import GmailDraftComposerService
from alfred.services.gmail_drive_bridge_service import GmailDriveBridgeService
from alfred.services.gmail_service import GmailService
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.google_workspace_suite import GoogleWorkspaceSuiteService
from alfred.services.inbox_triage_service import InboxTriageService
from alfred.services.knowledge_service import KnowledgeService
from alfred.services.mcp_bridge_service import McpBridgeService
from alfred.services.onboarding_service import OnboardingService
from alfred.services.routine_service import RoutineService
from alfred.services.signature_vault_service import SignatureVaultService
from alfred.services.tasks_service import TasksService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient
from alfred.services.workspace_service import WorkspaceService

if TYPE_CHECKING:
    from alfred.controllers.cli_controller import CliController


def build_cli_controller(
    paths: AlfredPaths | None = None,
    root_override: str | None = None,
    **service_overrides: Any,
) -> CliController:
    """Wire Clean Architecture V8 repositories, services, and CLI controller lazily.

    Args:
        paths: Optional pre-resolved AlfredPaths layout.
        root_override: Optional filesystem root override when paths is None.
        **service_overrides: Optional injected test doubles or custom service instances.

    Returns:
        Fully wired CliController instance without eager network calls.
    """
    from alfred.controllers.cli_controller import CliController

    eff_paths = paths or AlfredPaths.from_env(root_override)
    settings: AlfredSettings = service_overrides.get("settings") or AlfredSettings.load(eff_paths)
    store: StateStore = service_overrides.get("state_store") or StateStore(eff_paths)
    oauth: GoogleOAuthService = service_overrides.get("oauth_service") or GoogleOAuthService(
        paths=eff_paths, settings=settings
    )
    mcp_client: WorkspaceMcpClient = service_overrides.get(
        "workspace_mcp_client"
    ) or WorkspaceMcpClient(settings=settings, oauth_service=oauth)
    drive: DriveService = service_overrides.get("drive_service") or DriveService(
        paths=eff_paths, settings=settings, state_store=store,
        oauth_service=oauth, mcp_client=mcp_client,
    )
    token_file = eff_paths.secrets_dir / "token.json"
    agent_token_file = eff_paths.secrets_dir / "agent_token.json"
    knowledge: KnowledgeService = service_overrides.get("knowledge_service") or KnowledgeService(
        paths=eff_paths,
        settings=settings,
        state_store=store,
        backup_fn=lambda fn, raw: (
            drive.backup_markdown_file(fn, raw)
            if (token_file.exists() or agent_token_file.exists())
            and settings.features.drive_knowledge_sync
            else ""
        ),
    )
    gmail: GmailService = service_overrides.get("gmail_service") or GmailService(
        paths=eff_paths, settings=settings, oauth_service=oauth, mcp_client=mcp_client
    )
    calendar: Any = service_overrides.get("calendar_service") or CalendarService(
        paths=eff_paths, settings=settings, oauth_service=oauth,
        state_store=store, mcp_client=mcp_client,
    )
    tasks: Any = service_overrides.get("tasks_service") or TasksService(
        paths=eff_paths, settings=settings, oauth_service=oauth, mcp_client=mcp_client
    )
    contacts: Any = service_overrides.get("contacts_service") or ContactsService(
        paths=eff_paths, settings=settings, oauth_service=oauth, mcp_client=mcp_client
    )
    suite: GoogleWorkspaceSuiteService = service_overrides.get(
        "suite_service"
    ) or GoogleWorkspaceSuiteService(
        paths=eff_paths, settings=settings, oauth_service=oauth, mcp_client=mcp_client
    )
    agy: AgySessionManager = service_overrides.get("agy_manager") or AgySessionManager(
        paths=eff_paths, settings=settings, state_store=store
    )
    return _assemble_controller(
        CliController, eff_paths, settings, store, oauth, mcp_client, drive, knowledge,
        gmail, calendar, tasks, contacts, suite, agy, service_overrides,
    )


def _assemble_controller(
    controller_cls: type[CliController], paths: AlfredPaths, settings: AlfredSettings,
    store: StateStore, oauth: GoogleOAuthService, mcp_client: WorkspaceMcpClient,
    drive: DriveService, knowledge: KnowledgeService, gmail: GmailService,
    calendar: Any, tasks: Any, contacts: Any, suite: GoogleWorkspaceSuiteService,
    agy: AgySessionManager, overrides: dict[str, Any],
) -> CliController:
    """Finish wiring higher-level orchestration services and construct CliController."""
    workspaces: WorkspaceService = overrides.get("workspace_service") or WorkspaceService(
        paths=paths, settings=settings, agy_manager=agy
    )
    cal_for_inbox = calendar if isinstance(calendar, CalendarService) else None
    attachment_bridge = overrides.get("attachment_bridge") or GmailDriveBridgeService(
        settings, store, gmail, drive
    )
    draft_composer = overrides.get("draft_composer") or GmailDraftComposerService(
        settings, gmail, drive
    )
    inbox = overrides.get("inbox_service") or InboxTriageService(
        store, gmail, knowledge, drive, agy, calendar_service=cal_for_inbox,
        settings=settings, attachment_bridge=attachment_bridge, draft_composer=draft_composer,
    )
    drive_gov = overrides.get("drive_governance_service") or DriveGovernanceService(
        settings, store, drive, mcp_client=mcp_client
    )
    drive_watcher = overrides.get("drive_watcher_service") or DriveWatcherService(
        paths, settings, store, drive, drive_gov, knowledge, agy
    )
    housekeeping = overrides.get("housekeeping_service") or AgyHousekeepingService(
        paths, settings, store, agy_manager=agy
    )
    routines = overrides.get("routine_service") or RoutineService(
        paths, settings, store, inbox, drive, agy,
        drive_watcher_service=drive_watcher, housekeeping_service=housekeeping,
    )
    evolve = overrides.get("evolve_service") or EvolveWorktreeService(paths, settings, store)
    delegation = overrides.get("delegation_service") or DelegationService(
        paths, settings, store, agy, gmail
    )
    onboarding = overrides.get("onboarding_service") or OnboardingService(paths, settings, store)
    signature = overrides.get("signature_service") or SignatureVaultService(paths, settings, store)
    mcp = overrides.get("mcp_service") or McpBridgeService(paths, settings, store, agy, knowledge)
    auth_broker = overrides.get("auth_broker") or AuthBrokerService(
        paths, settings, store, oauth_service=oauth
    )
    return controller_cls(
        knowledge_service=knowledge, drive_service=drive, inbox_service=inbox,
        calendar_service=calendar, evolve_service=evolve, state_store=store,
        gmail_service=gmail, oauth_service=oauth, settings=settings,
        workspace_service=workspaces, agy_manager=agy, routine_service=routines,
        tasks_service=tasks, contacts_service=contacts, suite_service=suite,
        delegation_service=delegation, onboarding_service=onboarding,
        signature_service=signature, mcp_service=mcp, paths=paths,
        attachment_bridge=overrides.get("attachment_bridge"), draft_composer=draft_composer,
        drive_governance_service=drive_gov, drive_watcher_service=drive_watcher,
        housekeeping_service=housekeeping, auth_broker=auth_broker,
        drive_upload_service=overrides.get("drive_upload_service"),
    )
