"""Pure domain models for Gmail MIME attachments and Gmail-to-Drive transfers."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class GmailAttachmentMeta(BaseModel):
    """Metadata describing a single MIME attachment part inside a Gmail message."""

    index: int
    message_id: str
    attachment_id: str = ""
    filename: str
    mime_type: str
    size_bytes: int = 0
    is_inline: bool = False


class GmailAttachmentContent(BaseModel):
    """Extracted in-memory textual representation of a Gmail attachment."""

    index: int
    message_id: str
    attachment_id: str = ""
    filename: str
    mime_type: str
    size_bytes: int = 0
    extraction_method: str
    text: str = ""
    truncated: bool = False


class DriveAttachmentTransferResult(BaseModel):
    """Outcome record of transferring a Gmail attachment into a Google Drive folder."""

    message_id: str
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


class AttachmentFilingTarget(BaseModel):
    """Directive targeting a single Gmail attachment for Drive archival."""

    model_config = ConfigDict(frozen=True)

    filename: str
    parent_id: str = ""
    target_name: str = ""


class DraftDriveAttachmentTarget(BaseModel):
    """Directive targeting a single Google Drive file for v1 Gmail draft attachment."""

    model_config = ConfigDict(frozen=True)

    drive_file_id: str
    attachment_name: str = ""


class CognitiveTriageDirectives(BaseModel):
    """Validated triage directives extracted from Agy cognitive classification."""

    model_config = ConfigDict(frozen=True)

    keep_in_inbox: bool = False
    needs_orchestrator_study: bool = False
    research_brief: list[str] = Field(default_factory=list)
    attachments_specified: bool = False
    attachments_to_save: list[AttachmentFilingTarget] = Field(default_factory=list)
    draft_drive_attachments: list[DraftDriveAttachmentTarget] = Field(default_factory=list)
    draft_cc: list[str] = Field(default_factory=list)


class MimeAttachmentPayload(BaseModel):
    """Immutable in-memory binary payload attached to an outbound Gmail MIME message."""

    model_config = ConfigDict(frozen=True)

    filename: str
    mime_type: str
    data: bytes
    drive_file_id: str = ""


class DraftAttachmentSummary(BaseModel):
    """Immutable metadata summary of a Google Drive file attached to a Gmail draft."""

    model_config = ConfigDict(frozen=True)

    drive_file_id: str
    filename: str
    mime_type: str
    size_bytes: int


class ComposedGmailDraftResult(BaseModel):
    """Immutable result returned after composing a Gmail draft with optional Drive attachments."""

    model_config = ConfigDict(frozen=True)

    draft_id: str
    message_id: str = ""
    thread_id: str = ""
    to: str
    cc: list[str] = Field(default_factory=list)
    subject: str
    from_header: str = ""
    attachments: list[DraftAttachmentSummary] = Field(default_factory=list)

