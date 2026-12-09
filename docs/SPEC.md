# Alfred V8.0 — Living Technical Specification (`docs/SPEC.md`)

This document is the single authoritative technical specification for the **`alfred-core`** mono-repo (V8.0). Curated sections define architecture, language, security, and governance invariants; the generated inventory below is deterministically maintained by AST inspection (`alfred sync-spec`).

---

## 1. Principles & Mono-Repo Separation (`core/` vs `instance/`)

- **`core/` (generic open-source)**: application code (`core/alfred/`), guardian scripts (`core/scripts/`), templates (`core/templates/`), specialist workspaces (`core/workspaces/`), isolated TDD test suite (`core/tests/`), and anonymized examples (`instance/examples/`).
- **`instance/` (private gitignored)**: `instance/config/settings.yaml`, `instance/secrets/` (OAuth2 tokens, `signature_vault/`), `instance/data/` (3-tier YAML knowledge sheets, Drive metadata index, state stores), and active `instance/extensions/*.py`.
- **Strict Decoupling**: no module under `core/` may import `instance` (`check_code_architecture.py`: `Instance Coupling` rule). Any hybrid capability submitted via `upstream-pr` must operate 100% standalone inside `core/` without depending on `instance/`.

---

## 2. 4-Layer OOP Clean Architecture, Language Governance & Guardians

```text
domain  <--  repositories  <--  services  <--  controllers  <--  main.py
```

1. **AST Invariants (`check_code_architecture.py`)**: `main.py <= 79L`, all other files `<= 500L`, all methods `<= 60L` excluding docstrings, 100% English Google docstrings (`Args:` required on parameterized public functions except `@property`), strict layer dependency DAG, and zero `import instance` inside `core/`.
2. **English-Only Repository & Bilingual FR/EN Runtime Invariant (`check_english_only.py`)**: all repository documentation, manifests, templates, `# comments`, docstrings, and non-allowlisted strings MUST be 100% English (`detect_french_in_text`), while Alfred's runtime remains natively bilingual in French and English (`BILINGUAL_RUNTIME_STRING_ALLOWLIST` for booking, triage, injection, and stopword detectors; matching user/email language for replies and knowledge).
3. **Zero Upstream Leak (`check-upstream-leak.sh`)**: scans the working tree, Git index, and active `HEAD` history (`git log HEAD`) to prevent personal data leaks across local or fork branches.
4. **Static Quality, Coverage & Living Spec**: `ruff check core`, `mypy --strict core/alfred core/scripts core/tests`, `pytest --cov=core --cov-fail-under=90`, and `docs/SPEC.md` freshness verified in pre-commit (`alfred sync-spec --check`).

---

## 3. Security, Identity & GCP Onboarding

