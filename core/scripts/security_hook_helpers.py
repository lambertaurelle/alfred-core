#!/usr/bin/env python3
"""Helper validators for shell syntax, CLI argument parsing, and upload-drive sandboxing."""

from __future__ import annotations

import contextlib
import os
import re
import stat
from pathlib import Path

FORBIDDEN_UPLOAD_FILENAMES: frozenset[str] = frozenset(
    {
        "token.json",
        "agent_token.json",
        "client_secret.json",
        "client_secrets.json",
        "mcp_oauth.json",
        "oauth_pending.json",
        "leak_terms.txt",
        "settings.yaml",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        ".netrc",
        ".bash_history",
        ".zsh_history",
        "authorized_keys",
        "known_hosts",
    }
)
FORBIDDEN_UPLOAD_SUFFIXES: tuple[str, ...] = (".pem", ".key", ".p12", ".pfx", ".kdbx")
_FORBIDDEN_UPLOAD_SEGMENTS: frozenset[str] = frozenset(
    {".system_generated", ".git", "signature_vault"}
)
_INVISIBLE_BIDI_RE = re.compile(
    "[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff"
    "\U000e0000-\U000e007f]"
)
_SHELL_VAR_RE = re.compile(r"\$(?:\{|[A-Za-z_0-9@*?#!\$\"-])")
SAFE_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ALLOWED_BRACE_BIN_PREFIXES: tuple[str, ...] = (
    "${ALFRED_ROOT_DIR:-/root/Alfred}/.venv/bin/alfred ",
    "${ALFRED_ROOT_DIR}/.venv/bin/alfred ",
)
_UPLOAD_VALUE_FLAGS: tuple[str, ...] = (
    "--file",
    "--parent-id",
    "--folder-id",
    "--name",
    "--rename",
)


def _is_allowed_double_quoted_ampersand(cmd: str, double_start: int, idx: int) -> bool:
    """Allow a single '&' inside double quotes only for localhost OAuth redirect URLs."""
    if cmd[idx : idx + 2] == "&&":
        return False
    prefix = cmd[double_start:idx].lower()
    return prefix.startswith(("http://localhost:", "http://localhost/", "http://127.0.0.1:"))


def _has_forbidden_shell_syntax(cmd: str) -> bool:
    """Detect unsafe shell chaining, brace expansions, newlines, or redirections outside '...'."""
    scan_cmd = cmd
    for prefix in _ALLOWED_BRACE_BIN_PREFIXES:
        if scan_cmd.startswith(prefix):
            scan_cmd = scan_cmd[len(prefix) :]
            break
    in_single = False
    in_double = False
    double_start = 0
    escaped = False
    idx = 0
    while idx < len(scan_cmd):
        ch = scan_cmd[idx]
        if in_single:
            if ch == "'":
                in_single = False
            idx += 1
            continue
        if escaped:
            if ch in {"\n", "\r"}:
                return True
            escaped = False
            idx += 1
            continue
        if ch == "\\":
            escaped = True
            idx += 1
            continue
        if not in_double and ch == "'":
            in_single = True
            idx += 1
            continue
        if ch == '"':
            in_double = not in_double
            if in_double:
                double_start = idx + 1
            idx += 1
            continue
        if (
            ch == "&"
            and in_double
            and _is_allowed_double_quoted_ampersand(scan_cmd, double_start, idx)
        ):
            idx += 1
            continue
        if ch in {"`", "\n", "\r", ";", "|", "&", ">", "<", "{", "}"}:
            return True
        if scan_cmd[idx : idx + 2] in {"$(", "$'", "<(", ">("}:
            return True
        idx += 1
    return in_single or in_double or escaped


def _extract_flag_values(args: list[str], flag: str) -> list[str]:
    """Extract all CLI values passed for --flag val or --flag=val."""
    values: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == flag and idx + 1 < len(args):
            values.append(args[idx + 1])
            idx += 2
            continue
        if tok.startswith(flag + "="):
            values.append(tok[len(flag) + 1 :])
        idx += 1
    return values


def _is_safe_upsert_knowledge_args(rest: list[str]) -> bool:
    """Ensure upsert-knowledge --body-file does not exfiltrate settings.yaml or secrets."""
    for body_file in _extract_flag_values(rest, "--body-file"):
        norm = body_file.replace("\\", "/").lower()
        if "settings.yaml" in norm or "instance/secrets" in norm:
            return False
    return True


def _has_control_chars(value: str) -> bool:
    """Return True when value contains NUL, C0, C1, or line/paragraph separators."""
    return any(
        ord(ch) < 32 or (0x7F <= ord(ch) <= 0x9F) or ch in {"\u2028", "\u2029"}
        for ch in value
    )


