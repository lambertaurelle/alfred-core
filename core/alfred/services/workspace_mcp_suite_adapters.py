"""Typed Calendar, Tasks, Contacts, Docs, & Sheets adapters for Google Workspace MCP v1."""

from __future__ import annotations

from typing import Any

from alfred.domain.calendar_models import CalendarListEntry
from alfred.domain.models import CalendarEventItem
from alfred.domain.tasks_models import ContactSummary, GoogleTaskItem, GoogleTaskListItem
from alfred.services.calendar_helpers import build_time_bounds, parse_event_item


def to_mcp_tasklist_id(tasklist_id: str) -> str:
    """Translate Google Tasks REST '@default' identifier to tasksmcp '~default'.

    Args:
        tasklist_id: Task list identifier using REST or MCP conventions.

    Returns:
        MCP-compatible taskListId string.
    """
    return "~default" if tasklist_id == "@default" else tasklist_id


def from_mcp_tasklist_id(tasklist_id: str) -> str:
    """Translate tasksmcp '~default' identifier back to Google Tasks REST '@default'.

    Args:
        tasklist_id: Task list identifier returned by tasksmcp.

    Returns:
        Normalized Alfred tasklist_id string.
    """
    return "@default" if tasklist_id == "~default" else tasklist_id


def list_calendars(client: Any) -> list[CalendarListEntry]:
    """List accessible Google Calendars via calendarmcp list_calendars.

    Args:
        client: WorkspaceMcpClient instance.

    Returns:
        List of CalendarListEntry objects.
    """
    resp = client.call_tool("calendar", "list_calendars", {})
    raw_items = resp.get("calendars") if "calendars" in resp else resp.get("items", [])
    return [
        CalendarListEntry(
            calendar_id=str(raw.get("id", "")),
            summary=str(raw.get("summary", "")),
            primary=bool(raw.get("primary", False)),
            access_role=str(raw.get("accessRole", "")),
            time_zone=str(raw.get("timeZone", "")),
        )
        for raw in (raw_items if isinstance(raw_items, list) else [])
        if isinstance(raw, dict)
    ]


def list_events(
    client: Any, calendar_id: str, time_min_iso: str, time_max_iso: str | None = None,
    *, single_events: bool = True,
) -> list[CalendarEventItem]:
    """List calendar events via calendarmcp list_events.

    Args:
        client: WorkspaceMcpClient instance.
        calendar_id: Resolved Google Calendar identifier.
        time_min_iso: Inclusive lower bound ISO-8601 timestamp.
        time_max_iso: Optional inclusive upper bound ISO-8601 timestamp.
        single_events: Whether recurring events should be expanded.

    Returns:
        List of normalized CalendarEventItem records.
    """
    args: dict[str, Any] = {
        "calendarId": calendar_id, "timeMin": time_min_iso, "singleEvents": single_events,
    }
    if time_max_iso is not None:
        args["timeMax"] = time_max_iso
    if single_events:
        args["orderBy"] = "startTime"
    resp = client.call_tool("calendar", "list_events", args)
    raw_items = resp.get("events") if "events" in resp else resp.get("items", [])
    return [
        parse_event_item(raw)
        for raw in (raw_items if isinstance(raw_items, list) else [])
        if isinstance(raw, dict) and str(raw.get("status") or "").lower() != "cancelled"
    ]


def insert_simple_event(
    client: Any, calendar_id: str, event: CalendarEventItem, *,
    timezone: str = "UTC", attendees: list[str] | None = None, send_invites: bool = False,
) -> str:
    """Create a standard Google Calendar event via calendarmcp create_event.

    Args:
        client: WorkspaceMcpClient instance.
        calendar_id: Resolved Google Calendar identifier.
        event: CalendarEventItem specification.
        timezone: Configured IANA timezone name.
        attendees: Optional pre-sanitized guest email list overriding event.attendees.
        send_invites: Whether attendees should receive calendar invitations.

    Returns:
        Created Google Calendar event identifier.
    """
    bounds = build_time_bounds(event.start_iso, event.end_iso, timezone)
    args: dict[str, Any] = {
        "calendarId": calendar_id, "summary": event.summary,
        "description": event.description, "start": bounds["start"], "end": bounds["end"],
    }
    if event.location:
        args["location"] = event.location
    eff_guests = list(event.attendees if attendees is None else attendees)
    if eff_guests:
        args["attendees"] = [{"email": addr} for addr in eff_guests]
        args["sendUpdates"] = "all" if send_invites else "none"
    return str(client.call_tool("calendar", "create_event", args)["id"])


