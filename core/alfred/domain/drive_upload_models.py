"""Pure domain models for validated local-to-Google-Drive file uploads."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class DriveLocalUploadResult(BaseModel):
    """Immutable outcome record for uploading or deduplicating a local file on Drive."""

    model_config = ConfigDict(frozen=True)

    source_path: str
    source_filename: str
    drive_file_id: str
    drive_name: str
    parent_id: str
    mime_type: str
    size_bytes: int
    web_view_link: str = ""
    path: str = ""
    deduplicated: bool = False
    updated: bool = False
