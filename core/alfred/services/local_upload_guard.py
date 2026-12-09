"""Local filesystem security guard, symlink/TOCTOU protection, and MIME inference."""

from __future__ import annotations

import contextlib
import errno
import mimetypes
import os
import stat
from collections.abc import Sequence
from pathlib import Path

from alfred.domain.models import AlfredPaths

MAX_LOCAL_UPLOAD_BYTES: int = 25 * 1024 * 1024
_READ_CHUNK_BYTES = 65536

FORBIDDEN_SECRET_FILENAMES: frozenset[str] = frozenset(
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

FORBIDDEN_SECRET_SUFFIXES: tuple[str, ...] = (".pem", ".key", ".p12", ".pfx", ".kdbx")

_FORBIDDEN_PATH_SEGMENTS: frozenset[str] = frozenset(
    {".system_generated", ".git", "signature_vault"}
)

_EXTENSION_MIME_MAP: dict[str, str] = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".tsv": "text/tab-separated-values",
    ".json": "application/json",
    ".xml": "application/xml",
    ".html": "text/html",
    ".htm": "text/html",
    ".ics": "text/calendar",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".zip": "application/zip",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def infer_local_mime_type(file_path: Path, raw_bytes: bytes = b"") -> str:
    """Infer a MIME type from file extension, mimetypes registry, and magic byte signatures.

    Args:
        file_path: Local file path used for extension lookup.
        raw_bytes: Optional file content bytes used for magic-header inspection.

    Returns:
        Normalized MIME type string, defaulting to 'application/octet-stream'.
    """
    ext = file_path.suffix.lower()
    if ext in _EXTENSION_MIME_MAP:
        return _EXTENSION_MIME_MAP[ext]
    guessed, _ = mimetypes.guess_type(str(file_path))
    if guessed and guessed != "application/octet-stream":
        return guessed
    if raw_bytes.startswith(b"%PDF-"):
        return "application/pdf"
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw_bytes.startswith(b"PK\x03\x04"):
        return "application/zip"
    return guessed or "application/octet-stream"


def _has_control_chars(value: str) -> bool:
    """Return True when value contains NUL, C0, C1, or Unicode line/paragraph separators."""
    return any(
        ord(ch) < 32 or (0x7F <= ord(ch) <= 0x9F) or ch in {"\u2028", "\u2029"}
        for ch in value
    )


def _has_parent_traversal_segment(raw_path: str) -> bool:
    """Return True when raw_path contains any '..' traversal segment."""
    slash_parts = raw_path.replace("\\", "/").split("/")
    return ".." in slash_parts or ".." in Path(raw_path).parts


def _forbidden_directories(paths: AlfredPaths) -> list[Path]:
    """Build current list of forbidden system, Alfred secret/state, and Antigravity dirs."""
    home_dir = Path.home()
    ag_cli = home_dir / ".gemini" / "antigravity-cli"
    raw_dirs = [
        paths.secrets_dir,
        paths.signature_vault_dir,
        paths.settings_path.parent,
        paths.state_dir,
        paths.cache_dir,
        paths.knowledge_dir,
        paths.extensions_dir,
        paths.root_dir / ".git",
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
    expanded: list[Path] = []
    for base in raw_dirs:
        expanded.append(Path(os.path.abspath(str(base))))
        with contextlib.suppress(OSError):
            expanded.append(base.resolve())
    return expanded


def _is_forbidden_filename(name: str) -> bool:
    """Return True when a basename matches protected secret, env, or DB patterns."""
    low = name.lower()
    if low in FORBIDDEN_SECRET_FILENAMES:
        return True
    if low == ".env" or low.startswith(".env."):
        return True
    if low.startswith(("client_secret", "conversation_summaries.db")):
        return True
    return low.endswith(FORBIDDEN_SECRET_SUFFIXES)


def _assert_path_allowed(candidate: Path, paths: AlfredPaths) -> None:
    """Raise PermissionError when candidate touches a forbidden path, segment, or secret name."""
    norm = Path(os.path.abspath(str(candidate)))
    if any(seg.lower() in _FORBIDDEN_PATH_SEGMENTS for seg in norm.parts):
        raise PermissionError(f"Upload blocked: forbidden directory segment in '{candidate}'.")
    if _is_forbidden_filename(norm.name):
        raise PermissionError(f"Upload blocked: protected secret filename '{norm.name}'.")
    for forbidden_dir in _forbidden_directories(paths):
        if norm.is_relative_to(forbidden_dir):
            raise PermissionError(
                f"Upload blocked: '{candidate}' lies inside protected directory '{forbidden_dir}'."
            )


def _assert_within_allowed_roots(resolved: Path, allowed_roots: Sequence[Path] | None) -> None:
    """Raise PermissionError when allowed_roots is specified and resolved lies outside them."""
    if allowed_roots is None:
        return
    resolved_roots = [Path(root).resolve() for root in allowed_roots]
    if not any(resolved.is_relative_to(root) for root in resolved_roots):
        raise PermissionError(
            f"Upload blocked: '{resolved}' is outside permitted upload roots."
        )


def _read_bounded_regular_file(resolved: Path, max_bytes: int) -> bytes:
    """Atomically open resolved with O_NOFOLLOW/O_NONBLOCK, verify S_ISREG, and read safely."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(resolved), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise PermissionError(
                f"Upload blocked: symlink swap detected while opening '{resolved}'."
            ) from exc
        if exc.errno == errno.ENOENT:
            raise FileNotFoundError(str(resolved)) from exc
        raise PermissionError(f"Cannot open local upload file '{resolved}': {exc}") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Local upload path is not a regular file: '{resolved}'.")
        if st.st_size > max_bytes:
            raise ValueError(
                f"Local file '{resolved.name}' ({st.st_size} bytes) exceeds limit ({max_bytes})."
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            remaining = (max_bytes + 1) - total
            if remaining <= 0:
                break
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"Local file '{resolved.name}' exceeds maximum upload size ({max_bytes})."
                )
        return b"".join(chunks)
    finally:
        os.close(fd)


def validate_and_read_local_file(
    raw_path: str,
    paths: AlfredPaths,
    *,
    max_bytes: int = MAX_LOCAL_UPLOAD_BYTES,
    allowed_roots: Sequence[Path] | None = None,
) -> tuple[Path, str, bytes]:
    """Validate a local filesystem path against security policies and read its bytes safely.

    Args:
        raw_path: Raw local file path string provided by CLI or caller.
        paths: Resolved AlfredPaths layout defining protected Alfred directories.
        max_bytes: Maximum allowed file payload size in bytes (default 25 MiB).
        allowed_roots: Optional whitelist of root directories restricting resolved file paths.

    Returns:
        Tuple of (resolved_path, inferred_mime_type, raw_bytes).

    Raises:
        ValueError: If raw_path is empty/malformed, not a regular file, or exceeds max_bytes.
        PermissionError: If raw_path or its target touches symlinks, traversal, or secrets.
        FileNotFoundError: If raw_path does not exist on disk.
    """
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be >= 0, got {max_bytes}.")
    if not raw_path or not raw_path.strip():
        raise ValueError("Local file path cannot be empty.")
    if _has_control_chars(raw_path):
        raise ValueError("Local file path cannot contain control characters.")
    if _has_parent_traversal_segment(raw_path):
        raise PermissionError(
            f"Upload blocked: '..' traversal segments are forbidden: '{raw_path}'."
        )

    raw_abs = Path(os.path.abspath(raw_path))
    _assert_path_allowed(raw_abs, paths)

    try:
        lst = os.lstat(raw_path)
    except FileNotFoundError:
        with contextlib.suppress(OSError):
            _assert_path_allowed(Path(raw_path).resolve(strict=False), paths)
        raise
    except OSError as exc:
        raise PermissionError(f"Cannot stat local upload file '{raw_path}': {exc}") from exc

    if stat.S_ISLNK(lst.st_mode):
        raise PermissionError(f"Upload blocked: symbolic links are forbidden: '{raw_path}'.")
    if not stat.S_ISREG(lst.st_mode):
        raise ValueError(f"Local upload path is not a regular file: '{raw_path}'.")

    resolved = Path(raw_path).resolve(strict=True)
    _assert_path_allowed(resolved, paths)
    _assert_within_allowed_roots(resolved, allowed_roots)
    data = _read_bounded_regular_file(resolved, max_bytes)
    return (resolved, infer_local_mime_type(resolved, data), data)
