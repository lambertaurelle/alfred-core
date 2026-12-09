"""Service for validated local-to-Google-Drive file uploads with anti-loop tracking."""

from __future__ import annotations

import hashlib
import io
import unicodedata
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from googleapiclient.http import MediaIoBaseUpload

from alfred.domain.drive_upload_models import DriveLocalUploadResult
from alfred.domain.drive_watcher_models import ProcessedDriveEvent
from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveEntry,
    DriveMetadataIndex,
    ProcessedItemEvent,
    utc_now_iso,
)
from alfred.repositories.state_store import StateStore
from alfred.services.attachment_extractor import sanitize_attachment_filename
from alfred.services.drive_extract_helpers import FOLDER_MIME, escape_drive_query_literal
from alfred.services.drive_service import DriveService
from alfred.services.email_security_service import INVISIBLE_UNICODE_RE
from alfred.services.local_upload_guard import (
    MAX_LOCAL_UPLOAD_BYTES,
    validate_and_read_local_file,
)

_MAX_ANCESTOR_DEPTH = 64
_UPLOAD_FIELDS = (
    "id,name,mimeType,parents,webViewLink,size,modifiedTime,md5Checksum,headRevisionId"
)
_FORBIDDEN_NAME_CHARS: tuple[str, ...] = ("\x00", "/", "\\", "\uff0f", "\u2215", "..")


def _has_control_chars(value: str) -> bool:
    """Return True when value contains NUL, C0, C1, or line/paragraph separator characters."""
    return any(
        ord(ch) < 32 or (0x7F <= ord(ch) <= 0x9F) or ch in {"\u2028", "\u2029"}
        for ch in value
    )


def _compute_fingerprint(raw_meta: Mapping[str, Any]) -> str:
    """Build deterministic revision:md5:modifiedTime fingerprint from Drive metadata."""
    rev = str(raw_meta.get("headRevisionId", ""))
    md5 = str(raw_meta.get("md5Checksum", ""))
    mtime = str(raw_meta.get("modifiedTime", ""))
    return f"{rev}:{md5}:{mtime}"


def _parse_size_bytes(raw_meta: Mapping[str, Any], fallback_size: int) -> int:
    """Extract non-negative byte size from Drive metadata or fall back to local payload length."""
    raw_sz = raw_meta.get("size")
    if isinstance(raw_sz, int) and not isinstance(raw_sz, bool):
        return max(0, raw_sz)
    if raw_sz is not None:
        sz_str = str(raw_sz).strip()
        if sz_str.isascii() and sz_str.isdigit():
            return int(sz_str)
    return fallback_size


