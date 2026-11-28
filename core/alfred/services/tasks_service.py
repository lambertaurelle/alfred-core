"""Google Tasks v1 + tasksmcp connector supporting tasklists, subtasks, and due dates."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from alfred.domain.models import AlfredPaths, AlfredSettings
from alfred.domain.tasks_models import GoogleTaskItem, GoogleTaskListItem
from alfred.services import workspace_mcp_adapters as mcp_adapters
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient, WorkspaceMcpTransportError

_T = TypeVar("_T")


class TasksFeatureDisabledError(RuntimeError):
    """Raised when Google Tasks operations are invoked while tasks_management is False."""


def _normalize_due_rfc3339(due_iso: str) -> str:
    """Normalize a YYYY-MM-DD or ISO-8601 string into an RFC 3339 timestamp for Google Tasks."""
    cleaned = due_iso.strip()
    if not cleaned:
        return ""
    if "T" not in cleaned:
        return f"{cleaned}T00:00:00Z"
    return cleaned


class TasksService:
    """Google Tasks v1 adapter for Family Office action tracking and subtask hierarchies."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings,
        tasks_client: Any | None = None,
        oauth_service: GoogleOAuthService | None = None,
        mcp_client: WorkspaceMcpClient | None = None,
    ) -> None:
        """Initialize the Google Tasks service.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Runtime structural settings including features.tasks_management.
            tasks_client: Optional injected Google Tasks v1 discovery resource.
            oauth_service: Optional shared GoogleOAuthService instance.
            mcp_client: Optional WorkspaceMcpClient for official tasksmcp routing.
        """
        self._paths = paths
        self._settings = settings
        self._tasks_client = tasks_client
        self._oauth = oauth_service or GoogleOAuthService(paths, settings)
        self._mcp_client = mcp_client

    def is_enabled(self) -> bool:
        """Return True when tasks_management is enabled in settings.features."""
        return bool(self._settings.features.tasks_management)

    def _ensure_enabled(self) -> None:
        """Raise TasksFeatureDisabledError when tasks_management is False."""
        if not self.is_enabled():
            raise TasksFeatureDisabledError(
                "Google Tasks feature ('tasks_management') is disabled in settings.yaml."
            )

    def _call_with_mcp(
        self, mcp_fn: Callable[[WorkspaceMcpClient], _T], rest_fn: Callable[[], _T]
    ) -> _T:
        """Verify feature flag, then execute via tasksmcp with optional REST fallback."""
        self._ensure_enabled()
        if self._mcp_client is not None and self._mcp_client.is_enabled():
            try:
                return mcp_fn(self._mcp_client)
            except WorkspaceMcpTransportError:
                if not self._mcp_client.fallback_to_rest_on_error:
                    raise
        return rest_fn()

    def list_tasklists(self, max_results: int = 100) -> list[GoogleTaskListItem]:
        """List all Google Task lists accessible to the authenticated user.

        Args:
            max_results: Maximum number of task lists to fetch.

        Returns:
            Ordered list of GoogleTaskListItem descriptors.

        Raises:
            TasksFeatureDisabledError: When tasks_management is False.
        """
        limit = max(1, int(max_results))

        def _rest() -> list[GoogleTaskListItem]:
            """List Google Task lists via REST API."""
            resp = self._require_enabled_client().tasklists().list(maxResults=limit).execute()
            items = resp.get("items", []) if isinstance(resp, dict) else []
            return [
                GoogleTaskListItem(
                    tasklist_id=str(raw.get("id", "")),
                    title=str(raw.get("title", "")),
                    updated=str(raw.get("updated", "")),
                )
                for raw in items
                if isinstance(raw, dict) and raw.get("id")
            ]

        return self._call_with_mcp(
            lambda mcp: mcp_adapters.list_tasklists(mcp, max_results=limit),
            _rest,
        )

    def list_tasks(
        self,
        tasklist_id: str | None = None,
        include_completed: bool = False,
        max_results: int = 100,
    ) -> list[GoogleTaskItem]:
        """List tasks in a Google Task list, filtering out completed tasks unless requested.

        Args:
            tasklist_id: Optional Google Task list ID (defaults to settings.default_tasklist_id).
            include_completed: When True, include completed and hidden tasks.
            max_results: Maximum number of tasks to return.

        Returns:
            Ordered list of normalized GoogleTaskItem entities.

        Raises:
            TasksFeatureDisabledError: When tasks_management is False.
        """
        resolved_tl = tasklist_id or self._settings.default_tasklist_id
        limit = max(1, int(max_results))

        def _rest() -> list[GoogleTaskItem]:
            """List Google Tasks via REST API."""
            resp = (
                self._require_enabled_client()
                .tasks()
                .list(
                    tasklist=resolved_tl,
                    showCompleted=bool(include_completed),
                    showHidden=bool(include_completed),
                    maxResults=limit,
                )
                .execute()
            )
            raw_items = resp.get("items", []) if isinstance(resp, dict) else []
            parsed = [
                self._parse_task_item(raw, resolved_tl)
                for raw in raw_items
                if isinstance(raw, dict) and raw.get("id")
            ]
            if include_completed:
                return parsed
            return [it for it in parsed if it.status != "completed"]

        return self._call_with_mcp(
            lambda mcp: mcp_adapters.list_tasks(
                mcp, resolved_tl, include_completed=include_completed, max_results=limit
            ),
            _rest,
        )

    def create_task(
        self,
        title: str,
        notes: str = "",
        due_iso: str = "",
        tasklist_id: str | None = None,
        parent_id: str = "",
    ) -> GoogleTaskItem:
        """Create a top-level task or subtask in Google Tasks.

        Args:
            title: Actionable task title.
            notes: Optional notes body (including Gmail/Drive reference permalinks).
            due_iso: Optional due date ('YYYY-MM-DD' or RFC 3339 timestamp).
            tasklist_id: Optional target tasklist ID (defaults to settings.default_tasklist_id).
            parent_id: Optional parent task ID when creating a subtask.

        Returns:
            Newly created GoogleTaskItem.

        Raises:
            TasksFeatureDisabledError: When tasks_management is False.
        """
        resolved_tl = tasklist_id or self._settings.default_tasklist_id

        def _rest() -> GoogleTaskItem:
            """Create Google Task via REST API."""
            client = self._require_enabled_client()
            body: dict[str, str] = {"title": title}
            if notes:
                body["notes"] = notes
            normalized_due = _normalize_due_rfc3339(due_iso)
            if normalized_due:
                body["due"] = normalized_due
            kwargs: dict[str, Any] = {"tasklist": resolved_tl, "body": body}
            if parent_id:
                kwargs["parent"] = parent_id
            created = client.tasks().insert(**kwargs).execute()
            return self._parse_task_item(created if isinstance(created, dict) else {}, resolved_tl)

        if parent_id:
            self._ensure_enabled()
            return _rest()
        return self._call_with_mcp(
            lambda mcp: mcp_adapters.create_task(
                mcp, title, notes=notes, due_iso=due_iso, tasklist_id=resolved_tl
            ),
            _rest,
        )

    def complete_task(self, task_id: str, tasklist_id: str | None = None) -> GoogleTaskItem:
        """Mark an existing Google Task as completed.

        Args:
            task_id: Target Google Task identifier.
            tasklist_id: Optional Google Task list ID (defaults to settings.default_tasklist_id).

        Returns:
            Updated GoogleTaskItem with status='completed'.

        Raises:
            TasksFeatureDisabledError: When tasks_management is False.
        """
        resolved_tl = tasklist_id or self._settings.default_tasklist_id

        def _rest() -> GoogleTaskItem:
            """Complete Google Task via REST API."""
            patched = (
                self._require_enabled_client()
                .tasks()
                .patch(tasklist=resolved_tl, task=task_id, body={"status": "completed"})
                .execute()
            )
            return self._parse_task_item(patched if isinstance(patched, dict) else {}, resolved_tl)

        return self._call_with_mcp(
            lambda mcp: mcp_adapters.complete_task(mcp, task_id, tasklist_id=resolved_tl),
            _rest,
        )

    def update_task(
        self,
        task_id: str,
        title: str | None = None,
        notes: str | None = None,
        due_iso: str | None = None,
        status: str | None = None,
        tasklist_id: str | None = None,
    ) -> GoogleTaskItem:
        """Patch mutable fields (title, notes, due, status) on an existing Google Task.

        Args:
            task_id: Target Google Task identifier.
            title: Optional updated task title.
            notes: Optional updated notes string.
            due_iso: Optional updated due date ('YYYY-MM-DD' or RFC 3339 timestamp).
            status: Optional updated status ('needsAction' or 'completed').
            tasklist_id: Optional Google Task list ID (defaults to settings.default_tasklist_id).

        Returns:
            Updated GoogleTaskItem.

        Raises:
            TasksFeatureDisabledError: When tasks_management is False.
        """
        resolved_tl = tasklist_id or self._settings.default_tasklist_id

        def _rest() -> GoogleTaskItem:
            """Update Google Task via REST API."""
            body: dict[str, str] = {}
            if title is not None:
                body["title"] = title
            if notes is not None:
                body["notes"] = notes
            if due_iso is not None:
                body["due"] = _normalize_due_rfc3339(due_iso)
            if status is not None:
                body["status"] = status
            patched = (
                self._require_enabled_client()
                .tasks()
                .patch(tasklist=resolved_tl, task=task_id, body=body)
                .execute()
            )
            return self._parse_task_item(patched if isinstance(patched, dict) else {}, resolved_tl)

        return self._call_with_mcp(
            lambda mcp: mcp_adapters.update_task(
                mcp, task_id, title=title, notes=notes, due_iso=due_iso,
                status=status, tasklist_id=resolved_tl,
            ),
            _rest,
        )

    def delete_task(self, task_id: str, tasklist_id: str | None = None) -> None:
        """Delete a Google Task permanently from its task list.

        Args:
            task_id: Target Google Task identifier.
            tasklist_id: Optional Google Task list ID (defaults to settings.default_tasklist_id).

        Raises:
            TasksFeatureDisabledError: When tasks_management is False.
        """
        resolved_tl = tasklist_id or self._settings.default_tasklist_id
        self._call_with_mcp(
            lambda mcp: mcp_adapters.delete_task(mcp, task_id, tasklist_id=resolved_tl),
            lambda: self._require_enabled_client()
            .tasks()
            .delete(tasklist=resolved_tl, task=task_id)
            .execute(),
        )

    def _require_enabled_client(self) -> Any:
        """Verify tasks_management is enabled and return an initialized Tasks v1 client."""
        self._ensure_enabled()
        if self._tasks_client is None:
            self._tasks_client = self._oauth.build_api_client("tasks", "v1")
        return self._tasks_client

    def _parse_task_item(self, raw: dict[str, Any], tasklist_id: str) -> GoogleTaskItem:
        """Normalize a raw Google Tasks v1 resource dictionary into a GoogleTaskItem."""
        return GoogleTaskItem(
            task_id=str(raw.get("id", "")),
            tasklist_id=tasklist_id,
            title=str(raw.get("title", "")),
            notes=str(raw.get("notes", "")),
            due_iso=str(raw.get("due", "")),
            status=str(raw.get("status", "needsAction")),
            parent_id=str(raw.get("parent", "")),
            completed_at=str(raw.get("completed", "")),
        )