- **`PreToolUse` Hook (`.agents/hooks.json` -> `security_pre_tool_hook.py`)**: blocks direct read/write access to `signature_vault/`, `client_secret*.json`, `token.json`, `mcp_oauth.json`, `oauth_pending.json`, and `leak_terms.txt`; enforces explicit confirmation (`force_ask`) on `apply-signature`; restricts `alfred-inbox` and `alfred-drive` from out-of-scope execution while explicitly allowing `auth-status` inside `alfred-inbox` and `auth-status` + `auth-google` inside `alfred-drive` (blocking shell chaining and secret paths).
- **Validated Local-to-Drive Uploads (`alfred upload-drive`, `DriveUploadService`, `local_upload_guard.py`)**: uploads regular local files into Google Drive with deduplication (`--overwrite` to replace and evict `drive_read_cache`), anti-loop ledger recording (`alfred_self_mutation`), and fail-closed hardening — rejecting `..` traversal, symlinks (`O_NOFOLLOW`), control/BiDi characters, secret filenames/directories, payloads over `25 MiB`, and any target folder touching `protected_signature_drive_ids` or `_ALFRED_REFERENTIEL_` across a 64-hop local + live ancestor walk; `PreToolUse` (`security_hook_helpers.py`) further enforces strict flag parsing (`allow_abbrev=False`), isolates `upload-drive` to `alfred-drive` when `features.drive_watcher: true`, and confines untrusted sandboxes (`alfred-inbox`, `alfred-drive`, `alfred-mcp`) exclusively to chat attachments inside `.user_uploaded/`.
- **Out-of-Band Handwritten Signature**: `prepare-signature` generates an unstamped preview PDF only, and `apply-signature` requires fresh explicit human consent (`USER_EXPLICIT`). Vault stamps (`signature.{pdf,png}` / `signature_stamp.{pdf,png}`) support both single-page PDF and native transparent PNG (`Image XObject` + `/SMask`, optional near-white background knockout via `security.signature_png_white_threshold`, and fail-closed bounded decoding).
- **Inbox Firewall, Priority Allowlists, Pre-Materialized Drive-Attached v1 Drafts & `sendAs` Identity**: priority sender/domain allowlists (`allowlist_senders`, `allowlist_domains`, strictly overridden by `denylist_*`), layout-preserving PDF extraction, HTML/Unicode sanitization (`EmailSanitizer`), random-nonce spotlighting, owner SPF/DKIM verification for `alfred-evolve`, pre-Gate materialization of unsent v1 Gmail drafts (`inbox_draft_materializer.py`) across `DRAFT_REPLY` and replyable `USER_ACTION_REQUIRED` (excluding self and `noreply`/bulk senders) with 0-token Drive candidate injection, in-memory Google Drive binary / Workspace PDF attachment composition (`GmailDraftComposerService`, `alfred create-draft` permitted in `alfred-inbox` while blocking protected Drive IDs and shell chaining), filtered `Cc:`, plain-text fallback on attachment errors, graceful HTTP `404` completion on `alfred send-draft` when already sent in Gmail, and automatic exclusion of owner personal addresses (`never_invite_emails`) and automated/bulk senders from Google Calendar invites.
- **Model Routing (`Neon` vs `Hydrogen (High)`), Periodic Housekeeping (`agy_housekeeping_service.py`) & Pytest Sandbox Isolation**: Brain workspaces (`alfred-onboard`, `alfred-life`, `alfred-evolve`, plus `force_orchestrator` escalations) route to `gemini-pro-orchestrator-neon` (`Orchestrator (Neon)`) without `--effort`, while Muscle workspaces (`alfred-inbox`, `alfred-calendar`, `alfred-tasks`, `alfred-drive`) and `[SILENT]` traces route to `gemini-4-hydrogen-high` (`Gemini 4 Hydrogen (High)`) with `--effort high`. Periodic 0-token housekeeping (`alfred housekeeping [--dry-run]`, executed before `agy_ui_sync`) archives idle `> 7d` Antigravity conversation trees (`preserve_db_mtime=True`), deletes expired `> 90d` trees while sparing active/WAL-hot/env-bound/OAuth-alert (`oauth_alert_session_id` + `oauth_alert_sessions`)/`pinned`/`starred` sessions, and prunes `> 24h` unindexed orphans, expired CLI logs, `agy.<digits>.old` binaries, clean merged git worktrees, and stale Drive read-cache entries. Under `PYTEST_CURRENT_TEST`, `AgySessionManager` enforces sandbox isolation: `resolve_safe_agy_data_dir` redirects host `~/.gemini/antigravity-cli` to `<state_dir>/_pytest_agy_sandbox`, `resolve_agy_binary_path` blocks live host `agy` binary spawns unless a synthetic `runner_fn` override is installed, and `is_live_trace_spawn_allowed` blocks live traces targeting `_pytest_agy_sandbox`.
- **Google Workspace MCP v1 Transport (`workspace_mcp`)**: hybrid Streamable HTTP JSON-RPC 2.0 routing (`auto` | `mcp_preferred` | `rest_only`) to official `*.googleapis.com/mcp/v1` endpoints (`*mcp.googleapis.com` APIs on Google Workspace Standard free tier) with optional dedicated AI-agent OAuth credentials (`alfred auth-google --agent`, `alfred bootstrap-gcp --agent-oauth`), official tool schema alignment (`pageSize` thread-search pagination, `parseaddr` recipient validation with CR/LF rejection, `replyToMessageId` draft threading, and `textContent` Drive revisions), and deterministic REST preservation for 0-token background sync (`history.list`, `changes.list`), raw MIME `sendAs` and `In-Reply-To`/`References` draft threading headers, Drive shortcuts, Calendar `[HOLD]` `extendedProperties`, and Google Forms.
- **Centralized `AuthBrokerService`, Hidden `auth-broker`, `alfred auth-status` & Workspace-Routed Routine Alerts**: `AuthBrokerService` (`acquire_google_oauth_lock` combining reentrant `threading.RLock` + `fcntl.flock` `LOCK_EX` on `alfred_google_oauth.lock`) serializes `GoogleOAuthService` token refreshes and keeps unified single-token credentials synchronized (`AuthCredentialMode.UNIFIED_SINGLE_TOKEN` vs `SEPARATE_AGENT_CLIENT` when `has_distinct_agent_oauth_client()` is true) with cross-token failover and strict secret/filename redaction (`redact_auth_text`). `alfred auth-status [--workspace <slug>] [--probe] [--json]` returns a sanitized `AuthStatusReport`, while `CliController.run` intercepts OAuth exceptions on non-`auth-google` commands (`is_oauth_exception`) to emit a sanitized `AUTH_BROKER_ALERT` JSON stderr payload (`AuthFailureEnvelope`) with calling-workspace context, `audience_url`, and two-step headless PKCE commands (`alfred auth-google --print-url` / `--redirect-url`). The hidden backend **`auth-broker`** subagent (`.agents/agents/auth-broker.md`, `mainAgent: false`) preserves strictly 7 user-visible workspaces and surfaces **Publish App** / **In production** and PKCE remediation directly inside the calling workspace. `OnboardingService.inspect_live_status` reports `oauth_healthy`, `oauth_error`, and client-JSON `gcp_project_id` fallback (`read_client_project_id`) without network calls; and `routine_oauth_alert.py` (`resolve_routine_alert_workspace`) routes unrecoverable background OAuth alerts to the affected workspace (`alfred-inbox` for `inbox_poll`, `alfred-drive` for `drive_watcher` / `drive_delta_sync`, or `alfred-onboard` for multi-domain failures / `instance_drive_backup`), deduplicating `oauth_alert_workspace` / `oauth_alert_sessions` and clearing state on verified recovery.
- **GCP Bootstrap & OAuth 2.1 MCP Bridge**: `alfred bootstrap-gcp` automates multi-architecture `gcloud` setup, `--no-launch-browser` login, project creation, minimal API enablement per `features.*`, and `0600` Desktop OAuth ingestion. The MCP server exposes `/.well-known/*`, `/oauth/{register,authorize,token}` (PKCE `S256`), and `/mcp`.