def delete_event(
    client: Any, calendar_id: str, event_id: str, send_updates: str = ""
) -> None:
    """Delete a Google Calendar event via calendarmcp delete_event.

    Args:
        client: WorkspaceMcpClient instance.
        calendar_id: Resolved Google Calendar identifier.
        event_id: Target Google Calendar event identifier.
        send_updates: Optional sendUpdates mode ('all' or 'none').
    """
    args: dict[str, Any] = {"calendarId": calendar_id, "eventId": event_id}
    if send_updates:
        args["sendUpdates"] = send_updates
    client.call_tool("calendar", "delete_event", args)


def _parse_mcp_task(raw: dict[str, Any], tasklist_id: str) -> GoogleTaskItem:
    """Normalize a tasksmcp task object into GoogleTaskItem."""
    return GoogleTaskItem(
        task_id=str(raw.get("id", "")),
        tasklist_id=from_mcp_tasklist_id(tasklist_id),
        title=str(raw.get("title", "")),
        notes=str(raw.get("description") or raw.get("notes") or ""),
        due_iso=str(raw.get("deadlineDate") or raw.get("due") or ""),
        status=str(raw.get("status", "needsAction")),
        parent_id=str(raw.get("parent", "")),
        completed_at=str(raw.get("completed", "")),
    )


def list_tasklists(client: Any, max_results: int = 100) -> list[GoogleTaskListItem]:
    """List Google Task lists via tasksmcp list_task_lists.

    Args:
        client: WorkspaceMcpClient instance.
        max_results: Maximum number of task lists to return.

    Returns:
        List of GoogleTaskListItem objects with '~default' mapped to '@default'.
    """
    resp = client.call_tool("tasks", "list_task_lists", {"maxResults": max(1, int(max_results))})
    items = resp.get("taskLists") if "taskLists" in resp else resp.get("items", [])
    return [
        GoogleTaskListItem(
            tasklist_id=from_mcp_tasklist_id(str(raw.get("id", ""))),
            title=str(raw.get("title", "")),
            updated=str(raw.get("updated", "")),
        )
        for raw in (items if isinstance(items, list) else [])
        if isinstance(raw, dict) and raw.get("id")
    ]


def list_tasks(
    client: Any, tasklist_id: str = "@default", include_completed: bool = False,
    max_results: int = 100,
) -> list[GoogleTaskItem]:
    """List tasks inside a task list via tasksmcp list_tasks.

    Args:
        client: WorkspaceMcpClient instance.
        tasklist_id: Google Tasks list identifier ('@default' or custom ID).
        include_completed: Whether completed tasks should be included.
        max_results: Maximum number of tasks to return.

    Returns:
        List of normalized GoogleTaskItem objects.
    """
    args = {
        "filter": {
            "taskListId": to_mcp_tasklist_id(tasklist_id),
            "showCompleted": bool(include_completed),
        },
        "maxResults": max(1, int(max_results)),
    }
    resp = client.call_tool("tasks", "list_tasks", args)
    raw_items = resp.get("tasks") if "tasks" in resp else resp.get("items", [])
    parsed = [
        _parse_mcp_task(raw, tasklist_id)
        for raw in (raw_items if isinstance(raw_items, list) else [])
        if isinstance(raw, dict) and raw.get("id")
    ]
    return parsed if include_completed else [t for t in parsed if t.status != "completed"]


def create_task(
    client: Any, title: str, notes: str = "", due_iso: str = "", tasklist_id: str = "@default",
) -> GoogleTaskItem:
    """Create a top-level Google Task via tasksmcp create_task.

    Args:
        client: WorkspaceMcpClient instance.
        title: Task title.
        notes: Optional task notes/description.
        due_iso: Optional deadline date or ISO-8601 string.
        tasklist_id: Target Google Tasks list identifier.

    Returns:
        Created GoogleTaskItem record.
    """
    args: dict[str, Any] = {"taskListId": to_mcp_tasklist_id(tasklist_id), "title": title}
    if notes:
        args["description"] = notes
    if due_iso.strip():
        args["deadlineDate"] = due_iso.strip()
    resp = client.call_tool("tasks", "create_task", args)
    return _parse_mcp_task(resp if isinstance(resp, dict) else {}, tasklist_id)