class DriveUploadService:
    """Upload validated local files into Google Drive with deduplication and anti-loop guards."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings,
        state_store: StateStore,
        drive_service: DriveService,
        *,
        max_upload_bytes: int = MAX_LOCAL_UPLOAD_BYTES,
        allowed_roots: Sequence[Path] | None = None,
    ) -> None:
        """Initialize the local-to-Drive upload service.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Structural settings including protected Drive IDs and referentiel name.
            state_store: Atomic state facade holding Drive index, cache, ledger, and audit log.
            drive_service: Google Drive v3 connector providing raw Drive client access.
            max_upload_bytes: Maximum allowed local file payload size in bytes.
            allowed_roots: Optional allowed root directory whitelist for local files.
        """
        self._paths = paths
        self._settings = settings
        self._state_store = state_store
        self._drive = drive_service
        self._max_upload_bytes = max_upload_bytes
        self._allowed_roots = allowed_roots

    def upload_local_file(
        self,
        file_path: str,
        parent_id: str,
        *,
        target_name: str = "",
        overwrite: bool = False,
    ) -> DriveLocalUploadResult:
        """Validate a local file and upload, deduplicate, or overwrite it inside parent_id.

        Args:
            file_path: Local filesystem path of the file to upload.
            parent_id: Target Google Drive parent folder identifier.
            target_name: Optional override filename inside Google Drive.
            overwrite: When True, replace content of an existing file with the same name.

        Returns:
            Immutable DriveLocalUploadResult summarizing the Drive file state.

        Raises:
            ValueError: When inputs, target_name, parent folder, or file limits are invalid.
            PermissionError: When local file, target name, or Drive ancestry is protected.
            FileNotFoundError: When the local file does not exist.
        """
        if not file_path.strip() or not parent_id.strip() or _has_control_chars(parent_id):
            raise ValueError("Both file_path and parent_id must be valid non-empty strings.")
        clean_parent = parent_id.strip()
        resolved, mime_type, raw_bytes = validate_and_read_local_file(
            file_path,
            self._paths,
            max_bytes=self._max_upload_bytes,
            allowed_roots=self._allowed_roots,
        )
        final_name = self._validate_target_name(target_name, resolved.name, mime_type)
        drive_client, parent_name = self._validate_parent_and_ancestors(clean_parent)
        protected = set(self._settings.security.protected_signature_drive_ids)
        existing = self._find_existing_file(drive_client, clean_parent, final_name, protected)
        res_meta, dedup, updated = self._execute_upload(
            drive_client, existing, overwrite, raw_bytes, mime_type, clean_parent, final_name
        )
        drive_id = str(res_meta.get("id") or "").strip()
        if not drive_id:
            raise ValueError("Google Drive API response missing required 'id'.")
        if updated:
            self._invalidate_read_cache(drive_id)
        drive_name = str(res_meta.get("name") or final_name)
        drive_mime = str(res_meta.get("mimeType") or mime_type)
        path = self._upsert_drive_index_entry(
            drive_id, drive_name, clean_parent, parent_name, drive_mime,
            modified_time=str(res_meta.get("modifiedTime") or ""),
        )
        if not dedup:
            self._record_self_mutation(drive_id, clean_parent, res_meta)
        return DriveLocalUploadResult(
            source_path=str(resolved),
            source_filename=resolved.name,
            drive_file_id=drive_id,
            drive_name=drive_name,
            parent_id=clean_parent,
            mime_type=drive_mime,
            size_bytes=_parse_size_bytes(res_meta, len(raw_bytes)),
            web_view_link=str(res_meta.get("webViewLink") or ""),
            path=path,
            deduplicated=dedup,
            updated=updated,
        )

    def _validate_target_name(self, target_name: str, fallback_name: str, mime_type: str) -> str:
        """Normalize and validate target Drive filename against injection and reserved names."""
        if target_name == "":
            nfc_base = unicodedata.normalize("NFC", fallback_name)
            candidate = sanitize_attachment_filename(nfc_base, index=0, mime_type=mime_type)
        else:
            if not target_name.strip():
                raise ValueError("Target filename cannot be whitespace-only.")
            if any(tok in target_name for tok in _FORBIDDEN_NAME_CHARS):
                raise ValueError(f"Invalid target_name '{target_name}'.")
            if _has_control_chars(target_name) or INVISIBLE_UNICODE_RE.search(target_name):
                raise ValueError("Target filename contains forbidden control characters.")
            nfc = unicodedata.normalize("NFC", target_name).strip()
            cleaned = INVISIBLE_UNICODE_RE.sub("", nfc).replace("`", "").strip()
            if not cleaned.lstrip(".").strip():
                raise ValueError(f"Invalid target_name '{target_name}'.")
            candidate = sanitize_attachment_filename(nfc, index=0, mime_type=mime_type)
        if candidate == self._settings.referentiel_drive_folder_name:
            raise PermissionError(f"Uploading with reserved Drive name '{candidate}' is forbidden.")
        return candidate

    def _resolve_referentiel_id(self, entries: Mapping[str, DriveEntry]) -> str:
        """Resolve _ALFRED_REFERENTIEL_ folder ID from bookmarks or root entries."""
        bm_id = (self._state_store.bookmarks.load().referentiel_folder_id or "").strip()
        if bm_id:
            return bm_id
        ref_name = self._settings.referentiel_drive_folder_name
        for entry in entries.values():
            if entry.is_folder and entry.name == ref_name and not entry.parents:
                return entry.file_id
        return ""

    def _assert_id_not_restricted(
        self, item_id: str, name: str, protected: set[str], ref_id: str, ref_name: str
    ) -> None:
        """Raise PermissionError if item_id or name matches protected or referentiel policy."""
        if item_id in protected or (ref_id and item_id == ref_id) or name == ref_name:
            raise PermissionError(
                f"Access denied: Drive target '{item_id}' touches protected policy."
            )

    def _validate_parent_and_ancestors(self, parent_id: str) -> tuple[Any, str]:
        """Validate parent folder status and full ancestor chain locally first, then live."""
        protected = set(self._settings.security.protected_signature_drive_ids)
        entries = self._state_store.drive_index.load().entries
        ref_id = self._resolve_referentiel_id(entries)
        ref_name = self._settings.referentiel_drive_folder_name
        self._check_local_ancestors(parent_id, entries, protected, ref_id, ref_name)

        drive_client = self._drive.get_raw_client()
        parent_meta = (
            drive_client.files()
            .get(fileId=parent_id, fields="id,name,mimeType,parents,trashed")
            .execute()
        )
        self._check_full_ancestors(
            drive_client, parent_id, parent_meta, entries, protected, ref_id, ref_name
        )
        if (
            not isinstance(parent_meta, Mapping)
            or parent_meta.get("mimeType") != FOLDER_MIME
            or bool(parent_meta.get("trashed", False))
        ):
            raise ValueError(f"Drive parent_id '{parent_id}' is not an active Drive folder.")
        return drive_client, str(parent_meta.get("name", "") or "")

    def _check_local_ancestors(
        self, parent_id: str, entries: Mapping[str, DriveEntry],
        protected: set[str], ref_id: str, ref_name: str,
    ) -> None:
        """Fast-fail ancestor walk on local DriveMetadataIndex prior to Drive API calls."""
        seen: set[str] = set()
        queue: list[tuple[str, int]] = [(parent_id, 0)]
        while queue:
            cur_id, depth = queue.pop()
            if not cur_id or cur_id in seen or depth > _MAX_ANCESTOR_DEPTH:
                continue
            seen.add(cur_id)
            entry = entries.get(cur_id)
            self._assert_id_not_restricted(
                cur_id, entry.name if entry else "", protected, ref_id, ref_name
            )
            if entry is not None:
                unvisited = [p for p in entry.parents if p and p not in seen]
                if unvisited:
                    if depth >= _MAX_ANCESTOR_DEPTH:
                        raise PermissionError(
                            f"Access denied: ancestor depth exceeded {_MAX_ANCESTOR_DEPTH}."
                        )
                    queue.extend((p, depth + 1) for p in unvisited)

    def _check_full_ancestors(
        self, drive_client: Any, parent_id: str, parent_meta: Any,
        entries: Mapping[str, DriveEntry], protected: set[str], ref_id: str, ref_name: str,
    ) -> None:
        """Walk full ancestor chain up to depth 64 preferring live Drive metadata."""
        seen: set[str] = set()
        queue: list[tuple[str, int]] = [(parent_id, 0)]
        while queue:
            cur_id, depth = queue.pop()
            if not cur_id or cur_id in seen or depth > _MAX_ANCESTOR_DEPTH:
                continue
            actual_id, name, parents = self._resolve_node_meta(
                drive_client, cur_id, depth, parent_id, parent_meta, entries
            )
            seen.add(cur_id)
            if actual_id:
                seen.add(actual_id)
            self._assert_id_not_restricted(actual_id or cur_id, name, protected, ref_id, ref_name)
            self._assert_id_not_restricted(cur_id, name, protected, ref_id, ref_name)
            unvisited = [p for p in parents if p and p not in seen]
            if unvisited:
                if depth >= _MAX_ANCESTOR_DEPTH:
                    raise PermissionError(
                        f"Access denied: ancestor depth exceeded {_MAX_ANCESTOR_DEPTH}."
                    )
                queue.extend((p, depth + 1) for p in unvisited)

    def _entry_fallback(
        self, cur_id: str, entries: Mapping[str, DriveEntry]
    ) -> tuple[str, str, list[str]]:
        """Return (cur_id, name, parents) from local drive_index when live lookup fails."""
        entry = entries.get(cur_id)
        if entry is None:
            return cur_id, "", []
        return cur_id, entry.name, [p for p in entry.parents if p]

    def _resolve_node_meta(
        self,
        drive_client: Any,
        cur_id: str,
        depth: int,
        parent_id: str,
        parent_meta: Any,
        entries: Mapping[str, DriveEntry],
    ) -> tuple[str, str, list[str]]:
        """Resolve (actual_id, name, parent_ids) from live Drive API first, index fallback."""
        if depth == 0 and cur_id == parent_id and isinstance(parent_meta, Mapping):
            actual_id = str(parent_meta.get("id") or cur_id)
            raw_parents = [str(p) for p in parent_meta.get("parents", []) if p]
            if "parents" not in parent_meta and cur_id in entries:
                raw_parents = [p for p in entries[cur_id].parents if p]
            return actual_id, str(parent_meta.get("name", "")), raw_parents
        if depth == 0:
            return self._entry_fallback(cur_id, entries)
        try:
            meta = (
                drive_client.files().get(fileId=cur_id, fields="id,name,parents,trashed").execute()
            )
        except KeyError:
            return self._entry_fallback(cur_id, entries)
        except Exception as exc:
            if getattr(getattr(exc, "resp", None), "status", None) in {403, 404}:
                return self._entry_fallback(cur_id, entries)
            raise
        if not isinstance(meta, Mapping):
            return self._entry_fallback(cur_id, entries)
        return (
            str(meta.get("id") or cur_id),
            str(meta.get("name", "")),
            [str(p) for p in meta.get("parents", []) if p],
        )

    def _find_existing_file(
        self,
        drive_client: Any,
        parent_id: str,
        final_name: str,
        protected: set[str],
    ) -> Mapping[str, Any] | None:
        """Find an active non-folder file matching final_name inside parent_id."""
        safe_parent = escape_drive_query_literal(parent_id)
        safe_name = escape_drive_query_literal(final_name)
        query = (
            f"'{safe_parent}' in parents and name = '{safe_name}' "
            f"and mimeType != '{FOLDER_MIME}' and trashed = false"
        )
        resp = drive_client.files().list(q=query, fields=f"files({_UPLOAD_FIELDS})").execute()
        files = resp.get("files", []) if isinstance(resp, Mapping) else []
        non_folders: list[Mapping[str, Any]] = []
        for item in files:
            if not isinstance(item, Mapping):
                continue
            item_id = str(item.get("id", ""))
            item_parents = [str(p) for p in item.get("parents", []) if p]
            if item_id in protected or any(p in protected for p in item_parents):
                raise PermissionError("Access denied: matched Drive item is protected.")
            if item.get("mimeType") != FOLDER_MIME:
                non_folders.append(item)
        return non_folders[0] if non_folders else None

    def _execute_upload(
        self,
        drive_client: Any,
        existing: Mapping[str, Any] | None,
        overwrite: bool,
        raw_bytes: bytes,
        mime_type: str,
        parent_id: str,
        final_name: str,
    ) -> tuple[Mapping[str, Any], bool, bool]:
        """Deduplicate, overwrite existing Drive file, or create a new Drive file."""
        if existing is not None:
            if not overwrite:
                return existing, True, False
            existing_id = str(existing.get("id", ""))
            media = MediaIoBaseUpload(io.BytesIO(raw_bytes), mimetype=mime_type, resumable=False)
            updated = (
                drive_client.files()
                .update(
                    fileId=existing_id,
                    body={"name": final_name},
                    media_body=media,
                    fields=_UPLOAD_FIELDS,
                )
                .execute()
            )
            return updated, False, True
        media = MediaIoBaseUpload(io.BytesIO(raw_bytes), mimetype=mime_type, resumable=False)
        body = {"name": final_name, "parents": [parent_id], "mimeType": mime_type}
        created = (
            drive_client.files()
            .create(body=body, media_body=media, fields=_UPLOAD_FIELDS)
            .execute()
        )
        return created, False, False

    def _invalidate_read_cache(self, file_id: str) -> None:
        """Evict file_id from local drive_read_cache after an overwrite mutation."""
        self._state_store.drive_read_cache.update(
            lambda cur: cur.model_copy(
                update={"items": {k: v for k, v in cur.items.items() if k != file_id}}
            )
        )

    def _upsert_drive_index_entry(
        self,
        drive_id: str,
        drive_name: str,
        parent_id: str,
        parent_name: str,
        drive_mime: str,
        modified_time: str = "",
    ) -> str:
        """Atomically insert or update the uploaded DriveEntry preserving concurrent state."""
        resolved_path = ""

        def _apply(cur: DriveMetadataIndex) -> DriveMetadataIndex:
            """Apply atomic DriveEntry update preserving start_page_token and entries."""
            nonlocal resolved_path
            parent_entry = cur.entries.get(parent_id)
            if parent_entry is not None and parent_entry.path:
                resolved_path = f"{parent_entry.path.rstrip('/')}/{drive_name}"
            elif parent_name:
                resolved_path = f"/{parent_name.strip('/')}/{drive_name}"
            else:
                resolved_path = f"/{drive_name}"
            entry = DriveEntry(
                file_id=drive_id,
                name=drive_name,
                mime_type=drive_mime,
                parents=[parent_id],
                modified_time=modified_time,
                path=resolved_path,
                is_folder=False,
                trashed=False,
            )
            entries = {**cur.entries, drive_id: entry}
            folders = [e for e in entries.values() if e.is_folder]
            files = [e for e in entries.values() if not e.is_folder]
            top_folders = sorted(
                {
                    e.path.strip("/").split("/")[0]
                    for e in folders
                    if e.path and len(e.path.strip("/").split("/")) == 1
                }
            )
            return cur.model_copy(
                update={
                    "last_synced_at": utc_now_iso(),
                    "folder_count": len(folders),
                    "file_count": len(files),
                    "top_level_folders": top_folders,
                    "entries": entries,
                }
            )

        self._state_store.drive_index.update(_apply)
        return resolved_path

    def _record_self_mutation(
        self, drive_id: str, parent_id: str, res_meta: Mapping[str, Any]
    ) -> None:
        """Record upload fingerprint in drive_watcher_ledger and append governance audit."""
        fp = _compute_fingerprint(res_meta)
        parents = [str(p) for p in res_meta.get("parents", []) if p] or [parent_id]

        def _update_ledger(cur: Any) -> Any:
            """Insert or refresh self-mutated Drive file fingerprint in ledger."""
            prev = cur.events.get(drive_id)
            history = list(prev.recent_fingerprints) if prev is not None else []
            if prev is not None and prev.version_fingerprint and prev.version_fingerprint != fp:
                history.append(prev.version_fingerprint)
            ev = ProcessedDriveEvent(
                file_id=drive_id,
                version_fingerprint=fp,
                recent_fingerprints=history[-20:],
                parent_ids=parents,
                origin="alfred_self_mutation",
                outcome="UPLOAD_LOCAL_FILE",
            )
            return cur.model_copy(update={"events": {**cur.events, drive_id: ev}})

        self._state_store.drive_watcher_ledger.update(_update_ledger)
        digest = hashlib.sha256(f"{drive_id}:{fp}:UPLOAD_LOCAL_FILE".encode()).hexdigest()
        self._state_store.drive_governance_audit.append(
            ProcessedItemEvent(
                item_type="drive_governance",
                item_id=drive_id,
                sha256=digest,
                outcome="UPLOAD_LOCAL_FILE",
                details=f"parents={parents} fp={fp}",
            )
        )
