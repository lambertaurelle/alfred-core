"""Pure Google Drive metadata normalization, delta merging, and text extraction helpers."""

from __future__ import annotations

import io
from collections.abc import Callable
from typing import Any

from pypdf import PdfReader

from alfred.domain.models import DriveEntry, DriveMetadataIndex, utc_now_iso

FOLDER_MIME = "application/vnd.google-apps.folder"
GDOC_MIME = "application/vnd.google-apps.document"
GSHEET_MIME = "application/vnd.google-apps.spreadsheet"
GSLIDE_MIME = "application/vnd.google-apps.presentation"
PDF_MIME = "application/pdf"


def escape_drive_query_literal(value: str) -> str:
    """Escape backslashes and single quotes for Google Drive v3 query expressions.

    Args:
        value: Raw literal string embedded in a Drive search query.

    Returns:
        Escaped literal safe for single-quoted Drive q clauses.
    """
    return value.replace("\\", "\\\\").replace("'", "\\'")


def to_drive_entry(raw: dict[str, Any]) -> DriveEntry:
    """Convert raw Google Drive API metadata dict into a DriveEntry.

    Args:
        raw: Raw Google Drive file metadata mapping.

    Returns:
        Normalized DriveEntry value object.
    """
    mime = str(raw.get("mimeType", ""))
    return DriveEntry(
        file_id=str(raw["id"]),
        name=str(raw.get("name", "")),
        mime_type=mime,
        parents=[str(p) for p in raw.get("parents", [])],
        modified_time=str(raw.get("modifiedTime", "")),
        is_folder=(mime == FOLDER_MIME),
        trashed=bool(raw.get("trashed", False)),
    )


def populate_drive_paths(entries: dict[str, DriveEntry]) -> None:
    """Resolve hierarchical '/Folder/Subfolder/File' paths in-place across entries.

    Args:
        entries: Mutable mapping of file_id to DriveEntry records.
    """
    for fid, entry in list(entries.items()):
        segments = [entry.name]
        seen = {fid}
        parent_id = entry.parents[0] if entry.parents else ""
        while parent_id and parent_id in entries and parent_id not in seen:
            seen.add(parent_id)
            parent = entries[parent_id]
            segments.append(parent.name)
            parent_id = parent.parents[0] if parent.parents else ""
        segments.reverse()
        entries[fid] = entry.model_copy(update={"path": "/" + "/".join(segments)})


def build_drive_index_snapshot(
    entries: dict[str, DriveEntry],
    token: str,
) -> DriveMetadataIndex:
    """Build a DriveMetadataIndex snapshot with computed counts and top-level folders.

    Args:
        entries: Path-resolved mapping of file_id to DriveEntry.
        token: Drive changes startPageToken cursor.

    Returns:
        Populated DriveMetadataIndex snapshot.
    """
    folders = [e for e in entries.values() if e.is_folder]
    files = [e for e in entries.values() if not e.is_folder]
    top_folders = sorted(
        {
            e.path.strip("/").split("/")[0]
            for e in folders
            if e.path and len(e.path.strip("/").split("/")) == 1
        }
    )
    return DriveMetadataIndex(
        start_page_token=token,
        last_synced_at=utc_now_iso(),
        folder_count=len(folders),
        file_count=len(files),
        top_level_folders=top_folders,
        entries=entries,
    )


def merge_drive_delta_entries(
    prev_entries: dict[str, DriveEntry],
    changes: list[dict[str, Any]],
) -> dict[str, DriveEntry]:
    """Apply incremental Drive changes onto prev_entries, dropping external orphans.

    Args:
        prev_entries: Existing indexed entries keyed by file_id.
        changes: Raw Google Drive changes.list delta records.

    Returns:
        Updated entries mapping with recalculated hierarchical paths.
    """
    entries = dict(prev_entries)
    batch_owned = {
        str(ch.get("fileId", ""))
        for ch in changes
        if str(ch.get("fileId", ""))
        and not ch.get("removed")
        and not (ch.get("file") or {}).get("trashed")
        and bool((ch.get("file") or {}).get("ownedByMe", True))
    }
    known_ids = set(entries.keys()) | batch_owned
    for change in changes:
        fid = str(change.get("fileId", ""))
        file_obj = change.get("file") or {}
        if change.get("removed") or file_obj.get("trashed"):
            entries.pop(fid, None)
        elif fid and file_obj:
            owned = bool(file_obj.get("ownedByMe", True))
            parents = [str(p) for p in file_obj.get("parents", []) if p]
            if owned or any(p in known_ids for p in parents):
                entries[fid] = to_drive_entry(file_obj)
    populate_drive_paths(entries)
    return entries