def complete_task(client: Any, task_id: str, tasklist_id: str = "@default") -> GoogleTaskItem:
    """Mark an existing Google Task completed via tasksmcp complete_task.

    Args:
        client: WorkspaceMcpClient instance.
        task_id: Target Google Task identifier.
        tasklist_id: Parent task list identifier.

    Returns:
        Updated GoogleTaskItem record.
    """
    args = {"taskListId": to_mcp_tasklist_id(tasklist_id), "taskId": task_id}
    resp = client.call_tool("tasks", "complete_task", args)
    return _parse_mcp_task(resp if isinstance(resp, dict) else {}, tasklist_id)


def update_task(
    client: Any, task_id: str, title: str | None = None, notes: str | None = None,
    due_iso: str | None = None, status: str | None = None, tasklist_id: str = "@default",
) -> GoogleTaskItem:
    """Update fields on an existing Google Task via tasksmcp update_task.

    Args:
        client: WorkspaceMcpClient instance.
        task_id: Target Google Task identifier.
        title: Optional updated title.
        notes: Optional updated description.
        due_iso: Optional updated deadlineDate string.
        status: Optional updated status.
        tasklist_id: Parent task list identifier.

    Returns:
        Updated GoogleTaskItem record.
    """
    args: dict[str, Any] = {"taskListId": to_mcp_tasklist_id(tasklist_id), "taskId": task_id}
    for key, val in (("title", title), ("description", notes), ("status", status)):
        if val is not None:
            args[key] = val
    if due_iso is not None:
        args["deadlineDate"] = due_iso.strip()
    resp = client.call_tool("tasks", "update_task", args)
    return _parse_mcp_task(resp if isinstance(resp, dict) else {}, tasklist_id)


def delete_task(client: Any, task_id: str, tasklist_id: str = "@default") -> None:
    """Delete a Google Task via tasksmcp delete_task.

    Args:
        client: WorkspaceMcpClient instance.
        task_id: Target Google Task identifier.
        tasklist_id: Parent task list identifier.
    """
    client.call_tool(
        "tasks",
        "delete_task",
        {"taskListId": to_mcp_tasklist_id(tasklist_id), "taskId": task_id},
    )


def _parse_mcp_contact(raw: dict[str, Any]) -> ContactSummary:
    """Normalize either a People person object or flat contact dict into ContactSummary."""
    raw_person = raw.get("person")
    person: dict[str, Any] = raw_person if isinstance(raw_person, dict) else raw
    resource_name = str(person.get("resourceName") or person.get("id") or "")
    emails = [
        str(e.get("value", "")).strip() for e in person.get("emailAddresses", [])
        if isinstance(e, dict) and str(e.get("value", "")).strip()
    ] or ([str(person["email"]).strip()] if person.get("email") else [])
    phones = [
        str(p.get("value", "")).strip() for p in person.get("phoneNumbers", [])
        if isinstance(p, dict) and str(p.get("value", "")).strip()
    ] or ([str(person["phone"]).strip()] if person.get("phone") else [])
    display_name = str(person.get("name") or person.get("displayName") or "").strip()
    names = person.get("names", [])
    if not display_name and isinstance(names, list) and names and isinstance(names[0], dict):
        first = names[0]
        display_name = str(first.get("displayName") or "").strip() or (
            f"{first.get('givenName', '')} {first.get('familyName', '')}".strip()
        )
    display_name = display_name or (emails[0] if emails else resource_name)
    orgs = person.get("organizations", [])
    organization = str(person.get("organization") or "").strip()
    if not organization and isinstance(orgs, list) and orgs and isinstance(orgs[0], dict):
        organization = str(orgs[0].get("name", "")).strip()
    return ContactSummary(
        resource_name=resource_name, display_name=display_name, emails=emails,
        phones=phones, organization=organization, etag=str(person.get("etag") or ""),
    )