def _match_value_flag(tok: str, rest: list[str], idx: int) -> tuple[str, str, int] | None:
    """Match an exact upload-drive value flag (--flag val or --flag=val)."""
    for flag in _UPLOAD_VALUE_FLAGS:
        if tok == flag:
            if idx + 1 >= len(rest):
                return (flag, "", idx + 1)
            return (flag, rest[idx + 1], idx + 2)
        if tok.startswith(flag + "="):
            return (flag, tok[len(flag) + 1 :], idx + 1)
    return None


def _parse_upload_drive_args(rest: list[str]) -> tuple[str, str, str] | str:
    """Strictly parse upload-drive flags rejecting abbreviations, duplicates, and positionals."""
    file_val: str | None = None
    parent_val: str | None = None
    name_val: str | None = None
    seen_overwrite = False
    idx = 0
    while idx < len(rest):
        tok = rest[idx]
        if tok == "--":
            return "Unexpected '--' separator in upload-drive."
        if tok == "--overwrite":
            if seen_overwrite:
                return "Duplicate --overwrite flag in upload-drive."
            seen_overwrite = True
            idx += 1
            continue
        if tok.startswith("--overwrite="):
            return "Flag --overwrite does not accept a value."
        matched = _match_value_flag(tok, rest, idx)
        if matched is None:
            return f"Unsupported flag or positional argument '{tok}' in upload-drive."
        flag_name, val, idx = matched
        if not val:
            return f"Missing or empty value for {flag_name} in upload-drive."
        if flag_name == "--file":
            if file_val is not None:
                return "Duplicate --file flag in upload-drive."
            file_val = val
        elif flag_name in {"--parent-id", "--folder-id"}:
            if parent_val is not None:
                return "Duplicate parent folder flag in upload-drive."
            parent_val = val
        else:
            if name_val is not None:
                return "Duplicate target name flag in upload-drive."
            name_val = val
    if not file_val or not parent_val or not parent_val.strip():
        return "Both --file and --parent-id/--folder-id are required for upload-drive."
    return (file_val, parent_val, name_val or "")


def _forbidden_upload_dirs(root_dir: Path) -> list[Path]:
    """Return raw and resolved forbidden directory roots for upload-drive."""
    home_dir = Path.home()
    ag_cli = home_dir / ".gemini" / "antigravity-cli"
    candidates = [
        root_dir / "instance" / "secrets",
        root_dir / "instance" / "config",
        root_dir / "instance" / "data" / "state",
        root_dir / "instance" / "data" / "cache",
        root_dir / "instance" / "data" / "knowledge",
        root_dir / "instance" / "extensions",
        root_dir / ".git",
        Path("/etc"),
        Path("/proc"),
        Path("/sys"),
        Path("/dev"),
        Path("/boot"),
        home_dir / ".ssh",
        home_dir / ".gnupg",
        home_dir / ".aws",
        home_dir / ".config" / "gcloud",
        ag_cli / "conversations",
        ag_cli / "annotations",
        ag_cli / "log",
    ]
    out: list[Path] = []
    for base in candidates:
        out.append(Path(os.path.abspath(str(base))))
        with contextlib.suppress(OSError):
            out.append(base.resolve())
    return out


def _check_forbidden_local_path(candidate: Path, root_dir: Path) -> str | None:
    """Return denial reason if candidate touches protected segments, secrets, or system dirs."""
    norm = Path(os.path.abspath(str(candidate)))
    if any(seg.lower() in _FORBIDDEN_UPLOAD_SEGMENTS for seg in norm.parts):
        return f"Forbidden directory segment in upload-drive path '{candidate}'."
    low = norm.name.lower()
    if (
        low in FORBIDDEN_UPLOAD_FILENAMES
        or low == ".env"
        or low.startswith((".env.", "client_secret", "conversation_summaries.db"))
        or low.endswith(FORBIDDEN_UPLOAD_SUFFIXES)
    ):
        return f"Protected secret filename '{norm.name}' is forbidden in upload-drive."
    for forbidden_dir in _forbidden_upload_dirs(root_dir):
        if norm.is_relative_to(forbidden_dir):
            return f"Upload path '{candidate}' inside protected directory is forbidden."
    return None


def _is_in_user_uploaded_dir(candidate: Path, brain_root: Path) -> bool:
    """Return True only when candidate resides inside brain/<conv_id>/.user_uploaded/<file>."""
    try:
        rel = candidate.relative_to(brain_root)
    except ValueError:
        return False
    return (
        len(rel.parts) >= 3
        and bool(rel.parts[0])
        and rel.parts[0] not in {".", "..", ".system_generated"}
        and bool(SAFE_CONV_ID_RE.fullmatch(rel.parts[0]))
        and rel.parts[1] == ".user_uploaded"
    )