---

## 4. `alfred-evolve` Governance (`instance` | `upstream-pr` | `local-fork`)

- **Qualification (`evolve-qualifier`)**: classifies each request into `PURE_INSTANCE`, `INSTANCE_WITH_COMMUNITY_OPTION`, `HYBRID_CORE_AND_INSTANCE`, or `CORE_EVOLUTION`.
- **Execution Modes**:
  - `instance`: edits restricted to `instance/`, zero PR, `docs/SPEC.md` unchanged.
  - `upstream-pr`: runs in an isolated `git worktree` via **`tdd-red` -> `tdd-green` -> `doc-maintainer` -> `tdd-verifier`**, enforcing English-only docs/manifests (`check_english_only.py`), synchronizing `docs/SPEC.md` (`sync-spec`), checking `--hybrid --core-complete` standalone completeness, tagging `[BREAKING]` on removals/breaking changes, and publishing PRs against `origin` with automatic GitHub fork fallback.
  - `local-fork`: local commit on `evolve/<id>` without opening an upstream PR.

---

<!-- BEGIN ALFRED_CORE_GENERATED_SPEC -->
## Generated Inventory (`alfred-core` v8.0.0)

### Specialist Workspaces (`core/workspaces/`)
| Workspace | Description |
| :--- | :--- |
| `alfred-calendar` | Generic multi-calendar availability, allowlisted `[HOLD]` scheduling, dated booking confirmations, and strict self-invite exclusion. |
| `alfred-drive` | Non-destructive Google Drive document governance, automatic or gated filing, cross-domain shortcuts, and concise synthesis into `_ALFRED_REFERENTIEL_`. |
| `alfred-evolve` | Isolated git worktree engineering workflow with architectural qualification, 4-stage TDD + doc-maintainer triad, and zero-leak PRs. |
| `alfred-inbox` | Secure 2-speed email triage combining zero-token pre-filtering, SPF/DKIM prompt-injection firewalling, and three exclusive outputs. |
| `alfred-life` | General Family Office Chief of Staff hub for cross-domain decisions, multi-source studies, and the Gemini App MCP bridge. |
| `alfred-onboard` | Interactive onboarding, modular feature flags, automated GCP OAuth2 setup, Drive taxonomy scaffolding, and workspace provisioning. |
| `alfred-tasks` | Google Tasks management with RFC 3339 due dates, contextual notes, and Google People Contacts directory lookup. |

### Feature Flags, GCP APIs & OAuth2 Scopes
| Feature Flag | Default | GCP APIs | OAuth2 Scopes |
| :--- | :---: | :--- | :--- |
| `drive_knowledge_sync` | `true` | `drive.googleapis.com`, `sheets.googleapis.com` | `drive` |
| `inbox_auto_triage` | `true` | `gmail.googleapis.com` | `gmail.modify`, `gmail.compose`, `gmail.settings.basic` |
| `gmail_drafts_and_send` | `true` | `gmail.googleapis.com` | `gmail.modify`, `gmail.compose`, `gmail.settings.basic` |
| `calendar_management` | `true` | `calendar-json.googleapis.com` | `calendar` |
| `tasks_management` | `true` | `tasks.googleapis.com` | `tasks` |
| `contacts_lookup` | `true` | `people.googleapis.com` | `contacts`, `contacts.other.readonly` |
| `google_docs_suite` | `false` | `docs.googleapis.com`, `sheets.googleapis.com`, `slides.googleapis.com`, `forms.googleapis.com` | `documents`, `spreadsheets`, `presentations`, `forms.body`, `forms.responses.readonly` |
| `signature_delegation` | `false` | — | — |
| `mcp_gemini_bridge` | `false` | — | — |
| `drive_watcher` | `false` | `drive.googleapis.com`, `sheets.googleapis.com` | `drive` |