def search_contacts(client: Any, query: str, page_size: int = 10) -> list[ContactSummary]:
    """Search Google Contacts via people MCP search_contacts tool.

    Args:
        client: WorkspaceMcpClient instance.
        query: Search string matching name, email, or organization.
        page_size: Maximum number of results (1..30).

    Returns:
        Deduplicated list of ContactSummary objects.
    """
    limit = max(1, min(30, int(page_size)))
    resp = client.call_tool("contacts", "search_contacts", {"query": query, "pageSize": limit})
    raw_items = resp.get("results") or resp.get("contacts") or resp.get("items") or []
    results: list[ContactSummary] = []
    seen: set[str] = set()
    for item in raw_items if isinstance(raw_items, list) else []:
        if not isinstance(item, dict):
            continue
        parsed = _parse_mcp_contact(item)
        key = parsed.resource_name or (parsed.emails[0] if parsed.emails else parsed.display_name)
        if key and key not in seen:
            seen.add(key)
            results.append(parsed)
    return results[:limit]


def append_doc_text(client: Any, document_id: str, text: str) -> None:
    """Append plain text to a Google Doc via docsmcp read_doc + update_doc.

    Args:
        client: WorkspaceMcpClient instance.
        document_id: Target Google Docs documentId.
        text: UTF-8 plain text to insert before trailing document newline.
    """
    doc = client.call_tool("docs", "read_doc", {"documentId": document_id})
    body = doc.get("body", {}) if isinstance(doc, dict) else {}
    content = body.get("content", []) if isinstance(body, dict) else []
    end_index = (
        int(content[-1].get("endIndex", 1))
        if isinstance(content, list) and content and isinstance(content[-1], dict)
        else 1
    )
    req = {"insertText": {"location": {"index": max(1, end_index - 1)}, "text": text}}
    client.call_tool("docs", "update_doc", {"documentId": document_id, "requests": [req]})


def _unwrap_sheet_content(resp: Any) -> dict[str, Any]:
    """Unwrap sheetsmcp responses that nest payload under a 'content' dictionary."""
    if not isinstance(resp, dict):
        return {}
    nested = resp.get("content")
    return {str(k): v for k, v in (nested if isinstance(nested, dict) else resp).items()}


def read_sheet_values(client: Any, spreadsheet_id: str, range_a1: str) -> list[list[Any]]:
    """Read A1 range values from a Google Sheet via sheetsmcp get_values.

    Args:
        client: WorkspaceMcpClient instance.
        spreadsheet_id: Target Google Spreadsheet ID.
        range_a1: A1 notation range string.

    Returns:
        2D list of spreadsheet cell values.
    """
    raw_resp = client.call_tool(
        "sheets", "get_values", {"spreadsheetId": spreadsheet_id, "range": range_a1}
    )
    resp = _unwrap_sheet_content(raw_resp)
    return [list(row) for row in resp.get("values", []) if isinstance(row, list)]


def append_sheet_row(
    client: Any, spreadsheet_id: str, range_a1: str, row_values: list[Any],
    value_input_option: str = "USER_ENTERED",
) -> dict[str, Any]:
    """Append a single row to a Google Sheet via sheetsmcp append_values.

    Args:
        client: WorkspaceMcpClient instance.
        spreadsheet_id: Target Google Spreadsheet ID.
        range_a1: Target table A1 range string.
        row_values: Ordered list of row cell values.
        value_input_option: Google Sheets valueInputOption ('USER_ENTERED' or 'RAW').

    Returns:
        Unwrapped Sheets append response dictionary.
    """
    args = {
        "spreadsheetId": spreadsheet_id,
        "range": range_a1,
        "valueInputOption": value_input_option,
        "values": [list(row_values)],
    }
    return _unwrap_sheet_content(client.call_tool("sheets", "append_values", args))


def update_sheet_values(
    client: Any, spreadsheet_id: str, range_a1: str, values: list[list[Any]],
    value_input_option: str = "USER_ENTERED",
) -> dict[str, Any]:
    """Overwrite cell values in a Google Sheet via sheetsmcp update_values.

    Args:
        client: WorkspaceMcpClient instance.
        spreadsheet_id: Target Google Spreadsheet ID.
        range_a1: Target A1 range string.
        values: 2D matrix of replacement cell values.
        value_input_option: Google Sheets valueInputOption ('USER_ENTERED' or 'RAW').

    Returns:
        Unwrapped Sheets update response dictionary.
    """
    args = {
        "spreadsheetId": spreadsheet_id,
        "range": range_a1,
        "valueInputOption": value_input_option,
        "values": [list(r) for r in values],
    }
    return _unwrap_sheet_content(client.call_tool("sheets", "update_values", args))
