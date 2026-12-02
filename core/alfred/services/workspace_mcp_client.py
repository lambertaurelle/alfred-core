"""Streamable HTTP JSON-RPC 2.0 client for official Google Workspace MCP v1 endpoints."""

from __future__ import annotations

import itertools
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from google.auth.exceptions import GoogleAuthError, RefreshError

from alfred.domain.models import AlfredSettings
from alfred.domain.workspace_mcp_models import WorkspaceMcpMode
from alfred.services.google_auth import GoogleOAuthService

TransportFn = Callable[[str, dict[str, str], bytes, float], tuple[int, dict[str, str], bytes]]


class WorkspaceMcpTransportError(RuntimeError):
    """Raised on HTTP >= 400, redirect attempts, network failures, or JSON-RPC MCP errors."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid HTTP 3xx redirects so Bearer tokens are never forwarded to another host."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        """Abort immediately on any HTTP redirect response.

        Args:
            req: Original HTTP request object.
            fp: Open response file-like handle.
            code: HTTP redirect status code (301/302/303/307/308).
            msg: HTTP reason phrase.
            headers: Response headers mapping.
            newurl: Target redirect location URL.

        Raises:
            WorkspaceMcpTransportError: Unconditionally for every redirect attempt.
        """
        raise WorkspaceMcpTransportError(
            f"HTTP redirects are forbidden on Workspace MCP endpoints (HTTP {code})."
        )


def _default_urllib_transport(
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, dict[str, str], bytes]:
    """Execute a redirect-free HTTPS POST using stdlib urllib.request."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200))
            resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
            payload = bytes(resp.read())
            return (status, resp_headers, payload)
    except WorkspaceMcpTransportError:
        raise
    except urllib.error.HTTPError as exc:
        resp_headers = {str(k): str(v) for k, v in exc.headers.items()} if exc.headers else {}
        payload = bytes(exc.read()) if hasattr(exc, "read") else b""
        return (int(exc.code), resp_headers, payload)
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise WorkspaceMcpTransportError(
            f"Workspace MCP HTTP transport failure for {url}: {exc}"
        ) from exc


def _extract_header_ci(headers: dict[str, str], target_name: str) -> str:
    """Return header value using case-insensitive lookup, or empty string when missing."""
    needle = target_name.lower()
    for name, value in headers.items():
        if name.lower() == needle:
            return str(value).strip()
    return ""


def _parse_sse_payload(raw_body: bytes) -> dict[str, Any]:
    """Parse one or more SSE events and return the final JSON-RPC response object."""
    try:
        text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkspaceMcpTransportError(f"Invalid UTF-8 in MCP SSE response: {exc}") from exc

    last_rpc: dict[str, Any] | None = None
    for block in re.split(r"\r?\n\r?\n", text):
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("data:"):
                chunk = line[5:]
                data_lines.append(chunk[1:] if chunk.startswith(" ") else chunk)
        if not data_lines:
            continue
        raw_json = "\n".join(data_lines).strip()
        if not raw_json or raw_json == "[DONE]":
            continue
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise WorkspaceMcpTransportError(
                f"Malformed JSON inside MCP SSE data block: {exc}"
            ) from exc
        if not isinstance(parsed, dict):
            raise WorkspaceMcpTransportError("MCP SSE payload must decode to a JSON object.")
        last_rpc = {str(k): v for k, v in parsed.items()}

    if last_rpc is None:
        raise WorkspaceMcpTransportError("MCP SSE stream contained no JSON-RPC payload.")
    return last_rpc