### Clean Architecture Modules (`core/alfred/`)
| Layer | Module | Role |
| :--- | :--- | :--- |
| `domain` | `core/alfred/domain/attachment_models.py` | Pure domain models for Gmail MIME attachments and Gmail-to-Drive transfers. |
| `domain` | `core/alfred/domain/auth_models.py` | Domain models and schemas for centralized Google OAuth2 auth broker operations. |
| `domain` | `core/alfred/domain/calendar_models.py` | Domain models for generic multi-calendar HOLDs, FreeBusy windows, invitations, and PRs. |
| `domain` | `core/alfred/domain/drive_upload_models.py` | Pure domain models for validated local-to-Google-Drive file uploads. |
| `domain` | `core/alfred/domain/drive_watcher_models.py` | Domain models and configuration schemas for Google Drive governance and 2-speed watcher. |
| `domain` | `core/alfred/domain/evolve_models.py` | Domain schemas for V8 evolution qualification, living SPEC snapshots, and breaking reports. |
| `domain` | `core/alfred/domain/extension_protocol.py` | Standardized protocol for user-specific instance/extensions plugins enforced by alfred-evolve. |
| `domain` | `core/alfred/domain/feature_models.py` | Modular feature flags, OAuth2 scope mapping, identity aliases, and model routing schemas. |
| `domain` | `core/alfred/domain/models.py` | Pure domain models and configuration schemas for Alfred V8.0 Chief of Staff. |
| `domain` | `core/alfred/domain/onboarding_models.py` | Domain schemas for Google Cloud SDK inspection and automated GCP OAuth2 bootstrap. |
| `domain` | `core/alfred/domain/routine_models.py` | Domain models for Alfred periodic routines, systemd timers, and workspace status. |
| `domain` | `core/alfred/domain/security_models.py` | Domain models for signature human consent, email sanitization, and specialist delegation. |
| `domain` | `core/alfred/domain/tasks_models.py` | Domain models for Google Tasks (alfred-tasks) and Google People Contacts. |
| `domain` | `core/alfred/domain/workspace_mcp_models.py` | Domain models and strict URL validation for Google Workspace MCP v1 integration. |
| `repositories` | `core/alfred/repositories/json_repository.py` | Atomic POSIX JSON and JSONL persistence repositories using .lock + os.replace. |
| `repositories` | `core/alfred/repositories/state_store.py` | Typed facade over all local atomic state and cache repositories. |
| `services` | `core/alfred/services/agy_archive_store.py` | Native Antigravity .pbtxt annotation writer, SQLite summary sync, and archive store. |
| `services` | `core/alfred/services/agy_daemon_sync.py` | Idle-safe Antigravity remote-control daemon reconciler for CLI-spawned conversations. |
| `services` | `core/alfred/services/agy_housekeeping_helpers.py` | Pure filesystem, SQLite, and git-worktree helpers for AgyHousekeepingService. |
| `services` | `core/alfred/services/agy_housekeeping_service.py` | Deterministic 0-token housekeeping for Antigravity sessions, logs, worktrees, and caches. |
| `services` | `core/alfred/services/agy_session_manager.py` | Antigravity Web UI session manager, model-tiered agy CLI bridge, and title sync. |
| `services` | `core/alfred/services/agy_triage_parser.py` | Pure cognitive triage JSON schema, nonce-spotlighted prompt builder, and CLI JSON parsers. |
| `services` | `core/alfred/services/attachment_extractor.py` | In-memory Gmail MIME traversal, filename sanitization, and secure attachment text extraction. |
| `services` | `core/alfred/services/auth_broker_helpers.py` | Pure JSON credential, token synchronization, and secret redaction helpers for auth broker. |
| `services` | `core/alfred/services/auth_broker_service.py` | Centralized Google OAuth2 auth broker, locking, credential sync, and secret redaction. |
| `services` | `core/alfred/services/calendar_helpers.py` | Pure helper functions for Google Calendar payload building, [HOLD] parsing, and matching. |
| `services` | `core/alfred/services/calendar_service.py` | Google Calendar API v3 + calendarmcp service, [HOLD] lifecycle, and FreeBusy. |
| `services` | `core/alfred/services/contacts_service.py` | Google People API v1 + MCP connector for contact lookup and post-Gate creation. |
| `services` | `core/alfred/services/core_spec_ast.py` | Pure-AST extraction helpers for living specification generation and leak checks. |
| `services` | `core/alfred/services/core_spec_service.py` | AST-driven living specification generator and zero-leak validator for docs/SPEC.md. |
| `services` | `core/alfred/services/delegation_service.py` | Cross-project specialist delegation service with model routing and inbox-to-evolve firewall. |
| `services` | `core/alfred/services/drive_extract_helpers.py` | Pure Google Drive metadata normalization, delta merging, and text extraction helpers. |
| `services` | `core/alfred/services/drive_governance_service.py` | Non-destructive Google Drive governance service with protected ID and anti-loop guards. |
| `services` | `core/alfred/services/drive_security_sanitizer.py` | Anti-prompt-injection sanitizer, nonce spotlighting, and silent op validator for Drive. |
| `services` | `core/alfred/services/drive_service.py` | Google Drive v3 + drivemcp connector, First-Run scaffolder (init-drive), & 0-OCR reader. |
| `services` | `core/alfred/services/drive_speed1_filter.py` | Speed-1 zero-token Google Drive delta index updater and eligibility filter. |
| `services` | `core/alfred/services/drive_upload_service.py` | Service for validated local-to-Google-Drive file uploads with anti-loop tracking. |
| `services` | `core/alfred/services/drive_watcher_helpers.py` | Cognitive prompt/schema helpers and Markdown plan/trace renderers for DriveWatcherService. |
| `services` | `core/alfred/services/drive_watcher_service.py` | 2-speed Google Drive watcher service with 0-token pre-filters, coalescing, and anti-loop. |
| `services` | `core/alfred/services/email_security_service.py` | Four-layer anti-prompt-injection sanitizer, nonce spotlighting, and inbox firewall. |
| `services` | `core/alfred/services/english_policy_helpers.py` | Low-level text normalization, French pattern matching, and repo file collection helpers. |
| `services` | `core/alfred/services/english_policy_service.py` | Deterministic English-only repository policy checker with bilingual runtime allowlist. |
| `services` | `core/alfred/services/evolve_gate_runner.py` | Deterministic leak, AST architecture, ruff, mypy, pytest, and SPEC gate runners. |
| `services` | `core/alfred/services/evolve_governance_service.py` | Governance, qualification, isolation, and breaking-change detection for alfred-evolve. |
| `services` | `core/alfred/services/evolve_worktree_service.py` | alfred-evolve isolated git worktree TDD runner, governance gate, and Mono-Repo PR builder. |
| `services` | `core/alfred/services/extension_loader.py` | Dynamic loader, validator, and Drive backup helper for instance/extensions plugins. |
| `services` | `core/alfred/services/gcp_bootstrap_service.py` | Automated Google Cloud SDK bootstrap, project/API enablement, and OAuth2 onboarding. |
| `services` | `core/alfred/services/gcp_sdk_helpers.py` | Pure validation and archive extraction helpers for Google Cloud SDK bootstrap. |
| `services` | `core/alfred/services/gh_pr_publisher.py` | GitHub Pull Request publisher with automatic fork fallback on origin push 403. |
| `services` | `core/alfred/services/gmail_draft_composer_service.py` | Service composing Gmail drafts with in-memory Google Drive attachments and vault guards. |
| `services` | `core/alfred/services/gmail_drive_bridge_service.py` | Service bridge connecting Gmail MIME attachments, EmailSanitizer, and Google Drive. |
| `services` | `core/alfred/services/gmail_mime_helpers.py` | Pure MIME parsing, base64url decoding, and RFC 2822 encoding helpers for Gmail. |
| `services` | `core/alfred/services/gmail_service.py` | Gmail API v1 + Workspace MCP connector for history polling, drafts, and labels. |
| `services` | `core/alfred/services/google_auth.py` | Google Workspace OAuth2 credential loader, auto-refresher, and interactive bootstrap. |
| `services` | `core/alfred/services/google_workspace_suite.py` | Opt-in Google Workspace Suite connectors (Docs, Sheets, Slides, Forms) + MCP v1. |
| `services` | `core/alfred/services/inbox_booking_detector.py` | Generic FR/EN dated booking confirmation and automated correspondent detectors. |
| `services` | `core/alfred/services/inbox_calendar_bridge.py` | Bridge between alfred-inbox email triage, 2-speed Gate plans, and alfred-calendar. |
| `services` | `core/alfred/services/inbox_draft_materializer.py` | Materialization helpers for v1 Gmail auto-drafts, Drive candidates, and Cc filtering. |
| `services` | `core/alfred/services/inbox_eligibility.py` | Deterministic 0-token pre-filtering and thread coalescence for alfred-inbox. |
| `services` | `core/alfred/services/inbox_plan_renderer.py` | Markdown Gate plan and silent-trace renderers for alfred-inbox triage outputs. |
| `services` | `core/alfred/services/inbox_triage_service.py` | alfred-inbox 2-speed routine with 0-token pre-filters, sanitizer, and calendar bridge. |
| `services` | `core/alfred/services/knowledge_service.py` | 3-Tier Progressive Knowledge loader (YAML Frontmatter -> Reference .md -> Drive backup). |
| `services` | `core/alfred/services/local_upload_guard.py` | Local filesystem security guard, symlink/TOCTOU protection, and MIME inference. |
| `services` | `core/alfred/services/mcp_bridge_service.py` | OAuth 2.1 PKCE + Streamable HTTP /mcp bridge service for Gemini App integration. |
| `services` | `core/alfred/services/mcp_oauth_helper.py` | OAuth 2.1 PKCE S256, PBKDF2 PIN storage, and tool schemas for McpBridgeService. |
| `services` | `core/alfred/services/onboarding_service.py` | Family Office onboarding inspection, 1-click GCP OAuth guide, and non-destructive settings. |
| `services` | `core/alfred/services/png_stamp_decoder.py` | Pure-Python hardened PNG stamp decoder and optional white-background knockout helper. |
| `services` | `core/alfred/services/png_stamp_pdf.py` | In-memory PDF /Image XObject + /SMask stamp builder for decoded PNG signatures. |
| `services` | `core/alfred/services/prompt_loader.py` | Markdown prompt template loader with instance override and safe placeholder rendering. |
| `services` | `core/alfred/services/routine_oauth_alert.py` | Google OAuth2 routine failure detection, workspace Gate alerts, and auto-recovery. |
| `services` | `core/alfred/services/routine_service.py` | Unified V8 periodic routine runner and systemd --user timer installer (0-token idle). |
| `services` | `core/alfred/services/signature_vault_service.py` | Handwritten signature vault with SHA-256 pinning, one-shot tickets, and human consent. |
| `services` | `core/alfred/services/specialist_trace_service.py` | Cross-workspace specialist trace surfacing, sandbox guard, and deduplication. |
| `services` | `core/alfred/services/systemd_unit_renderer.py` | Render systemd --user service/timer units and compute stale unit pruning targets. |
| `services` | `core/alfred/services/tasks_service.py` | Google Tasks v1 + tasksmcp connector supporting tasklists, subtasks, and due dates. |
| `services` | `core/alfred/services/workspace_mcp_adapters.py` | Unified re-export facade for Google Workspace MCP v1 surface adapters. |
| `services` | `core/alfred/services/workspace_mcp_client.py` | Streamable HTTP JSON-RPC 2.0 client for official Google Workspace MCP v1 endpoints. |
| `services` | `core/alfred/services/workspace_mcp_mail_drive_adapters.py` | Typed Gmail and Google Drive adapters for official Google Workspace MCP v1 tools. |
| `services` | `core/alfred/services/workspace_mcp_suite_adapters.py` | Typed Calendar, Tasks, Contacts, Docs, & Sheets adapters for Google Workspace MCP v1. |
| `services` | `core/alfred/services/workspace_service.py` | Provision and verify the 7 distinct Antigravity specialist projects for Alfred V8.0. |
| `controllers` | `core/alfred/controllers/app_factory.py` | Dependency injection factory wiring Alfred V8.0 repositories, services, and CLI controller. |
| `controllers` | `core/alfred/controllers/attachment_cli.py` | CLI subcommand registration and handlers for Gmail MIME attachments, Drive transfer, & drafts. |
| `controllers` | `core/alfred/controllers/auth_cli.py` | CLI subcommand registration and handlers for Google OAuth2 auth and broker diagnostics. |
| `controllers` | `core/alfred/controllers/calendar_cli.py` | CLI subcommand registration and handlers for alfred-calendar [HOLD]s, FreeBusy, and events. |
| `controllers` | `core/alfred/controllers/cli_controller.py` | Command-line controller exposing Alfred V8.0 Family Office Chief of Staff workflows. |
| `controllers` | `core/alfred/controllers/drive_cli.py` | CLI subcommands for non-destructive Google Drive governance and 2-speed watcher. |
| `controllers` | `core/alfred/controllers/evolve_cli.py` | CLI subcommand registration and handlers for alfred evolve and sync-spec. |
| `controllers` | `core/alfred/controllers/gcp_cli.py` | CLI subcommand registration and handler for automated Google Cloud SDK & OAuth bootstrap. |
| `controllers` | `core/alfred/controllers/onboarding_cli.py` | CLI subcommands for Family Office onboarding, delegation, signature vault, and MCP bridge. |
| `controllers` | `core/alfred/controllers/routine_cli.py` | CLI subcommand registration and handlers for periodic routines and Gmail actions. |
| `controllers` | `core/alfred/controllers/tasks_cli.py` | CLI subcommand registration and dispatcher for Google Tasks, Contacts, and Workspace Suite. |
| `main` | `core/alfred/main.py` | Alfred V8.0 Family Office CLI entrypoint and dependency injection bootstrap (< 80 lines). |