def extract_spreadsheet_text(
    drive_client: Any,
    sheets_client: Any | None,
    file_id: str,
) -> tuple[str, str]:
    """Extract Google Sheets text via Sheets v4 (all tabs) or Drive CSV export fallback.

    Args:
        drive_client: Google Drive v3 API client resource.
        sheets_client: Optional Google Sheets v4 API client resource.
        file_id: Google Spreadsheet identifier.

    Returns:
        Tuple of (extraction_method, formatted_text).
    """
    if sheets_client is None:
        raw = drive_client.files().export(fileId=file_id, mimeType="text/csv").execute()
        txt = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        return ("gsheet_export_csv", txt)
    api = sheets_client.spreadsheets()
    meta = api.get(spreadsheetId=file_id, fields="sheets.properties.title").execute()
    sheets = meta.get("sheets", []) if isinstance(meta, dict) else []
    titles = [
        s["properties"]["title"]
        for s in sheets
        if isinstance(s, dict) and isinstance(s.get("properties", {}).get("title"), str)
    ]
    if len(titles) > 1:
        sections = []
        for title in titles:
            rng = f"'{title.replace(chr(39), chr(39) * 2)}'!A1:Z500"
            resp = api.values().get(spreadsheetId=file_id, range=rng).execute()
            vals = resp.get("values", [])
            sections.append(f"[{title}]\n" + "\n".join("\t".join(map(str, r)) for r in vals))
        return ("gsheet_values_get", "\n\n".join(sections))
    rng = f"'{titles[0].replace(chr(39), chr(39) * 2)}'!A1:Z500" if titles else "A1:Z500"
    vals = api.values().get(spreadsheetId=file_id, range=rng).execute().get("values", [])
    return ("gsheet_values_get", "\n".join("\t".join(map(str, r)) for r in vals))


def extract_by_mime(
    drive_client: Any,
    sheets_client: Any | None,
    file_id: str,
    mime_type: str,
    vision_ocr_fn: Callable[[bytes, str], str] | None = None,
) -> tuple[str, str]:
    """Extract UTF-8 text using 0-OCR native APIs first and Vision hook only on scans.

    Args:
        drive_client: Google Drive v3 API client resource.
        sheets_client: Optional Google Sheets v4 API client resource.
        file_id: Google Drive file identifier.
        mime_type: File MIME type string.
        vision_ocr_fn: Optional Vision OCR hook invoked only for image-only PDFs.

    Returns:
        Tuple of (extraction_method, extracted_text).
    """
    if mime_type == GDOC_MIME:
        raw = drive_client.files().export(fileId=file_id, mimeType="text/markdown").execute()
        txt = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        return ("gdoc_export_markdown", txt)
    if mime_type == GSHEET_MIME:
        return extract_spreadsheet_text(drive_client, sheets_client, file_id)
    if mime_type == GSLIDE_MIME:
        raw = drive_client.files().export(fileId=file_id, mimeType="text/plain").execute()
        txt = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
        return ("gslide_export_text", txt)
    raw_val = drive_client.files().get_media(fileId=file_id).execute()
    raw_bytes = raw_val if isinstance(raw_val, bytes) else str(raw_val).encode("utf-8")
    if mime_type == PDF_MIME:
        reader = PdfReader(io.BytesIO(raw_bytes))
        extracted = "\n".join((page.extract_text() or "") for page in reader.pages).strip()
        if extracted:
            return ("pypdf_native_text", extracted)
        if vision_ocr_fn is not None:
            return ("vision_ocr_fallback", vision_ocr_fn(raw_bytes, file_id))
        return ("vision_ocr_pending", f"[VISION_OCR_REQUIRED:{file_id}]")
    return ("raw_utf8", raw_bytes.decode("utf-8", errors="replace"))


def render_init_drive_plan(index: DriveMetadataIndex, referentiel_folder_name: str) -> str:
    """Render the First-Run Gate implementation_plan.md proposing 00_drive_taxonomy.

    Args:
        index: Initial DriveMetadataIndex snapshot.
        referentiel_folder_name: Configured Drive backup folder name.

    Returns:
        Markdown Gate plan document.
    """
    folder_bullets = "\n".join(f"- `{n}/`" for n in index.top_level_folders) or "- `(Root)`"
    sample_files = [e.path for e in list(index.entries.values()) if not e.is_folder][:10]
    file_bullets = "\n".join(f"- `{path}`" for path in sample_files) or "- `(No files)`"
    return (
        "# Google Drive First-Run Initialization Plan (`init-drive`)\n\n"
        "## 1. Exhaustive Scan Summary\n"
        f"- **Analyzed folders**: {index.folder_count}\n"
        f"- **Indexed files**: {index.file_count}\n"
        f"- **Delta token (`startPageToken`)**: `{index.start_page_token}`\n\n"
        "## 2. Detected Root Folders\n"
        f"{folder_bullets}\n\n"
        "## 3. Sample Indexed Tree\n"
        f"{file_bullets}\n\n"
        "## 4. Proposal for `00_drive_taxonomy_and_filing_rules.md`\n"
        "After validation (`Proceed` -> `alfred init-drive --execute`), Alfred will save "
        "this taxonomy in `00_drive_taxonomy_and_filing_rules.md` "
        f"and back it up to `{referentiel_folder_name}`.\n"
    )