def _parse_rpc_response(resp_headers: dict[str, str], raw_body: bytes) -> dict[str, Any]:
    """Decode an application/json or text/event-stream JSON-RPC 2.0 HTTP payload."""
    content_type = _extract_header_ci(resp_headers, "content-type").lower()
    if "text/event-stream" in content_type:
        rpc = _parse_sse_payload(raw_body)
    else:
        try:
            decoded = raw_body.decode("utf-8")
            parsed = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkspaceMcpTransportError(f"Malformed JSON-RPC MCP payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise WorkspaceMcpTransportError("MCP JSON-RPC payload must be a JSON object.")
        rpc = {str(k): v for k, v in parsed.items()}

    if "error" in rpc and rpc["error"] is not None:
        raise WorkspaceMcpTransportError(f"Workspace MCP JSON-RPC error: {rpc['error']}")
    result = rpc.get("result")
    if not isinstance(result, dict):
        raise WorkspaceMcpTransportError("Workspace MCP JSON-RPC response lacks 'result' object.")
    return {str(k): v for k, v in result.items()}


def _unwrap_tool_result(result: dict[str, Any]) -> dict[str, Any]:
    """Validate tool execution success and unwrap structuredContent or JSON text content."""
    if bool(result.get("isError", False)):
        raise WorkspaceMcpTransportError(f"Workspace MCP tool returned isError=True: {result}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return {str(k): v for k, v in structured.items()}
    content = result.get("content")
    if isinstance(content, list):
        texts: list[str] = []
        for item in content:
            if not isinstance(item, dict) or item.get("type") != "text":
                continue
            txt = item.get("text")
            if not isinstance(txt, str):
                continue
            texts.append(txt)
            stripped = txt.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                try:
                    parsed = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return {str(k): v for k, v in parsed.items()}
                if isinstance(parsed, list):
                    return {"items": parsed}
        if texts:
            return {"text": "\n".join(texts)}
    return result


class WorkspaceMcpClient:
    """Streamable HTTP JSON-RPC 2.0 client for Google Workspace MCP v1 surfaces."""

    def __init__(
        self,
        settings: AlfredSettings,
        oauth_service: GoogleOAuthService,
        *,
        transport_fn: TransportFn | None = None,
    ) -> None:
        """Initialize the Workspace MCP v1 HTTP client.

        Args:
            settings: Runtime AlfredSettings containing workspace_mcp routing configuration.
            oauth_service: Shared GoogleOAuthService supplying bearer access tokens.
            transport_fn: Optional HTTP transport callback for deterministic offline testing.
        """
        self._settings = settings
        self._oauth = oauth_service
        self._transport: TransportFn = transport_fn or _default_urllib_transport
        self._sessions: dict[str, str] = {}
        self._req_counter = itertools.count(1)

    @property
    def fallback_to_rest_on_error(self) -> bool:
        """Return True when WorkspaceMcpTransportError should fall back to Google REST APIs."""
        return bool(self._settings.workspace_mcp.fallback_to_rest_on_error)

    def is_enabled(self) -> bool:
        """Return True when Workspace MCP routing is active for configured mode and tokens."""
        mode = self._settings.workspace_mcp.mode
        if mode == WorkspaceMcpMode.REST_ONLY:
            return False
        if mode == WorkspaceMcpMode.MCP_PREFERRED:
            return True
        return self._oauth.has_agent_token()

    def resolve_endpoint(self, surface: str) -> str:
        """Resolve and strictly validate the HTTPS endpoint URL for a Workspace MCP surface.

        Args:
            surface: Workspace surface identifier ('gmail', 'drive', 'calendar', 'tasks', ...).

        Returns:
            Validated HTTPS URL starting with '/mcp/' on '*.googleapis.com'.

        Raises:
            ValueError: If the surface is unknown or an override violates HTTPS rules.
        """
        return self._settings.workspace_mcp.resolve_endpoint(surface)

    def initialize(self, surface: str) -> dict[str, Any]:
        """Execute an MCP JSON-RPC 'initialize' handshake against a Workspace surface.

        Args:
            surface: Target Workspace MCP surface identifier.

        Returns:
            Parsed JSON-RPC result mapping containing protocolVersion and capabilities.
        """
        params: dict[str, Any] = {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "alfred-core", "version": "8.0.0"},
        }
        return self._rpc_call(surface, "initialize", params)

    def list_tools(self, surface: str) -> list[dict[str, Any]]:
        """Invoke JSON-RPC 'tools/list' on a Google Workspace MCP surface.

        Args:
            surface: Target Workspace MCP surface identifier.

        Returns:
            List of tool descriptor dictionaries exposed by the MCP server.
        """
        result = self._rpc_call(surface, "tools/list", {})
        tools = result.get("tools", [])
        return [dict(item) for item in tools if isinstance(item, dict)]

    def call_tool(
        self,
        surface: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke an MCP tool via JSON-RPC 'tools/call' and unwrap its structured payload.

        Args:
            surface: Target Workspace MCP surface identifier.
            tool_name: Google Workspace MCP tool name (e.g. 'search_threads').
            arguments: Optional JSON-serializable tool arguments dictionary.

        Returns:
            Unwrapped structured response dictionary.

        Raises:
            WorkspaceMcpTransportError: On HTTP >= 400, redirect, malformed body, or isError.
            ValueError: If the target endpoint URL violates strict HTTPS validation.
        """
        params = {"name": tool_name, "arguments": dict(arguments or {})}
        result = self._rpc_call(surface, "tools/call", params)
        return _unwrap_tool_result(result)

    def _rpc_call(
        self,
        surface: str,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Send a JSON-RPC 2.0 POST request, cache Mcp-Session-Id, and parse JSON/SSE reply."""
        url = self.resolve_endpoint(surface)
        try:
            token = self._oauth.load_mcp_access_token()
        except (RuntimeError, RefreshError, GoogleAuthError) as exc:
            raise WorkspaceMcpTransportError(str(exc)) from exc

        key = surface.strip().lower()
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
        }
        if key in self._sessions:
            headers["Mcp-Session-Id"] = self._sessions[key]

        rpc_req = {
            "jsonrpc": "2.0",
            "id": next(self._req_counter),
            "method": method,
            "params": params,
        }
        body = json.dumps(rpc_req, ensure_ascii=False).encode("utf-8")
        timeout = float(self._settings.workspace_mcp.timeout_seconds)
        status, resp_headers, raw_body = self._transport(url, headers, body, timeout)
        if status >= 400:
            raise WorkspaceMcpTransportError(
                f"Workspace MCP HTTP {status} error from {url}: "
                f"{raw_body.decode('utf-8', errors='replace')[:200]}"
            )
        session_id = _extract_header_ci(resp_headers, "mcp-session-id")
        if session_id:
            self._sessions[key] = session_id
        return _parse_rpc_response(resp_headers, raw_body)