### CLI Commands (`alfred <subcommand>`)
| Command | Options | Source |
| :--- | :--- | :--- |
| `append-sheet` | `--spreadsheet-id`, `--range`, `--value`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/tasks_cli.py` |
| `apply-onboarding` | `--enable-all`, `--enable`, `--disable`, `--default-send-as`, `--send-as-name`, `--calendar-organizer`, `--never-invite`, `--mcp-host`, `--mcp-port`, `--mcp-public-url`, `--workspace-mcp-mode` | `core/alfred/controllers/onboarding_cli.py` |
| `apply-signature` | `--request-id`, `--workspace`, `--transcript` | `core/alfred/controllers/onboarding_cli.py` |
| `archive-email` | `--thread-id`, `--message-id`, `--unstar`, `--keep-unread` | `core/alfred/controllers/routine_cli.py` |
| `auth-google` | `--port`, `--no-browser`, `--print-url`, `--redirect-url`, `--agent` | `core/alfred/controllers/auth_cli.py` |
| `auth-status` | `--workspace`, `--probe`, `--json` | `core/alfred/controllers/auth_cli.py` |
| `backfill-inbox-archives` | — | `core/alfred/controllers/routine_cli.py` |
| `bootstrap-gcp` | `--project-id`, `--project-name`, `--non-interactive`, `--no-install-gcloud`, `--skip-oauth-token`, `--finish-setup`, `--open-browser`, `--agent-oauth` | `core/alfred/controllers/gcp_cli.py` |
| `complete-task` | `--task-id`, `--tasklist`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/tasks_cli.py` |
| `confirm-event` | `--calendar`, `--summary`, `--from`, `--to`, `--attendee`, `--send-invites`, `--no-send-invites`, `--hold-event-id`, `--thread-id`, `--no-release-holds`, `--location`, `--description`, `--archive-trace`, `--no-archive-trace`, `--keep-in-inbox` | `core/alfred/controllers/calendar_cli.py` |
| `create-contact` | `--given-name`, `--family-name`, `--email`, `--phone`, `--organization`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/tasks_cli.py` |
| `create-doc` | `--title`, `--text`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/tasks_cli.py` |
| `create-draft` | `--to`, `--cc`, `--subject`, `--body`, `--thread-id`, `--drive-file-id`, `--attachment-name` | `core/alfred/controllers/attachment_cli.py` |
| `create-drive-folder` | `--name`, `--parent-id` | `core/alfred/controllers/drive_cli.py` |
| `create-drive-shortcut` | `--target-id`, `--parent-id`, `--name` | `core/alfred/controllers/drive_cli.py` |
| `create-event` | `--calendar`, `--summary`, `--from`, `--to`, `--hold`, `--attendee`, `--rrule`, `--no-send-invites`, `--location`, `--description`, `--thread-id`, `--message-id`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/calendar_cli.py` |
| `create-task` | `--title`, `--notes`, `--due`, `--tasklist`, `--parent`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/tasks_cli.py` |
| `delegate` | `--to`, `--title`, `--brief`, `--mode`, `--parent-session`, `--source-workspace`, `--source-message-id` | `core/alfred/controllers/onboarding_cli.py` |
| `delete-event` | `--calendar`, `--event-id`, `--notify`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/calendar_cli.py` |
| `delete-task` | `--task-id`, `--tasklist`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/tasks_cli.py` |
| `discover-drive` | `--json` | `core/alfred/controllers/onboarding_cli.py` |
| `evolve` | `--id`, `--title`, `--description`, `--execute`, `--spawn-agy`, `--worktree`, `--mode`, `--breaking`, `--draft`, `--hybrid`, `--core-complete` | `core/alfred/controllers/evolve_cli.py` |
| `get-contact` | `--resource-name` | `core/alfred/controllers/tasks_cli.py` |
| `hold-allowlist` | `--list`, `--add`, `--remove`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/calendar_cli.py` |
| `housekeeping` | `--dry-run` | `core/alfred/controllers/routine_cli.py` |
| `init-drive` | `--execute` | `core/alfred/controllers/cli_controller.py` |
| `init-workspaces` | `--prune-legacy` | `core/alfred/controllers/cli_controller.py` |
| `install-routines` | `--systemd-dir`, `--no-enable` | `core/alfred/controllers/routine_cli.py` |
| `list-attachments` | `--message-id` | `core/alfred/controllers/attachment_cli.py` |
| `list-calendars` | `--refresh` | `core/alfred/controllers/calendar_cli.py` |
| `list-events` | `--calendar`, `--from`, `--to` | `core/alfred/controllers/calendar_cli.py` |
| `list-identities` | `--json` | `core/alfred/controllers/onboarding_cli.py` |
| `list-tasklists` | `--max-results` | `core/alfred/controllers/tasks_cli.py` |
| `list-tasks` | `--tasklist`, `--include-completed`, `--max-results` | `core/alfred/controllers/tasks_cli.py` |
| `load-knowledge` | `--doc` | `core/alfred/controllers/cli_controller.py` |
| `move-drive` | `--file-id`, `--target-parent-id`, `--parent-id` | `core/alfred/controllers/drive_cli.py` |
| `oauth-guide` | — | `core/alfred/controllers/onboarding_cli.py` |
| `poll-inbox` | `--spawn-agy`, `--cognitive-agy` | `core/alfred/controllers/cli_controller.py` |
| `prepare-signature` | `--pdf`, `--reason`, `--workspace`, `--page`, `--x`, `--y`, `--width`, `--height` | `core/alfred/controllers/onboarding_cli.py` |
| `query-freebusy` | `--from`, `--to`, `--calendar` | `core/alfred/controllers/calendar_cli.py` |
| `read-attachment` | `--message-id`, `--filename`, `--attachment`, `--index`, `--attachment-id`, `--max-chars` | `core/alfred/controllers/attachment_cli.py` |
| `read-drive` | `--file-id` | `core/alfred/controllers/cli_controller.py` |
| `read-sheet` | `--spreadsheet-id`, `--range` | `core/alfred/controllers/tasks_cli.py` |
| `read-thread` | `--thread-id` | `core/alfred/controllers/routine_cli.py` |
| `rename-drive` | `--file-id`, `--name` | `core/alfred/controllers/drive_cli.py` |
| `repair-session-titles` | — | `core/alfred/controllers/onboarding_cli.py` |
| `run-routines` | `--only`, `--today` | `core/alfred/controllers/routine_cli.py` |
| `save-attachment-to-drive` | `--message-id`, `--parent-id`, `--folder-id`, `--filename`, `--attachment`, `--index`, `--attachment-id`, `--name`, `--rename`, `--overwrite` | `core/alfred/controllers/attachment_cli.py` |
| `scan-knowledge` | `--query` | `core/alfred/controllers/cli_controller.py` |
| `search-contacts` | `--query`, `--page-size`, `--no-other-contacts` | `core/alfred/controllers/tasks_cli.py` |
| `search-drive` | `--query` | `core/alfred/controllers/cli_controller.py` |
| `search-gmail` | `--query`, `--max-results` | `core/alfred/controllers/routine_cli.py` |
| `send-draft` | `--draft-id`, `--thread-id`, `--to`, `--subject`, `--body`, `--keep-in-inbox`, `--unstar` | `core/alfred/controllers/cli_controller.py` |
| `serve-mcp` | `--host`, `--port` | `core/alfred/controllers/onboarding_cli.py` |
| `setup-mcp` | `--pin` | `core/alfred/controllers/onboarding_cli.py` |
| `status-onboarding` | `--json` | `core/alfred/controllers/onboarding_cli.py` |
| `status-routines` | `--systemd-dir` | `core/alfred/controllers/routine_cli.py` |
| `sync-agy-ui` | `--force`, `--wait-idle`, `--timeout`, `--poll-interval` | `core/alfred/controllers/routine_cli.py` |
| `sync-drive` | — | `core/alfred/controllers/cli_controller.py` |
| `sync-spec` | `--check`, `--repo-root` | `core/alfred/controllers/evolve_cli.py` |
| `update-event` | `--calendar`, `--event-id`, `--summary`, `--from`, `--to`, `--location`, `--description`, `--attendee`, `--rrule`, `--no-send-invites`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/calendar_cli.py` |
| `update-task` | `--task-id`, `--title`, `--notes`, `--due`, `--status`, `--tasklist`, `--archive-trace`, `--no-archive-trace` | `core/alfred/controllers/tasks_cli.py` |
| `upload-drive` | `--file`, `--parent-id`, `--folder-id`, `--name`, `--rename`, `--overwrite` | `core/alfred/controllers/drive_cli.py` |
| `upsert-knowledge` | `--file`, `--id`, `--title`, `--domain`, `--summary`, `--body-file`, `--keyword`, `--drive-source-id` | `core/alfred/controllers/cli_controller.py` |
| `watch-drive` | `--spawn-agy`, `--cognitive-agy` | `core/alfred/controllers/drive_cli.py` |
<!-- END ALFRED_CORE_GENERATED_SPEC -->
