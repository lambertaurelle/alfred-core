"""Google Drive v3 + drivemcp connector, First-Run scaffolder (init-drive), & 0-OCR reader."""

from __future__ import annotations

import io
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from alfred.domain.models import (
    AlfredPaths,
    AlfredSettings,
    DriveCachedContent,
    DriveEntry,
    DriveMetadataIndex,
    FrontmatterSchema,
    KnowledgeDocument,
    fold_accents,
)
from alfred.repositories.state_store import StateStore
from alfred.services import workspace_mcp_adapters as mcp_adapters
from alfred.services.drive_extract_helpers import (
    FOLDER_MIME,
    GDOC_MIME,
    GSHEET_MIME,
    GSLIDE_MIME,
    PDF_MIME,
    build_drive_index_snapshot,
    escape_drive_query_literal,
    extract_by_mime,
    merge_drive_delta_entries,
    populate_drive_paths,
    render_init_drive_plan,
    to_drive_entry,
)
from alfred.services.google_auth import GoogleOAuthService
from alfred.services.knowledge_service import KnowledgeService
from alfred.services.workspace_mcp_client import WorkspaceMcpClient, WorkspaceMcpTransportError

__all__ = [
    "FOLDER_MIME",
    "GDOC_MIME",
    "GSHEET_MIME",
    "GSLIDE_MIME",
    "PDF_MIME",
    "DriveService",
]


def _escape_drive_query_literal(value: str) -> str:
    """Escape backslashes and single quotes for Google Drive v3 query expressions."""
    return escape_drive_query_literal(value)