def _validate_target_name_token(name_val: str) -> str | None:
    """Validate optional --name/--rename token against traversal, slashes, and BiDi/control."""
    if not name_val:
        return None
    if any(tok in name_val for tok in ("\x00", "/", "\\", "\uff0f", "\u2215", "..")):
        return "Invalid path separators or traversal in --name/--rename."
    if _has_control_chars(name_val) or _INVISIBLE_BIDI_RE.search(name_val):
        return "Forbidden control or BiDi characters in --name/--rename."
    if not name_val.strip().lstrip(".").strip():
        return "Target filename in --name/--rename cannot be empty."
    if name_val.strip() == "_ALFRED_REFERENTIEL_":
        return "Reserved Drive folder name is forbidden in --name/--rename."
    return None


def _has_brain_ancestor_symlink(raw_abs: Path, resolved_brain: Path) -> bool:
    """Return True if any existing ancestor inside resolved_brain is a symlink."""
    for anc in (raw_abs, *raw_abs.parents):
        if anc == resolved_brain:
            break
        if anc.is_relative_to(resolved_brain) and anc.is_symlink():
            return True
    return False


def _validate_upload_file_path(
    file_val: str, root_dir: Path, untrusted_ws: bool, cwd: str = ""
) -> str | None:
    """Validate --file path against expansions, traversal, symlinks, secrets, and sandbox."""
    if file_val.startswith("~") or any(
        ch in file_val for ch in ("$", "{", "}", "*", "?", "[", "]")
    ):
        return "Shell expansions and glob patterns are forbidden in upload-drive --file."
    if ".." in file_val.replace("\\", "/").split("/") or ".." in Path(file_val).parts:
        return "Path traversal '..' segments are forbidden in upload-drive --file."

    p_file = Path(file_val)
    base_dir = Path(cwd).resolve() if cwd.strip() else Path.cwd()
    raw_abs = (
        Path(os.path.abspath(file_val))
        if p_file.is_absolute()
        else Path(os.path.abspath(str(base_dir / p_file)))
    )
    raw_err = _check_forbidden_local_path(raw_abs, root_dir)
    if raw_err is not None:
        return raw_err

    resolved_brain = (Path.home() / ".gemini" / "antigravity-cli" / "brain").resolve()
    if _has_brain_ancestor_symlink(raw_abs, resolved_brain):
        return "Symbolic links inside Antigravity brain directory are forbidden."
    try:
        lst = os.lstat(raw_abs)
    except FileNotFoundError:
        with contextlib.suppress(OSError):
            missing_res = raw_abs.resolve(strict=False)
            res_err = _check_forbidden_local_path(missing_res, root_dir)
            if res_err is not None:
                return res_err
            if untrusted_ws and not _is_in_user_uploaded_dir(missing_res, resolved_brain):
                return "Untrusted workspace upload-drive only permits files inside .user_uploaded."
        return None
    except OSError:
        return "Cannot inspect --file path for upload-drive."

    if stat.S_ISLNK(lst.st_mode):
        return "Symbolic links are forbidden for upload-drive --file."
    if not stat.S_ISREG(lst.st_mode):
        return "upload-drive --file must reference a regular file."

    resolved = raw_abs.resolve(strict=True)
    res_err = _check_forbidden_local_path(resolved, root_dir)
    if res_err is not None:
        return res_err
    if untrusted_ws and not _is_in_user_uploaded_dir(resolved, resolved_brain):
        return "Untrusted workspace upload-drive only permits files inside .user_uploaded."
    return None


def validate_upload_drive_command(
    cmd: str,
    rest: list[str],
    root_dir: Path,
    *,
    untrusted_ws: bool,
    cwd: str = "",
) -> str | None:
    """Validate an 'alfred upload-drive' invocation against shell, flag, and path security rules.

    Args:
        cmd: Raw shell command line string.
        rest: Tokenized argument list following 'alfred upload-drive'.
        root_dir: Resolved ALFRED_ROOT_DIR root path.
        untrusted_ws: True when running inside untrusted-content workspaces (inbox/drive/mcp).
        cwd: Active tool working directory used to resolve relative --file paths.

    Returns:
        Denial reason string if forbidden, or None when permitted.
    """
    if not cmd or _has_forbidden_shell_syntax(cmd):
        return "Forbidden shell syntax in upload-drive command."
    if any(_has_control_chars(tok) or _SHELL_VAR_RE.search(tok) for tok in rest):
        return "Control characters or shell variable expansions are forbidden in upload-drive."

    parsed = _parse_upload_drive_args(rest)
    if isinstance(parsed, str):
        return parsed
    file_val, parent_val, name_val = parsed
    if _has_control_chars(parent_val):
        return "Control characters are forbidden in --parent-id/--folder-id."
    if any(ch in file_val for ch in ("$", "{", "}")) or any(
        ch in parent_val for ch in ("$", "{", "}")
    ):
        return "Shell variables or brace expansions are forbidden in --file and --parent-id."
    name_err = _validate_target_name_token(name_val)
    if name_err is not None:
        return name_err
    return _validate_upload_file_path(file_val, root_dir, untrusted_ws, cwd=cwd)
