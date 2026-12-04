"""Pure JSON credential, token synchronization, and secret redaction helpers for auth broker."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from alfred.domain.models import AlfredPaths
from alfred.repositories.json_repository import atomic_write_text

_PROTECTED_LITERAL_TOKENS: tuple[str, ...] = (
    "agent_client_secrets.json",
    "agent_client_secret.json",
    "agent_oauth_pending.json",
    "agent_token.json",
    "client_secrets.json",
    "client_secret.json",
    "oauth_pending.json",
    "signature_vault",
    "instance/secrets",
    "instance\\secrets",
    "mcp_oauth.json",
    "client_secret",
    "leak_terms.txt",
    "token.json",
)
_SENSITIVE_JSON_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "client_secret",
        "id_token",
        "secret",
        "private_key",
        "code_verifier",
        "pin",
    }
)
_TOKEN_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(r"ya29\.[A-Za-z0-9._-]+"),
    re.compile(r"1//[A-Za-z0-9._-]+"),
    re.compile(r"GOCSPX-[A-Za-z0-9._-]+"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE),
    re.compile(
        r"\b(?:access_token|refresh_token|client_secret)\s*[:=]\s*[^\s,;\"']+",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:RAW|TOP_SECRET)_[A-Z0-9_]+\b"),
    re.compile(r"\b[A-Z][A-Z0-9_]*_(?:ACCESS_TOKEN|REFRESH_TOKEN|CLIENT_SECRET)\b"),
)


def read_json_dict(path: Path) -> dict[str, Any] | None:
    """Read and parse path as a JSON object dict, returning None on errors or non-dicts.

    Args:
        path: Target JSON file path.

    Returns:
        Parsed dictionary or None if missing, unreadable, corrupt, or non-dict.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def extract_client_pair(raw: dict[str, Any] | None) -> tuple[str, str]:
    """Extract stripped (client_id, client_secret) strings from a JSON dict.

    Args:
        raw: Optional parsed credential or client config dictionary.

    Returns:
        Tuple of stripped (client_id, client_secret) strings.
    """
    if not isinstance(raw, dict):
        return "", ""
    raw_cid = raw.get("client_id")
    raw_csec = raw.get("client_secret")
    cid = raw_cid.strip() if isinstance(raw_cid, str) else ""
    csec = raw_csec.strip() if isinstance(raw_csec, str) else ""
    return cid, csec


def read_client_config_pair(cfg_path: Path) -> tuple[str, str]:
    """Extract (client_id, client_secret) from installed/web block in a client JSON file.

    Args:
        cfg_path: Path to a Google OAuth2 client_secrets JSON file.

    Returns:
        Tuple of stripped (client_id, client_secret) strings.
    """
    raw = read_json_dict(cfg_path)
    if raw is None:
        return "", ""
    for section in ("installed", "web"):
        block = raw.get(section)
        if isinstance(block, dict):
            cid, csec = extract_client_pair(block)
            if cid or csec:
                return cid, csec
    return "", ""


def extract_raw_scopes(raw: dict[str, Any]) -> set[str]:
    """Parse OAuth scope strings from raw JSON 'scopes' list or 'scope' string.

    Args:
        raw: Parsed token JSON dictionary.

    Returns:
        Set of non-empty scope strings.
    """
    raw_list = raw.get("scopes")
    if isinstance(raw_list, list):
        return {str(s).strip() for s in raw_list if str(s).strip()}
    if isinstance(raw_list, str) and raw_list.strip():
        return {part for part in raw_list.split() if part}
    scope_str = raw.get("scope")
    if isinstance(scope_str, str) and scope_str.strip():
        return {part for part in scope_str.split() if part}
    return set()


def is_valid_token_dict(raw: dict[str, Any] | None) -> bool:
    """Return True when raw is a dict containing a non-empty token or refresh_token.

    Args:
        raw: Optional parsed token JSON dictionary.

    Returns:
        Boolean indicating whether raw represents a credential payload.
    """
    if not isinstance(raw, dict):
        return False
    return any(
        isinstance(raw.get(key), str) and bool(str(raw.get(key)).strip())
        for key in ("token", "refresh_token")
    )


def matches_destination_client_config(
    secrets_dir: Path,
    src_cid: str,
    src_csec: str,
    *,
    source_agent: bool,
) -> bool:
    """Verify destination OAuth client config files (if present) match source client identity.

    Args:
        secrets_dir: Secrets directory path containing client JSON files.
        src_cid: Source OAuth client_id string.
        src_csec: Source OAuth client_secret string.
        source_agent: Whether source is agent_token.json (destination is primary).

    Returns:
        True when destination config is absent or matches source client identity.
    """
    candidates = (
        ("client_secrets.json", "client_secret.json")
        if source_agent
        else ("agent_client_secrets.json", "agent_client_secret.json")
    )
    for name in candidates:
        cfg_path = secrets_dir / name
        if cfg_path.is_file():
            cfg_cid, cfg_csec = read_client_config_pair(cfg_path)
            if not cfg_cid or not cfg_csec or (cfg_cid, cfg_csec) != (src_cid, src_csec):
                return False
    return True