class DriveService:
    """Google Drive v3 service handling init-drive, delta changes, 0-OCR read, and .md backup."""

    def __init__(
        self,
        paths: AlfredPaths,
        settings: AlfredSettings,
        state_store: StateStore,
        drive_client: Any | None = None,
        sheets_client: Any | None = None,
        vision_ocr_fn: Callable[[bytes, str], str] | None = None,
        oauth_service: GoogleOAuthService | None = None,
        mcp_client: WorkspaceMcpClient | None = None,
    ) -> None:
        """Initialize the Google Drive service.

        Args:
            paths: Resolved AlfredPaths filesystem layout.
            settings: Structural runtime settings.
            state_store: Local atomic state and cache store.
            drive_client: Optional injected Google Drive v3 client.
            sheets_client: Optional injected Google Sheets v4 client.
            vision_ocr_fn: Optional Vision OCR hook for scanned image PDFs.
            oauth_service: Optional shared GoogleOAuthService instance.
            mcp_client: Optional WorkspaceMcpClient for official drivemcp routing.
        """
        self._paths = paths
        self._settings = settings
        self._state_store = state_store
        self._drive_client = drive_client
        self._sheets_client = sheets_client
        self._vision_ocr_fn = vision_ocr_fn
        self._oauth = oauth_service or GoogleOAuthService(paths, settings)
        self._mcp_client = mcp_client

    def _acquire_sync_lock(self) -> AbstractContextManager[None]:
        """Acquire reentrant Drive sync lock when supported by the StateStore."""
        if hasattr(self._state_store, "acquire_drive_sync_lock"):
            return self._state_store.acquire_drive_sync_lock()
        return nullcontext()

    def assert_not_protected(self, file_id: str) -> None:
        """Raise PermissionError when file_id or its local ancestors touch signature vault.

        Args:
            file_id: Google Drive file or folder identifier to inspect.

        Raises:
            PermissionError: If file_id or an ancestor is in protected_signature_drive_ids.
        """
        self._assert_not_protected(file_id)

    def _assert_not_protected(self, file_id: str) -> None:
        """Raise PermissionError when file_id or its local ancestors touch signature vault."""
        protected = set(self._settings.security.protected_signature_drive_ids)
        if file_id in protected:
            raise PermissionError(
                f"Access denied: Drive file '{file_id}' is protected by signature_vault policy."
            )
        entries = self._state_store.drive_index.load().entries
        seen: set[str] = set()
        queue = [file_id]
        while queue:
            cur = queue.pop()
            if not cur or cur in seen:
                continue
            seen.add(cur)
            if cur in protected:
                raise PermissionError(
                    f"Access denied: Drive file '{file_id}' is inside protected '{cur}'."
                )
            if cur in entries:
                queue.extend(p for p in entries[cur].parents if p not in seen)

    def init_drive(
        self, *, preserve_watcher_token: bool = False
    ) -> tuple[DriveMetadataIndex, str]:
        """Execute First-Run exhaustive scan of Google Drive and generate taxonomy Gate plan.

        Args:
            preserve_watcher_token: When True, keep an existing drive_watcher_page_token intact.

        Returns:
            Tuple of (persisted DriveMetadataIndex, implementation_plan.md Markdown string).
        """
        with self._acquire_sync_lock():
            client = self._require_drive_client()
            raw_items = self._fetch_all_drive_items(client)
            entries = self._build_indexed_entries(raw_items)
            token_resp = client.changes().getStartPageToken().execute()
            start_token = str(token_resp.get("startPageToken") or "")
            index = build_drive_index_snapshot(entries, start_token)
            self._state_store.drive_index.save(index)
            bm_upd: dict[str, Any] = {
                "drive_page_token": start_token,
                "drive_last_synced_at": index.last_synced_at,
            }
            self._state_store.bookmarks.update(
                lambda b: b.model_copy(
                    update=(
                        bm_upd
                        if preserve_watcher_token and b.drive_watcher_page_token
                        else {
                            **bm_upd,
                            "drive_watcher_page_token": start_token,
                            "drive_watcher_last_polled_at": index.last_synced_at,
                        }
                    )
                )
            )
            return index, render_init_drive_plan(
                index, self._settings.referentiel_drive_folder_name
            )

    def build_family_office_discovery_map(self) -> dict[str, Any]:
        """Cluster the indexed Google Drive tree by top-level domain for First-Run onboarding.

        Returns:
            Structured dictionary grouping subfolders and key documents per top-level folder.
        """
        index = (
            self._state_store.drive_index.load()
            if self._state_store.drive_index.exists()
            else self.init_drive()[0]
        )
        buckets: dict[str, dict[str, Any]] = {}
        for entry in index.entries.values():
            parts = [seg for seg in entry.path.strip("/").split("/") if seg]
            root_name = parts[0] if len(parts) > 1 or entry.is_folder else "(Root)"
            if root_name == self._settings.referentiel_drive_folder_name:
                continue
            b = buckets.setdefault(
                root_name, {"subfolders": set(), "file_count": 0, "key_documents": []}
            )
            if entry.is_folder and len(parts) >= 2:
                b["subfolders"].add(parts[1])
            elif not entry.is_folder:
                b["file_count"] += 1
                if len(b["key_documents"]) < 12:
                    b["key_documents"].append(
                        {"file_id": entry.file_id, "name": entry.name, "path": entry.path}
                    )
        return {
            "folder_count": index.folder_count,
            "file_count": index.file_count,
            "last_synced_at": index.last_synced_at,
            "domains": [
                {
                    "folder": name,
                    "subfolders": sorted(d["subfolders"])[:20],
                    "file_count": d["file_count"],
                    "key_documents": d["key_documents"],
                }
                for name, d in sorted(buckets.items())
            ],
        }

    def execute_init_drive_taxonomy(self, knowledge_service: KnowledgeService) -> KnowledgeDocument:
        """Persist Stage-3 00_drive_taxonomy_and_filing_rules.md from scanned Drive index.

        Args:
            knowledge_service: 3-tier YAML knowledge service handling local save & Drive backup.
        """
        index = (
            self._state_store.drive_index.load()
            if self._state_store.drive_index.exists()
            else self.init_drive()[0]
        )
        fm = FrontmatterSchema(
            id="drive_taxonomy_and_filing_rules",
            title="Google Drive Taxonomy & Filing Rules",
            domain="drive_governance",
            summary=f"Drive tree ({index.folder_count} folders, {index.file_count} files).",
            keywords=["drive", "taxonomy", "filing", "rules", "folders"],
            drive_source_ids=[],
        )
        folders = "\n".join(f"- `{n}/`" for n in index.top_level_folders[:30]) or "- `(Root)`"
        file_lines = [f"- `{e.path}`" for e in index.entries.values() if not e.is_folder]
        samples = "\n".join(file_lines)[:900] or "- `(No files)`"
        ref_dir = self._settings.referentiel_drive_folder_name
        body = (
            "# Google Drive Taxonomy & Filing Rules\n\n"
            "## 1. First-Run Indexing Metrics\n"
            f"- **Indexed folders**: {index.folder_count}\n"
            f"- **Indexed files**: {index.file_count}\n"
            f"- **Last synced**: `{index.last_synced_at}`\n\n"
            f"## 2. Detected Root Folders\n{folders}\n\n"
            f"## 3. Sample Indexed Tree\n{samples}\n\n"
            "## 4. Filing Rules\n"
            "- Original supporting documents stay in their thematic Google Drive folders.\n"
            f"- Reference `.md` files are backed up to `{ref_dir}`.\n"
        )
        return knowledge_service.upsert_document("00_drive_taxonomy_and_filing_rules.md", fm, body)

    def sync_changes(self) -> DriveMetadataIndex:
        """Apply incremental 0-token delta updates via drive.changes().list.

        Returns:
            Updated DriveMetadataIndex persisted to drive_metadata_index.json.
        """
        with self._acquire_sync_lock():
            client = self._require_drive_client()
            index = self._state_store.drive_index.load()
            page_token = index.start_page_token or (
                self._state_store.bookmarks.load().drive_page_token or ""
            )
            if not page_token:
                return self.init_drive(preserve_watcher_token=True)[0]
            changes, new_start_token = self._fetch_changes_pages(client, page_token)

            def _apply(cur: DriveMetadataIndex) -> DriveMetadataIndex:
                """Merge Drive deltas onto latest drive_index entries under lock."""
                entries = merge_drive_delta_entries(cur.entries, changes)
                return build_drive_index_snapshot(entries, new_start_token)

            updated = self._state_store.drive_index.update(_apply)
            self._state_store.bookmarks.update(
                lambda b: b.model_copy(
                    update={
                        "drive_page_token": new_start_token,
                        "drive_last_synced_at": updated.last_synced_at,
                    }
                )
            )
            return updated

    def search_index(self, query: str) -> list[DriveEntry]:
        """Search the local Drive metadata index at 0 tokens by file name or folder path.

        Args:
            query: Substring query matched accent- and case-insensitively against name and path.

        Returns:
            Matching DriveEntry items sorted by path.
        """
        needle = fold_accents(query).strip()
        index = self._state_store.drive_index.load()
        return sorted(
            (
                e
                for e in index.entries.values()
                if needle in fold_accents(e.name) or needle in fold_accents(e.path)
            ),
            key=lambda item: item.path or item.name,
        )

    def read_file_text(self, file_id: str) -> str:
        """Read a Google Drive file natively (0-OCR first) with (file_id, modifiedTime) cache.

        Args:
            file_id: Google Drive file identifier.

        Returns:
            Extracted UTF-8 text content.

        Raises:
            PermissionError: If file_id belongs to protected_signature_drive_ids.
        """
        self._assert_not_protected(file_id)
        if self._mcp_client is not None and self._mcp_client.is_enabled():
            try:
                return mcp_adapters.read_file_content(self._mcp_client, file_id)
            except WorkspaceMcpTransportError:
                if not self._mcp_client.fallback_to_rest_on_error:
                    raise

        client = self._require_drive_client()
        meta = client.files().get(fileId=file_id, fields="id,name,mimeType,modifiedTime").execute()
        modified_time, mime_type = str(meta.get("modifiedTime", "")), str(meta.get("mimeType", ""))
        cached = self._state_store.drive_read_cache.load().items.get(file_id)
        if cached is not None and cached.modified_time == modified_time:
            return cached.text
        method, text = extract_by_mime(
            client, self._sheets_client, file_id, mime_type, vision_ocr_fn=self._vision_ocr_fn
        )
        entry = DriveCachedContent(
            file_id=file_id, modified_time=modified_time, extraction_method=method, text=text
        )
        self._state_store.drive_read_cache.update(
            lambda cur: cur.model_copy(update={"items": {**cur.items, file_id: entry}})
        )
        return text

    def backup_markdown_file(self, file_name: str, content: str) -> str:
        """Back up an up-to-date .md reference file intact to _ALFRED_REFERENTIEL_ on Drive.

        Args:
            file_name: Reference .md file name (e.g. '02_assets_and_key_contracts.md').
            content: Full Markdown string including YAML frontmatter.

        Returns:
            Google Drive file_id of the created or updated backup file.
        """
        if self._mcp_client is not None and self._mcp_client.is_enabled():
            try:
                ref_id = self._state_store.bookmarks.load().referentiel_folder_id or ""
                return mcp_adapters.backup_markdown_to_drive(
                    self._mcp_client,
                    file_name,
                    content,
                    referentiel_folder_name=self._settings.referentiel_drive_folder_name,
                    referentiel_folder_id=ref_id,
                )
            except WorkspaceMcpTransportError:
                if not self._mcp_client.fallback_to_rest_on_error:
                    raise

        from googleapiclient.http import MediaIoBaseUpload

        client = self._require_drive_client()
        folder_id = self._ensure_referentiel_folder(client)
        safe_f = escape_drive_query_literal(folder_id)
        safe_n = escape_drive_query_literal(file_name)
        query = f"'{safe_f}' in parents and name = '{safe_n}' and trashed = false"
        existing = client.files().list(q=query, fields="files(id,name)").execute().get("files", [])
        media = MediaIoBaseUpload(
            io.BytesIO(content.encode("utf-8")), mimetype="text/markdown", resumable=False
        )
        if existing:
            target_id = str(existing[0]["id"])
            client.files().update(fileId=target_id, media_body=media).execute()
            return target_id
        body = {"name": file_name, "parents": [folder_id], "mimeType": "text/markdown"}
        created = client.files().create(body=body, media_body=media, fields="id").execute()
        return str(created["id"])

    def get_raw_client(self) -> Any:
        """Return the underlying Google Drive v3 client, initializing it lazily when needed."""
        return self._require_drive_client()

    def _require_drive_client(self) -> Any:
        """Return injected Drive client or build one lazily via GoogleOAuthService."""
        if self._drive_client is not None:
            return self._drive_client
        from googleapiclient.discovery import build

        creds = self._oauth.load_credentials()
        self._drive_client = build("drive", "v3", credentials=creds)
        if self._sheets_client is None:
            self._sheets_client = build("sheets", "v4", credentials=creds)
        return self._drive_client

    def _fetch_all_drive_items(self, client: Any) -> list[dict[str, Any]]:
        """Paginate through the entire non-trashed Google Drive file list."""
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        fields = "nextPageToken,files(id,name,mimeType,parents,modifiedTime,trashed)"
        while True:
            kw: dict[str, Any] = {"pageSize": 1000, "q": "trashed = false", "fields": fields}
            if page_token:
                kw["pageToken"] = page_token
            resp = client.files().list(**kw).execute()
            items.extend(resp.get("files", []))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return items

    def _fetch_changes_pages(
        self, client: Any, start_token: str
    ) -> tuple[list[dict[str, Any]], str]:
        """Collect paginated Drive changes before mutating local index or cursor."""
        fields = (
            "nextPageToken,newStartPageToken,"
            "changes(fileId,removed,file(id,name,mimeType,parents,modifiedTime,ownedByMe,trashed))"
        )
        collected: list[dict[str, Any]] = []
        next_token = new_start_token = start_token
        while next_token:
            resp = client.changes().list(pageToken=next_token, fields=fields).execute()
            collected.extend(resp.get("changes", []))
            new_start_token = str(resp.get("newStartPageToken") or new_start_token)
            next_token = str(resp.get("nextPageToken") or "")
        return collected, new_start_token

    def _build_indexed_entries(self, raw_items: list[dict[str, Any]]) -> dict[str, DriveEntry]:
        """Build full path-resolved DriveEntry map from raw items."""
        entries = {str(it["id"]): to_drive_entry(it) for it in raw_items if not it.get("trashed")}
        populate_drive_paths(entries)
        return entries

    def _ensure_referentiel_folder(self, client: Any) -> str:
        """Locate or create the _ALFRED_REFERENTIEL_ backup folder on Google Drive."""
        bookmarks = self._state_store.bookmarks.load()
        if bookmarks.referentiel_folder_id:
            return bookmarks.referentiel_folder_id
        fname = self._settings.referentiel_drive_folder_name
        esc_name = escape_drive_query_literal(fname)
        query = f"mimeType = '{FOLDER_MIME}' and name = '{esc_name}' and trashed = false"
        found = client.files().list(q=query, fields="files(id,name)").execute().get("files", [])
        if found:
            folder_id = str(found[0]["id"])
        else:
            cr = client.files().create(body={"name": fname, "mimeType": FOLDER_MIME}, fields="id")
            folder_id = str(cr.execute()["id"])
        self._state_store.bookmarks.update(
            lambda b: b.model_copy(update={"referentiel_folder_id": folder_id})
        )
        return folder_id