def perform_unified_token_sync(
    paths: AlfredPaths,
    distinct_agent_client: bool,
    *,
    source_agent: bool = False,
) -> bool:
    """Unify primary and secondary token files (caller MUST hold Google OAuth lock).

    Args:
        paths: Resolved AlfredPaths filesystem layout.
        distinct_agent_client: True when a dedicated distinct agent client is configured.
        source_agent: When True, copy agent_token.json -> token.json; else reverse.

    Returns:
        True when unified credentials were safely synchronized, False otherwise.
    """
    if distinct_agent_client:
        return False
    src_name, dst_name = (
        ("agent_token.json", "token.json") if source_agent else ("token.json", "agent_token.json")
    )
    src_file, dst_file = paths.secrets_dir / src_name, paths.secrets_dir / dst_name
    if not src_file.is_file():
        return False
    src_raw = read_json_dict(src_file)
    if not is_valid_token_dict(src_raw):
        return False
    assert src_raw is not None
    src_cid, src_csec = extract_client_pair(src_raw)
    if not src_cid or not src_csec:
        return False
    if not matches_destination_client_config(
        paths.secrets_dir, src_cid, src_csec, source_agent=source_agent
    ):
        return False
    if not source_agent and not dst_file.exists():
        return False
    if dst_file.exists():
        dst_raw = read_json_dict(dst_file)
        if dst_raw is None:
            return False
        dst_cid, dst_csec = extract_client_pair(dst_raw)
        if dst_cid or dst_csec:
            if (dst_cid, dst_csec) != (src_cid, src_csec):
                return False
        elif source_agent or not is_valid_token_dict(dst_raw):
            return False
    src_text = src_file.read_text(encoding="utf-8")
    needs_write = not dst_file.is_file()
    if not needs_write:
        try:
            cur_text = dst_file.read_text(encoding="utf-8")
            needs_write = cur_text != src_text or (dst_file.stat().st_mode & 0o777) != 0o600
        except OSError:
            needs_write = True
    if needs_write:
        atomic_write_text(dst_file, src_text)
        os.chmod(dst_file, 0o600)
    return True


def compute_tokens_synchronized(
    prim_file: Path,
    ag_file: Path,
    prim_present: bool,
    ag_present: bool,
    distinct_agent: bool,
) -> bool:
    """Compare SHA-256 of refresh tokens when unified mode has both credential files.

    Args:
        prim_file: Path to primary token.json.
        ag_file: Path to secondary agent_token.json.
        prim_present: Whether token.json exists.
        ag_present: Whether agent_token.json exists.
        distinct_agent: Whether a distinct dedicated agent client is configured.

    Returns:
        True when tokens match or unified comparison does not apply.
    """
    if distinct_agent or not (prim_present and ag_present):
        return True
    prim_raw = read_json_dict(prim_file)
    ag_raw = read_json_dict(ag_file)
    if prim_raw is None or ag_raw is None:
        return False
    p_ref = str(prim_raw.get("refresh_token") or "").strip()
    a_ref = str(ag_raw.get("refresh_token") or "").strip()
    if not p_ref or not a_ref:
        return False
    p_hash = hashlib.sha256(p_ref.encode("utf-8")).hexdigest()
    a_hash = hashlib.sha256(a_ref.encode("utf-8")).hexdigest()
    return p_hash == a_hash


def _collect_nested_secret_strings(node: Any, out: set[str]) -> None:
    """Recursively collect sensitive string values from parsed JSON secret files."""
    if isinstance(node, dict):
        for key, val in node.items():
            if str(key).lower() in _SENSITIVE_JSON_KEYS and isinstance(val, str):
                cleaned = val.strip()
                if len(cleaned) >= 4 and not cleaned.startswith("http"):
                    out.add(cleaned)
            else:
                _collect_nested_secret_strings(val, out)
    elif isinstance(node, list):
        for item in node:
            _collect_nested_secret_strings(item, out)


def collect_secret_values(secrets_dir: Path) -> list[str]:
    """Read sensitive credential values from secrets_dir JSON files for redaction.

    Args:
        secrets_dir: Directory containing OAuth2 client and token JSON files.

    Returns:
        Deduplicated list of secret strings sorted longest-first.
    """
    if not secrets_dir.is_dir():
        return []
    found: set[str] = set()
    for path in sorted(secrets_dir.glob("*.json")):
        raw = read_json_dict(path)
        if raw is not None:
            _collect_nested_secret_strings(raw, found)
    return sorted(found, key=len, reverse=True)


def redact_auth_text(secrets_dir: Path, text: str, max_len: int = 300) -> str:
    """Redact all secrets, token patterns, and protected filenames; cap length.

    Args:
        secrets_dir: Directory containing secret JSON files to scan for raw values.
        text: Raw error message or status detail string.
        max_len: Maximum character length of the sanitized output (default 300).

    Returns:
        Single-line redacted string capped at max_len characters.
    """
    cleaned = " ".join(text.split())
    for sec in collect_secret_values(secrets_dir):
        cleaned = cleaned.replace(sec, "[redacted]")
    for pattern in _TOKEN_REGEXES:
        cleaned = pattern.sub("[redacted]", cleaned)
    protected = sorted(
        {*_PROTECTED_LITERAL_TOKENS, str(secrets_dir), str(secrets_dir.resolve())},
        key=len,
        reverse=True,
    )
    for token in protected:
        cleaned = re.sub(re.escape(token), "[redacted]", cleaned, flags=re.IGNORECASE)
    cleaned = " ".join(cleaned.split()).strip()
    return cleaned[:max_len].strip()


def extract_error_code_from_text(text: str) -> str:
    """Map raw OAuth exception or routine error text to a safe enum-like error code.

    Args:
        text: Raw exception or routine error string.

    Returns:
        Fixed non-secret error classification string.
    """
    lowered = text.lower()
    for code in ("invalid_grant", "invalid_client", "unauthorized_client", "access_denied"):
        if code in lowered:
            return code
    if "missing" in lowered:
        return "missing_credentials"
    if "malformed" in lowered:
        return "malformed_credentials"
    if "scope" in lowered:
        return "missing_scopes"
    if "expired" in lowered or "revoked" in lowered:
        return "token_expired"
    return "oauth_error"
