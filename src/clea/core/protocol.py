"""Typed WebSocket protocol shared between the core daemon and surfaces.

This module is the single source of truth for every message on the wire. TypeScript
types for the desktop UI are generated from these models (``scripts/gen_ts_types.py``).

It intentionally has zero dependencies on core internals so that CLI, voice, and
desktop UI surfaces can import it without coupling to the daemon.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

RiskTier = Literal["read_only", "reversible", "destructive"]
ApprovalDecision = Literal["allow", "deny"]
ApprovalReason = Literal["user", "timeout"]
TaskKind = Literal["chat_turn", "background_task", "scheduled", "agent_run"]
TaskState = Literal["queued", "running", "succeeded", "failed", "cancelled"]
VoiceState = Literal["idle", "listening", "thinking", "speaking", "reconnecting", "error"]
CallState = Literal["idle", "connecting", "active", "ending"]
TranscriptRole = Literal["user", "assistant"]
ChatSource = Literal["chat", "harness_commander"]
ScreenCaptureTarget = Literal["active_window", "full_screen"]
VoiceTrigger = Literal["manual", "wake_word", "hotkey", "ui"]
UiView = Literal["chat", "harness", "voice", "activity", "memory", "settings"]
HarnessInteractionMode = Literal["plan", "execute"]
HarnessPermissionMode = Literal[
    "supervised",
    "auto_workspace_edits",
    "auto_safe",
    "full_access",
]
HarnessModelRoute = Literal["auto", "local_only", "cloud"]
HarnessAdapterId = Literal[
    "clea_local",
    "antigravity",
    "antigravity_ssh",
    "claude_code",
    "codex",
    "gemini_cli",
    "opencode",
]
HarnessRunStatus = Literal[
    "queued",
    "running",
    "awaiting_approval",
    "awaiting_plan",
    "paused",
    "succeeded",
    "failed",
    "cancelled",
]
HarnessApprovalScope = Literal["once", "session_workspace"]
HarnessCommandStream = Literal["stdout", "stderr"]
HarnessGoalMode = Literal["auto", "text_only", "workspace_mutation", "desktop_action"]
HarnessEffortLevel = Literal["none", "low", "medium", "high", "xhigh", "max"]
HarnessItemKind = Literal[
    "user_goal",
    "plan",
    "reasoning",
    "tool_call",
    "browser_action",
    "uia_action",
    "visual_ground",
    "verification",
    "approval",
    "command",
    "file_diff",
    "checkpoint",
    "compaction",
    "steering",
    "summary",
]
FactCategory = Literal[
    "preference",
    "environment",
    "project",
    "workflow",
    "identity",
    "constraint",
]
FactStatus = Literal["active", "superseded", "deleted"]
FactOperation = Literal["add", "update", "delete", "noop"]
MediaVolumeAction = Literal[
    "mute",
    "unmute",
    "toggle_mute",
    "volume_up",
    "volume_down",
    "set_volume",
    "play_pause",
    "next_track",
    "previous_track",
]
VerificationScope = Literal[
    "dispatch_only",
    "window_focus",
    "window_layout",
    "media_session",
    "ui_element_delta",
    "in_app_view",
    "browser_dom",
    "mcp",
    "text_response",
]


def new_id() -> str:
    """Generate a unique identifier for protocol requests and sessions."""
    return uuid4().hex


class _Model(BaseModel):
    """Strict base: unknown fields are rejected so client and daemon cannot silently drift."""

    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- requests


class _EmptyParams(_Model):
    pass


class ChatImageAttachment(_Model):
    data_base64: str
    mime_type: str = "image/png"
    name: str | None = None
    width: int | None = None
    height: int | None = None


class ChatSendParams(_Model):
    text: str = ""
    image: ChatImageAttachment | None = None
    source: ChatSource = "chat"
    active_workspace_path: str | None = None


class ChatFocusParams(_Model):
    session_id: str | None = None
    clear: bool = False


class ApprovalRespondParams(_Model):
    approval_id: str
    decision: ApprovalDecision


class DailyParams(_Model):
    date: str = Field(description="ISO date, YYYY-MM-DD")


class ConversationGetParams(_Model):
    session_id: str
    date: str = Field(default="", description="ISO date, YYYY-MM-DD")


class ConversationResumeParams(_Model):
    session_id: str


class ConversationRenameParams(_Model):
    session_id: str
    title: str


class ConversationPinParams(_Model):
    session_id: str
    pinned: bool


class ConversationExportParams(_Model):
    session_id: str


class ConversationDeleteParams(_Model):
    session_id: str
    delete_episodes: bool = False


class ConversationDeleteAllParams(_Model):
    confirmation: str


class ConversationUndoDeleteParams(_Model):
    session_id: str | None = None


class VoiceStartCallParams(_Model):
    trigger: VoiceTrigger = "manual"


class VoiceEndCallParams(_Model):
    call_id: str | None = None
    reason: str | None = None
    transcript: list[dict[str, Any]] | None = None


class VoiceDelegateTaskParams(_Model):
    description: str
    call_id: str | None = None
    tool_call_id: str | None = None


class VoiceHistoryParams(_Model):
    limit: int = Field(default=100, ge=1, le=500)


class VoiceListConversationsParams(_Model):
    limit: int = Field(default=10, ge=1, le=100)


class VoiceSearchConversationsParams(_Model):
    query: str
    limit: int = Field(default=8, ge=1, le=50)


class VoiceReadConversationParams(_Model):
    conversation_id: str
    max_turns: int = Field(default=40, ge=1, le=500)


class VoiceSearchMemoryParams(_Model):
    query: str
    limit: int = Field(default=10, ge=1, le=50)


class VoicePostToActiveChatParams(_Model):
    content: str
    label: str | None = None


class UiNavigateParams(_Model):
    view: UiView = "chat"
    conversation_id: str | None = None
    open_command_palette: bool = False


class ChatCreateAndOpenParams(_Model):
    title: str
    content: str = ""
    open_in_ui: bool = True


class ChatSendFromVoiceParams(_Model):
    prompt: str
    conversation_id: str | None = None
    title: str | None = None


class ChatRenameParams(_Model):
    conversation_id: str
    new_title: str


class ChatDeleteParams(_Model):
    conversation_id: str
    confirmed: bool = False
    delete_episodes: bool = False


class MemoryAddFactParams(_Model):
    fact: str
    category: str | None = None


class MemoryDeleteFactParams(_Model):
    query_or_id: str


class MemorySearchEpisodicParams(_Model):
    query: str
    limit: int = Field(default=5, ge=1, le=50)
    surface: Literal["chat", "voice"] | None = None


class MemoryManageFactParams(_Model):
    action: Literal["add", "update", "delete"]
    fact_text: str | None = None
    category: str | None = None
    fact_key: str | None = None
    fact_id: str | None = None
    query: str | None = None
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    source_surface: Literal["chat", "voice"] = "chat"
    source_session_id: str = ""


class MemoryListFactsParams(_Model):
    status: FactStatus | None = "active"
    category: str | None = None
    limit: int = Field(default=25, ge=1, le=200)


class ActivityListParams(_Model):
    limit: int = Field(default=10, ge=1, le=100)


class ActivityCancelParams(_Model):
    task_id: str


class OsOpenOrFocusAppParams(_Model):
    app_name: str
    target_path: str | None = None


class OsControlMediaVolumeParams(_Model):
    action: MediaVolumeAction
    level: int | None = Field(default=None, ge=0, le=100)


class OsReadClipboardParams(_Model):
    max_chars: int = Field(default=8000, ge=1, le=100_000)
    include_history: bool = False
    max_items: int = Field(default=10, ge=1, le=100)
    include_image_bytes: bool = False


class OsSelectClipboardItemParams(_Model):
    index: int = Field(
        ge=0, description="Zero-based index of the clipboard history item to restore"
    )


class OsOpenUrlParams(_Model):
    url: str = Field(description="URL to open (http or https)")
    browser: str | None = Field(default=None, description="Optional browser executable or name")
    prefer_browser: bool = Field(
        default=False,
        description="Set true only when the user explicitly requests opening in a web browser",
    )
    user_request: str | None = Field(
        default=None,
        description="Optional user request text for explicit-browser detection",
    )


class OsControlSystemParams(_Model):
    action: str = Field(description="System control action (brightness, window, lock, settings)")
    level: int | None = Field(
        default=None, ge=0, le=100, description="Display brightness level (0-100)"
    )
    step: int | None = Field(default=None, description="Display brightness relative step")
    window_action: str | None = Field(
        default=None,
        description="Window action: minimize, maximize, restore, close, snap_left, snap_right",
    )
    window_title: str | None = Field(default=None, description="Window title or substring")
    title: str | None = Field(
        default=None, description="Window title or substring (alias for window_title)"
    )
    title_query: str | None = Field(default=None, description="Window title or app substring alias")
    hwnd: int | None = Field(default=None, description="Window handle (HWND)")
    app_name: str | None = Field(default=None, description="Application name for window action")
    page: str | None = Field(
        default=None, description="Windows Settings sub-page (e.g. 'display', 'sound')"
    )
    uri: str | None = Field(default=None, description="Direct ms-settings: URI")


class OsWriteClipboardParams(_Model):
    text: str


class OsTransformClipboardParams(_Model):
    action: Literal[
        "format_json",
        "minify_json",
        "clean_text",
        "unwrap_text",
        "strip_tracking_urls",
    ]
    update_clipboard: bool = True


class OsSaveClipboardToFileParams(_Model):
    filename: str | None = None
    directory: Literal["desktop", "documents"] = "desktop"


class OsOpenPathOrUrlParams(_Model):
    target: str | None = None
    use_clipboard: bool = False


class OsInspectScreenParams(_Model):
    target: str = "auto"
    question: str = ""
    include_image: bool = True


GuiActionType = Literal[
    "click_at",
    "double_click",
    "right_click",
    "move",
    "type_text",
    "press_keys",
    "scroll",
    "wait",
    "navigate_back",
    "navigate_forward",
    "click",
    "type",
    "press",
]
GuiClickButton = Literal["left", "right", "double"]
GuiCoordSpace = Literal["normalized_1000", "image", "screen"]


class OsInspectUiElementsParams(_Model):
    app_name: str | None = None
    max_elements: int = 60


class OsClickUiElementParams(_Model):
    name: str
    control_type: str | None = None
    app_name: str | None = None


class OsGuiActionParams(_Model):
    action: GuiActionType
    x: int | float | None = None
    y: int | float | None = None
    text: str | None = None
    keys: list[str] | None = None
    clicks: int = 1
    button: GuiClickButton = "left"
    delta: int = 0
    seconds: float = 1.0
    coord_space: GuiCoordSpace | None = None
    image_width: int | None = None
    image_height: int | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    virtual_left: int | None = None
    virtual_top: int | None = None
    dpi_scale: float | None = None
    ref: str | None = None
    key: str | None = None
    app_name: str | None = Field(
        default=None,
        description=(
            "Optional target application or window title for focus precondition enforcement."
        ),
    )
    expected_hwnd: int | None = Field(
        default=None,
        description="Optional explicit target HWND for focus precondition enforcement.",
    )
    capture_id: str | None = Field(
        default=None,
        description="Optional screen capture ID used to validate coordinate freshness.",
    )
    capture_bounds: list[int] | None = Field(
        default=None,
        description="Optional physical DWM capture bounds [left, top, right, bottom].",
    )


UiActAction = Literal["click", "set_value", "type", "clear", "double_click", "right_click", "press"]
VisualGroundAction = Literal["locate", "click", "double_click", "right_click"]
UiBatchOp = Literal[
    "act",
    "ui_act",
    "press_keys",
    "scroll",
    "wait",
    "wait_ms",
    "click_at",
    "focus",
    "gui_action",
    "open_url",
]
AccessibilityCoverage = Literal["chrome_only", "sparse", "rich"]


class OsUiSnapshotParams(_Model):
    app_name: str | None = None
    max_elements: int = 60
    interactive_only: bool = False
    include_ocr: bool | None = None


class OsLocateVisualTargetParams(_Model):
    target_description: str = Field(min_length=1, max_length=500)
    app_name: str | None = None
    action: VisualGroundAction = "locate"
    include_som_overlay: bool = True


class OsUiActParams(_Model):
    ref: str
    action: UiActAction
    value: str | None = None
    interval_ms: int = 12
    refresh_snapshot: bool = False


class UiBatchStep(_Model):
    op: UiBatchOp
    ref: str | None = None
    action: str | None = None
    gui_action: GuiActionType | None = None
    value: str | None = None
    text: str | None = None
    key: str | None = None
    keys: list[str] | None = None
    delta: int | None = None
    seconds: float | None = None
    ms: int | float | None = None
    app_name: str | None = None
    target_path: str | None = None
    url: str | None = None
    browser: str | None = None
    prefer_browser: bool | None = None
    x: int | float | None = None
    y: int | float | None = None
    coord_space: GuiCoordSpace | None = None
    image_width: int | None = None
    image_height: int | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    virtual_left: int | None = None
    virtual_top: int | None = None
    dpi_scale: float | None = None
    clicks: int | None = None
    button: GuiClickButton | None = None
    interval_ms: int | None = None
    label: str | None = None


class OsUiBatchParams(_Model):
    steps: list[UiBatchStep] = Field(default_factory=list)
    stop_on_error: bool = True
    stop_on_window_change: bool = True


class OsCancelInflightParams(_Model):
    reason: str = Field(default="user_cancelled", max_length=200)


class TaskRunParams(_Model):
    goal: str = Field(min_length=1, max_length=4000)
    task_id: str | None = None
    call_id: str | None = None
    max_steps: int = Field(default=35, ge=1, le=200)


class TaskSteerParams(_Model):
    task_id: str = Field(min_length=1, max_length=128)
    instruction: str = Field(min_length=1, max_length=2000)


class TaskCancelParams(_Model):
    task_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="user_cancelled", max_length=200)


class WorkspaceGitInspectParams(_Model):
    repo_path: str | None = None
    include_diff: bool = False
    diff_stat_only: bool = True


class HarnessAttachment(_Model):
    name: str = Field(min_length=1, max_length=500)
    path: str | None = None
    mime_type: str = "text/plain"
    size_bytes: int = Field(default=0, ge=0)
    content_preview: str | None = Field(default=None, max_length=16000)


class HarnessProject(_Model):
    project_id: str
    name: str
    path: str
    last_opened_at: str = ""
    created_at: str = ""


class HarnessSshHost(_Model):
    alias: str = Field(min_length=1, max_length=256)
    hostname: str | None = None
    user: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)


class HarnessAdapterInfo(_Model):
    adapter: HarnessAdapterId
    label: str
    command: str
    available: bool
    version: str | None = None
    description: str = ""
    ssh_hosts: list[HarnessSshHost] = Field(default_factory=list)


class HarnessTokenBudget(_Model):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cloud_tokens: int = Field(default=0, ge=0)
    last_hop_input_tokens: int = Field(default=0, ge=0)
    last_hop_output_tokens: int = Field(default=0, ge=0)
    local_ceiling_tokens: int = Field(default=12_288, ge=1)
    local_context_window: int = Field(default=16_384, ge=1)


class HarnessRunSummary(_Model):
    run_id: str
    title: str
    status: HarnessRunStatus = "running"
    adapter: HarnessAdapterId = "clea_local"
    active_model: str | None = None
    effort: HarnessEffortLevel | None = None
    goal_mode: HarnessGoalMode = "auto"
    cli_session_id: str | None = None
    attachments: list[HarnessAttachment] = Field(default_factory=list)
    interaction_mode: HarnessInteractionMode = "execute"
    permission_mode: HarnessPermissionMode = "supervised"
    model_route: HarnessModelRoute = "auto"
    provider_route: str = "local"
    workspace_path: str | None = None
    branch_name: str | None = None
    source_chat_session_id: str | None = None
    goal: str = ""
    steps_taken: int = Field(default=0, ge=0)
    max_steps: int = Field(default=35, ge=0)
    goal_verified: bool | None = None
    verification_scope: VerificationScope = "dispatch_only"
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cloud_tokens: int = Field(default=0, ge=0)
    last_hop_input_tokens: int = Field(default=0, ge=0)
    last_hop_output_tokens: int = Field(default=0, ge=0)
    latest_seq: int = Field(default=0, ge=0)
    summary: str = ""
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""
    finished_at: str | None = None


class HarnessTimelineItem(_Model):
    item_id: str
    kind: HarnessItemKind
    seq: int = Field(default=0, ge=0)
    status: str = "completed"
    title: str = ""
    text: str = ""
    tool: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    tier: str | None = None
    goal_verified: bool | None = None
    verification_scope: VerificationScope | None = None
    duration_ms: int | None = Field(default=None, ge=0)
    approval_id: str | None = None
    risk_level: RiskTier | None = None
    decision: ApprovalDecision | None = None
    scope: HarnessApprovalScope | None = None
    created_at: str = ""
    updated_at: str = ""


class HarnessShellSnapshotParams(_Model):
    limit: int = Field(default=50, ge=1, le=200)


class HarnessRunSnapshotParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    limit: int = Field(default=80, ge=1, le=500)


class HarnessRunHistoryPageParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    before_seq: int = Field(ge=0)
    limit: int = Field(default=50, ge=1, le=200)


class HarnessRunCreateParams(_Model):
    goal: str = Field(min_length=1, max_length=4000)
    title: str | None = Field(default=None, max_length=200)
    workspace_path: str | None = None
    adapter: HarnessAdapterId | None = None
    effort: HarnessEffortLevel | None = None
    model: str | None = Field(default=None, max_length=128)
    json_schema: dict[str, Any] | str | None = None
    goal_mode: HarnessGoalMode = "auto"
    attachments: list[HarnessAttachment] = Field(default_factory=list)
    interaction_mode: HarnessInteractionMode = "execute"
    permission_mode: HarnessPermissionMode = "supervised"
    model_route: HarnessModelRoute = "auto"
    source_chat_session_id: str | None = None
    max_steps: int | None = Field(default=None, ge=0, le=200)
    run_id: str | None = Field(default=None, max_length=128)
    ssh_host: str | None = Field(default=None, max_length=256)
    remote_path: str | None = Field(default=None, max_length=2000)


class HarnessRunSteerParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    instruction: str = Field(min_length=1, max_length=2000)
    attachments: list[HarnessAttachment] = Field(default_factory=list)


class HarnessRunCancelParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="user_cancelled", max_length=200)


class HarnessRunDeleteParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)


class HarnessRunsClearParams(_Model):
    include_active: bool = False


class HarnessRunSetModeParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    interaction_mode: HarnessInteractionMode | None = None
    permission_mode: HarnessPermissionMode | None = None
    model_route: HarnessModelRoute | None = None


class HarnessCheckpointItem(_Model):
    checkpoint_id: str
    run_id: str
    turn_index: int = Field(default=0, ge=0)
    from_ref: str
    to_ref: str
    diff_stat: str = ""
    changed_files: list[str] = Field(default_factory=list)
    created_at: str = ""


class HarnessCheckpointDiffParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    checkpoint_id: str | None = Field(default=None, max_length=128)
    max_lines: int = Field(default=4000, ge=1, le=20000)


class HarnessCheckpointRollbackParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    checkpoint_id: str = Field(min_length=1, max_length=128)
    confirm: bool = False
    expected_current_ref: str | None = Field(default=None, max_length=200)


class HarnessRunApproveParams(_Model):
    run_id: str = Field(min_length=1, max_length=128)
    approval_id: str = Field(min_length=1, max_length=128)
    decision: ApprovalDecision
    scope: HarnessApprovalScope = "once"


class HarnessProjectAddParams(_Model):
    path: str = Field(min_length=1, max_length=2000)
    name: str | None = Field(default=None, max_length=200)


class HarnessProjectRemoveParams(_Model):
    project_id: str = Field(min_length=1, max_length=128)


class _Request(_Model):
    frame_type: Literal["request"] = "request"
    id: str = Field(default_factory=new_id)
    session_id: str | None = None


class HealthPingRequest(_Request):
    method: Literal["health.ping"] = "health.ping"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class SessionNewRequest(_Request):
    method: Literal["session.new"] = "session.new"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class ChatSendRequest(_Request):
    method: Literal["chat.send"] = "chat.send"
    params: ChatSendParams


class ChatFocusRequest(_Request):
    method: Literal["chat.focus"] = "chat.focus"
    params: ChatFocusParams = Field(default_factory=ChatFocusParams)


class ApprovalRespondRequest(_Request):
    method: Literal["approval.respond"] = "approval.respond"
    params: ApprovalRespondParams


class MemoryGetRequest(_Request):
    """Fetch MEMORY.md and the list of days that have a daily log."""

    method: Literal["memory.get"] = "memory.get"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class MemoryGetDailyRequest(_Request):
    method: Literal["memory.get_daily"] = "memory.get_daily"
    params: DailyParams


class MemoryEpisodesParams(_Model):
    limit: int = Field(default=20, ge=1, le=100)


class MemoryEpisodesRequest(_Request):
    method: Literal["memory.episodes"] = "memory.episodes"
    params: MemoryEpisodesParams = Field(default_factory=MemoryEpisodesParams)


class MemoryFactsRequest(_Request):
    """Fetch structured durable facts parsed by section."""

    method: Literal["memory.facts"] = "memory.facts"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class MemoryArchiveRequest(_Request):
    """Fetch archived facts from MEMORY_ARCHIVE.md."""

    method: Literal["memory.archive"] = "memory.archive"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class MemoryStatusRequest(_Request):
    """Fetch consolidation status (pending, failed, last-success)."""

    method: Literal["memory.status"] = "memory.status"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class MemoryReconsolidateParams(_Model):
    session_id: str


class MemoryReconsolidateRequest(_Request):
    """Trigger manual reconsolidation of a session."""

    method: Literal["memory.reconsolidate"] = "memory.reconsolidate"
    params: MemoryReconsolidateParams


class MemoryForgetParams(_Model):
    id: str | None = Field(default=None, description="Entry ID of the fact to forget")
    query: str | None = Field(
        default=None, description="Keywords, text, or ID of the memory to forget"
    )


class MemoryForgetRequest(_Request):
    """Forget durable facts or preferences matching an entry ID or query."""

    method: Literal["memory.forget"] = "memory.forget"
    params: MemoryForgetParams


class TranscriptsListParams(_Model):
    limit: int = Field(default=50, ge=1, le=200)


class TranscriptsListRequest(_Request):
    method: Literal["transcripts.list"] = "transcripts.list"
    params: TranscriptsListParams = Field(default_factory=TranscriptsListParams)


class TranscriptsGetParams(_Model):
    session_id: str


class TranscriptsGetRequest(_Request):
    method: Literal["transcripts.get"] = "transcripts.get"
    params: TranscriptsGetParams


class DevEmitSampleTaskRequest(_Request):
    method: Literal["dev.emit_sample_task"] = "dev.emit_sample_task"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class ConversationsListRequest(_Request):
    method: Literal["conversations.list"] = "conversations.list"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class ConversationsGetRequest(_Request):
    method: Literal["conversations.get"] = "conversations.get"
    params: ConversationGetParams


class ConversationListRequest(_Request):
    method: Literal["conversation.list"] = "conversation.list"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class ConversationGetRequest(_Request):
    method: Literal["conversation.get"] = "conversation.get"
    params: ConversationGetParams


class ConversationResumeRequest(_Request):
    method: Literal["conversation.resume"] = "conversation.resume"
    params: ConversationResumeParams


class ConversationRenameRequest(_Request):
    method: Literal["conversation.rename"] = "conversation.rename"
    params: ConversationRenameParams


class ConversationPinRequest(_Request):
    method: Literal["conversation.pin"] = "conversation.pin"
    params: ConversationPinParams


class ConversationExportRequest(_Request):
    method: Literal["conversation.export"] = "conversation.export"
    params: ConversationExportParams


class ConversationDeleteRequest(_Request):
    method: Literal["conversation.delete"] = "conversation.delete"
    params: ConversationDeleteParams


class ConversationDeleteAllRequest(_Request):
    method: Literal["conversation.delete_all"] = "conversation.delete_all"
    params: ConversationDeleteAllParams


class ConversationUndoDeleteRequest(_Request):
    method: Literal["conversation.undo_delete"] = "conversation.undo_delete"
    params: ConversationUndoDeleteParams


class SettingsGetRequest(_Request):
    method: Literal["settings.get"] = "settings.get"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class VoiceStartCallRequest(_Request):
    method: Literal["voice.start_call"] = "voice.start_call"
    params: VoiceStartCallParams = Field(default_factory=VoiceStartCallParams)


class VoiceEndCallRequest(_Request):
    method: Literal["voice.end_call"] = "voice.end_call"
    params: VoiceEndCallParams = Field(default_factory=VoiceEndCallParams)


class VoiceStatusRequest(_Request):
    method: Literal["voice.status"] = "voice.status"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class VoiceDelegateTaskRequest(_Request):
    method: Literal["voice.delegate_task"] = "voice.delegate_task"
    params: VoiceDelegateTaskParams


class VoiceHistoryRequest(_Request):
    method: Literal["voice.history"] = "voice.history"
    params: VoiceHistoryParams = Field(default_factory=VoiceHistoryParams)


class VoiceListConversationsRequest(_Request):
    method: Literal["voice.list_conversations"] = "voice.list_conversations"
    params: VoiceListConversationsParams = Field(default_factory=VoiceListConversationsParams)


class VoiceSearchConversationsRequest(_Request):
    method: Literal["voice.search_conversations"] = "voice.search_conversations"
    params: VoiceSearchConversationsParams


class VoiceReadConversationRequest(_Request):
    method: Literal["voice.read_conversation"] = "voice.read_conversation"
    params: VoiceReadConversationParams


class VoiceSearchMemoryRequest(_Request):
    method: Literal["voice.search_memory"] = "voice.search_memory"
    params: VoiceSearchMemoryParams


class VoicePostToActiveChatRequest(_Request):
    method: Literal["voice.post_to_active_chat"] = "voice.post_to_active_chat"
    params: VoicePostToActiveChatParams


class UiNavigateRequest(_Request):
    method: Literal["ui.navigate"] = "ui.navigate"
    params: UiNavigateParams = Field(default_factory=UiNavigateParams)


class ChatCreateAndOpenRequest(_Request):
    method: Literal["chat.create_and_open"] = "chat.create_and_open"
    params: ChatCreateAndOpenParams


class ChatSendFromVoiceRequest(_Request):
    method: Literal["chat.send_from_voice"] = "chat.send_from_voice"
    params: ChatSendFromVoiceParams


class ChatRenameRequest(_Request):
    method: Literal["chat.rename"] = "chat.rename"
    params: ChatRenameParams


class ChatDeleteRequest(_Request):
    method: Literal["chat.delete"] = "chat.delete"
    params: ChatDeleteParams


class MemoryAddFactRequest(_Request):
    method: Literal["memory.add_fact"] = "memory.add_fact"
    params: MemoryAddFactParams


class MemoryDeleteFactRequest(_Request):
    method: Literal["memory.delete_fact"] = "memory.delete_fact"
    params: MemoryDeleteFactParams


class MemorySearchEpisodicRequest(_Request):
    method: Literal["memory.search_episodic"] = "memory.search_episodic"
    params: MemorySearchEpisodicParams


class MemoryManageFactRequest(_Request):
    method: Literal["memory.manage_fact"] = "memory.manage_fact"
    params: MemoryManageFactParams


class MemoryListFactsRequest(_Request):
    method: Literal["memory.list_facts"] = "memory.list_facts"
    params: MemoryListFactsParams = Field(default_factory=MemoryListFactsParams)


class ActivityListRequest(_Request):
    method: Literal["activity.list"] = "activity.list"
    params: ActivityListParams = Field(default_factory=ActivityListParams)


class ActivityCancelRequest(_Request):
    method: Literal["activity.cancel"] = "activity.cancel"
    params: ActivityCancelParams


class OsOpenOrFocusAppRequest(_Request):
    method: Literal["os.open_or_focus_app"] = "os.open_or_focus_app"
    params: OsOpenOrFocusAppParams


class OsControlMediaVolumeRequest(_Request):
    method: Literal["os.control_media_volume"] = "os.control_media_volume"
    params: OsControlMediaVolumeParams


class OsReadClipboardRequest(_Request):
    method: Literal["os.read_clipboard"] = "os.read_clipboard"
    params: OsReadClipboardParams = Field(default_factory=OsReadClipboardParams)


class OsSelectClipboardItemRequest(_Request):
    method: Literal["os.select_clipboard_item"] = "os.select_clipboard_item"
    params: OsSelectClipboardItemParams


class OsOpenUrlRequest(_Request):
    method: Literal["os.open_url"] = "os.open_url"
    params: OsOpenUrlParams


class OsControlSystemRequest(_Request):
    method: Literal["os.control_system"] = "os.control_system"
    params: OsControlSystemParams


class OsWriteClipboardRequest(_Request):
    method: Literal["os.write_clipboard"] = "os.write_clipboard"
    params: OsWriteClipboardParams


class OsTransformClipboardRequest(_Request):
    method: Literal["os.transform_clipboard"] = "os.transform_clipboard"
    params: OsTransformClipboardParams


class OsSaveClipboardToFileRequest(_Request):
    method: Literal["os.save_clipboard_to_file"] = "os.save_clipboard_to_file"
    params: OsSaveClipboardToFileParams = Field(default_factory=OsSaveClipboardToFileParams)


class OsOpenPathOrUrlRequest(_Request):
    method: Literal["os.open_path_or_url"] = "os.open_path_or_url"
    params: OsOpenPathOrUrlParams = Field(default_factory=OsOpenPathOrUrlParams)


class OsInspectScreenRequest(_Request):
    method: Literal["os.inspect_screen"] = "os.inspect_screen"
    params: OsInspectScreenParams = Field(default_factory=OsInspectScreenParams)


class OsInspectUiElementsRequest(_Request):
    method: Literal["os.inspect_ui_elements"] = "os.inspect_ui_elements"
    params: OsInspectUiElementsParams = Field(default_factory=OsInspectUiElementsParams)


class OsClickUiElementRequest(_Request):
    method: Literal["os.click_ui_element"] = "os.click_ui_element"
    params: OsClickUiElementParams


class OsGuiActionRequest(_Request):
    method: Literal["os.gui_action"] = "os.gui_action"
    params: OsGuiActionParams


class OsUiSnapshotRequest(_Request):
    method: Literal["os.ui_snapshot"] = "os.ui_snapshot"
    params: OsUiSnapshotParams = Field(default_factory=OsUiSnapshotParams)


class OsUiActRequest(_Request):
    method: Literal["os.ui_act"] = "os.ui_act"
    params: OsUiActParams


class OsUiBatchRequest(_Request):
    method: Literal["os.ui_batch"] = "os.ui_batch"
    params: OsUiBatchParams


class OsLocateVisualTargetRequest(_Request):
    method: Literal["os.locate_visual_target"] = "os.locate_visual_target"
    params: OsLocateVisualTargetParams


class OsCancelInflightRequest(_Request):
    method: Literal["os.cancel_inflight"] = "os.cancel_inflight"
    params: OsCancelInflightParams = Field(default_factory=OsCancelInflightParams)


class WorkspaceGitInspectRequest(_Request):
    method: Literal["workspace.git_inspect"] = "workspace.git_inspect"
    params: WorkspaceGitInspectParams = Field(default_factory=WorkspaceGitInspectParams)


class TaskRunRequest(_Request):
    method: Literal["task.run"] = "task.run"
    params: TaskRunParams


class TaskSteerRequest(_Request):
    method: Literal["task.steer"] = "task.steer"
    params: TaskSteerParams


class TaskCancelRequest(_Request):
    method: Literal["task.cancel"] = "task.cancel"
    params: TaskCancelParams


class McpListServersRequest(_Request):
    method: Literal["mcp.list_servers"] = "mcp.list_servers"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class HarnessShellSnapshotRequest(_Request):
    method: Literal["harness.shell_snapshot"] = "harness.shell_snapshot"
    params: HarnessShellSnapshotParams = Field(default_factory=HarnessShellSnapshotParams)


class HarnessRunSnapshotRequest(_Request):
    method: Literal["harness.run_snapshot"] = "harness.run_snapshot"
    params: HarnessRunSnapshotParams


class HarnessRunHistoryPageRequest(_Request):
    method: Literal["harness.run_history_page"] = "harness.run_history_page"
    params: HarnessRunHistoryPageParams


class HarnessRunCreateRequest(_Request):
    method: Literal["harness.run_create"] = "harness.run_create"
    params: HarnessRunCreateParams


class HarnessRunSteerRequest(_Request):
    method: Literal["harness.run_steer"] = "harness.run_steer"
    params: HarnessRunSteerParams


class HarnessRunCancelRequest(_Request):
    method: Literal["harness.run_cancel"] = "harness.run_cancel"
    params: HarnessRunCancelParams


class HarnessRunDeleteRequest(_Request):
    method: Literal["harness.run_delete"] = "harness.run_delete"
    params: HarnessRunDeleteParams


class HarnessRunsClearRequest(_Request):
    method: Literal["harness.runs_clear"] = "harness.runs_clear"
    params: HarnessRunsClearParams = Field(default_factory=HarnessRunsClearParams)


class HarnessRunSetModeRequest(_Request):
    method: Literal["harness.run_set_mode"] = "harness.run_set_mode"
    params: HarnessRunSetModeParams


class HarnessRunApproveRequest(_Request):
    method: Literal["harness.run_approve"] = "harness.run_approve"
    params: HarnessRunApproveParams


class HarnessCheckpointDiffRequest(_Request):
    method: Literal["harness.checkpoint_diff"] = "harness.checkpoint_diff"
    params: HarnessCheckpointDiffParams


class HarnessCheckpointRollbackRequest(_Request):
    method: Literal["harness.checkpoint_rollback"] = "harness.checkpoint_rollback"
    params: HarnessCheckpointRollbackParams


class HarnessProjectsListRequest(_Request):
    method: Literal["harness.projects_list"] = "harness.projects_list"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


class HarnessProjectAddRequest(_Request):
    method: Literal["harness.project_add"] = "harness.project_add"
    params: HarnessProjectAddParams


class HarnessProjectRemoveRequest(_Request):
    method: Literal["harness.project_remove"] = "harness.project_remove"
    params: HarnessProjectRemoveParams


class HarnessAdaptersListRequest(_Request):
    method: Literal["harness.adapters_list"] = "harness.adapters_list"
    params: _EmptyParams = Field(default_factory=_EmptyParams)


RequestFrame = Annotated[
    HealthPingRequest
    | SessionNewRequest
    | ChatSendRequest
    | ChatFocusRequest
    | ApprovalRespondRequest
    | MemoryGetRequest
    | MemoryGetDailyRequest
    | MemoryEpisodesRequest
    | MemoryFactsRequest
    | MemoryArchiveRequest
    | MemoryStatusRequest
    | MemoryReconsolidateRequest
    | MemoryForgetRequest
    | TranscriptsListRequest
    | TranscriptsGetRequest
    | DevEmitSampleTaskRequest
    | ConversationsListRequest
    | ConversationsGetRequest
    | ConversationListRequest
    | ConversationGetRequest
    | ConversationResumeRequest
    | ConversationRenameRequest
    | ConversationPinRequest
    | ConversationExportRequest
    | ConversationDeleteRequest
    | ConversationDeleteAllRequest
    | ConversationUndoDeleteRequest
    | SettingsGetRequest
    | VoiceStartCallRequest
    | VoiceEndCallRequest
    | VoiceStatusRequest
    | VoiceDelegateTaskRequest
    | VoiceHistoryRequest
    | VoiceListConversationsRequest
    | VoiceSearchConversationsRequest
    | VoiceReadConversationRequest
    | VoiceSearchMemoryRequest
    | VoicePostToActiveChatRequest
    | UiNavigateRequest
    | ChatCreateAndOpenRequest
    | ChatSendFromVoiceRequest
    | ChatRenameRequest
    | ChatDeleteRequest
    | MemoryAddFactRequest
    | MemoryDeleteFactRequest
    | MemorySearchEpisodicRequest
    | MemoryManageFactRequest
    | MemoryListFactsRequest
    | ActivityListRequest
    | ActivityCancelRequest
    | OsOpenOrFocusAppRequest
    | OsControlMediaVolumeRequest
    | OsReadClipboardRequest
    | OsSelectClipboardItemRequest
    | OsOpenUrlRequest
    | OsControlSystemRequest
    | OsWriteClipboardRequest
    | OsTransformClipboardRequest
    | OsSaveClipboardToFileRequest
    | OsOpenPathOrUrlRequest
    | OsInspectScreenRequest
    | OsInspectUiElementsRequest
    | OsClickUiElementRequest
    | OsGuiActionRequest
    | OsUiSnapshotRequest
    | OsUiActRequest
    | OsUiBatchRequest
    | OsLocateVisualTargetRequest
    | OsCancelInflightRequest
    | WorkspaceGitInspectRequest
    | TaskRunRequest
    | TaskSteerRequest
    | TaskCancelRequest
    | McpListServersRequest
    | HarnessShellSnapshotRequest
    | HarnessRunSnapshotRequest
    | HarnessRunHistoryPageRequest
    | HarnessRunCreateRequest
    | HarnessRunSteerRequest
    | HarnessRunCancelRequest
    | HarnessRunDeleteRequest
    | HarnessRunsClearRequest
    | HarnessRunSetModeRequest
    | HarnessRunApproveRequest
    | HarnessCheckpointDiffRequest
    | HarnessCheckpointRollbackRequest
    | HarnessProjectsListRequest
    | HarnessProjectAddRequest
    | HarnessProjectRemoveRequest
    | HarnessAdaptersListRequest,
    Field(discriminator="method"),
]
"""Any client-to-daemon request (discriminated by ``method``)."""

# ``isinstance`` target for "is this a request frame".
BaseRequest = _Request


# --------------------------------------------------------------------------- responses


class ResponseFrame(_Model):
    """Daemon-to-client response paired with a request ID."""

    frame_type: Literal["response"] = "response"
    id: str
    ok: bool = True
    session_id: str | None = None
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class HealthPingResult(_Model):
    status: Literal["ok"] = "ok"


class SessionNewResult(_Model):
    session_id: str


class ChatSendResult(_Model):
    text: str
    tool_calls: list[dict[str, Any]] | None = None


class ChatFocusResult(_Model):
    active_conversation_id: str | None = None


class ApprovalRespondResult(_Model):
    approval_id: str
    decision: ApprovalDecision


class MemoryGetResult(_Model):
    long_term: str
    days: list[str] = Field(
        default_factory=list, description="ISO dates with a daily log, newest first"
    )
    last_consolidated: str | None = None
    failed_consolidation: str | None = None


class MemoryFactItem(_Model):
    id: str
    date: str
    source: str
    text: str


class MemorySectionItem(_Model):
    name: str
    entries: list[MemoryFactItem] = Field(default_factory=list)


class MemoryFactsResult(_Model):
    sections: list[MemorySectionItem]
    last_consolidated: str | None = None
    failed_consolidation: str | None = None


class EpisodeItem(_Model):
    date: str
    session_id: str
    time: str
    summary: str
    trivial: bool = False


class MemoryEpisodesResult(_Model):
    episodes: list[EpisodeItem]


class MemoryArchiveItem(_Model):
    id: str
    date: str
    source: str
    text: str
    archived_at: str | None = None
    reason: str | None = None


class MemoryArchiveResult(_Model):
    entries: list[MemoryArchiveItem] = Field(default_factory=list)
    raw: str = ""


class ConsolidationSessionStatus(_Model):
    session_id: str
    status: str
    retry_count: int
    error: str | None = None
    last_attempt_at: str | None = None
    next_retry_at: str | None = None


class MemoryStatusResult(_Model):
    last_consolidated_at: str | None = None
    pending: list[ConsolidationSessionStatus] = Field(default_factory=list)
    failed: list[ConsolidationSessionStatus] = Field(default_factory=list)
    completed_count: int = 0


class MemoryReconsolidateResult(_Model):
    session_id: str
    ok: bool
    status: str
    error: str | None = None


class MemoryForgetResult(_Model):
    ok: bool = True
    removed_count: int = 0
    removed_ids: list[str] = Field(default_factory=list)


class TranscriptSummaryItem(_Model):
    session_id: str
    started_at: str
    title: str
    message_count: int


class TranscriptsListResult(_Model):
    transcripts: list[TranscriptSummaryItem]


class TranscriptMessageItem(_Model):
    role: str
    text: str
    timestamp: str
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)


class TranscriptsGetResult(_Model):
    session_id: str
    started_at: str
    title: str
    messages: list[TranscriptMessageItem]


class DevEmitSampleTaskResult(_Model):
    status: Literal["ok"] = "ok"


class MemoryGetDailyResult(_Model):
    date: str
    content: str


class ConversationSummary(_Model):
    date: str
    session_id: str
    conversation_id: str = ""
    title: str
    turns: int
    turn_count: int = 0
    last_time: str
    pinned: bool = False
    updated_at: str = ""
    episode_summary: str = ""

    @model_validator(mode="after")
    def _sync_fields(self) -> ConversationSummary:
        if not self.conversation_id and self.session_id:
            self.conversation_id = self.session_id
        if self.turn_count == 0 and self.turns > 0:
            self.turn_count = self.turns
        return self


class ConversationsListResult(_Model):
    conversations: list[ConversationSummary]


class ConversationTurn(_Model):
    time: str
    user: str
    assistant: str


class ConversationsGetResult(_Model):
    date: str
    session_id: str
    turns: list[ConversationTurn]


class ConversationResumeMessage(_Model):
    role: Literal["user", "assistant"]
    text: str
    timestamp: str = ""
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)


class ConversationResumeResult(_Model):
    session_id: str
    title: str
    pinned: bool = False
    messages: list[ConversationResumeMessage]


class ConversationRenameResult(_Model):
    session_id: str
    title: str


class ConversationPinResult(_Model):
    session_id: str
    pinned: bool


class ConversationExportResult(_Model):
    session_id: str
    title: str
    filename: str
    content: str


class ConversationDeleteResult(_Model):
    session_id: str
    deleted: bool
    undo_window_seconds: int = 10


class ConversationDeleteAllResult(_Model):
    deleted_count: int
    undo_window_seconds: int = 10


class ConversationUndoDeleteResult(_Model):
    restored_count: int
    session_ids: list[str]


class ToolInfo(_Model):
    name: str
    description: str
    risk_level: RiskTier


class PermissionTierInfo(_Model):
    tier: RiskTier
    policy: Literal["auto_allow", "ask", "ask_confirm"]
    description: str = ""


class SettingsGetResult(_Model):
    """Non-secret daemon configuration for display. Never contains keys or tokens."""

    provider: str
    model: str
    host: str
    port: int
    approval_timeout_seconds: float
    tools: list[ToolInfo]
    permission_tiers: list[PermissionTierInfo]
    permission_mode: HarnessPermissionMode | None = None


class VoiceStartCallResult(_Model):
    call_id: str
    call_state: CallState
    voice_state: VoiceState = "idle"
    memory_context: str | None = None


class VoiceEndCallResult(_Model):
    call_id: str | None = None
    call_state: CallState = "idle"
    voice_state: VoiceState = "idle"


class VoiceStatusResult(_Model):
    call_id: str | None = None
    call_state: CallState = "idle"
    voice_state: VoiceState = "idle"
    screen_capture_active: bool = False
    screen_capture_target: ScreenCaptureTarget | None = None


class VoiceDelegateTaskResult(_Model):
    task_id: str
    status: TaskState
    output: str = ""


class VoiceHistoryMessageItem(_Model):
    role: TranscriptRole
    text: str
    timestamp: str = ""
    call_id: str | None = None


class VoiceHistoryResult(_Model):
    session_id: str = "voice_companion"
    messages: list[VoiceHistoryMessageItem] = Field(default_factory=list)


class VoiceConversationListItem(_Model):
    conversation_id: str = ""
    session_id: str = ""
    title: str
    updated_at: str = ""
    turn_count: int = 0
    turns: int = 0
    episode_summary: str = ""
    date: str = ""
    last_time: str = ""
    pinned: bool = False

    @model_validator(mode="after")
    def _sync_fields(self) -> VoiceConversationListItem:
        if not self.conversation_id and self.session_id:
            self.conversation_id = self.session_id
        elif not self.session_id and self.conversation_id:
            self.session_id = self.conversation_id
        if self.turn_count == 0 and self.turns > 0:
            self.turn_count = self.turns
        elif self.turns == 0 and self.turn_count > 0:
            self.turns = self.turn_count
        return self


class VoiceListConversationsResult(_Model):
    conversations: list[VoiceConversationListItem] = Field(default_factory=list)


class ConversationSearchSnippet(_Model):
    role: str
    timestamp: str
    excerpt: str = ""
    snippet: str = ""

    @model_validator(mode="after")
    def _sync_excerpt_and_snippet(self) -> ConversationSearchSnippet:
        if not self.excerpt and self.snippet:
            self.excerpt = self.snippet
        elif not self.snippet and self.excerpt:
            self.snippet = self.excerpt
        return self


class ConversationSearchHit(_Model):
    session_id: str = ""
    conversation_id: str = ""
    title: str
    updated_at: str = ""
    episode_summary: str = ""
    matching_snippets: list[ConversationSearchSnippet] = Field(default_factory=list)
    score: float = 0.0
    semantic_score: float | None = None
    lexical_score: float = 0.0
    role: str = "user"
    timestamp: str = ""
    snippet: str = ""
    source: str = "chat"
    call_id: str | None = None

    @model_validator(mode="after")
    def _sync_ids(self) -> ConversationSearchHit:
        if not self.conversation_id and self.session_id:
            self.conversation_id = self.session_id
        elif not self.session_id and self.conversation_id:
            self.session_id = self.conversation_id
        return self


class VoiceSearchConversationsResult(_Model):
    results: list[ConversationSearchHit] = Field(default_factory=list)


class VoiceConversationTurnItem(_Model):
    role: str
    content: str
    timestamp: str = ""


class VoiceReadConversationResult(_Model):
    found: bool = True
    conversation_id: str = ""
    session_id: str = ""
    title: str = ""
    updated_at: str = ""
    episode_summary: str = ""
    total_turns: int = 0
    truncated: bool = False
    turns: list[VoiceConversationTurnItem] = Field(default_factory=list)
    message: str = ""


class MemorySearchHit(_Model):
    kind: Literal["fact", "episode"]
    item_id: str
    section: str = ""
    date: str = ""
    source: str = ""
    session_id: str = ""
    conversation_id: str = ""
    text: str
    score: float = 0.0
    semantic_score: float | None = None
    lexical_score: float = 0.0


class VoiceSearchMemoryResult(_Model):
    results: list[MemorySearchHit] = Field(default_factory=list)


class VoicePostToActiveChatResult(_Model):
    ok: bool
    session_id: str | None = None
    title: str | None = None
    message: str = ""


class UiNavigateResult(_Model):
    ok: bool = True
    view: UiView = "chat"
    active_conversation_id: str | None = None
    open_command_palette: bool = False


class ChatCreateAndOpenResult(_Model):
    ok: bool = True
    session_id: str
    title: str
    message: str = ""
    open_in_ui: bool = True


class ChatSendFromVoiceResult(_Model):
    ok: bool = True
    session_id: str
    title: str = ""
    request_id: str = ""
    status: str = "started"


class ChatRenameResult(_Model):
    ok: bool = True
    session_id: str
    title: str


class ChatDeleteResult(_Model):
    ok: bool = True
    session_id: str
    deleted: bool = False
    requires_confirmation: bool = False
    episodes_removed: int = 0
    message: str = ""


class MemoryAddFactResult(_Model):
    ok: bool = True
    fact: MemoryFactItem
    section: str


class MemoryDeleteFactResult(_Model):
    ok: bool = True
    removed_count: int = 0
    removed_ids: list[str] = Field(default_factory=list)


class EpisodicSessionHit(_Model):
    session_id: str
    surface: Literal["chat", "voice"] = "chat"
    timestamp: str = ""
    title: str = ""
    summary: str = ""
    topics: str = ""
    snippet: str = ""
    score: float = 0.0


class MemorySearchEpisodicResult(_Model):
    results: list[EpisodicSessionHit] = Field(default_factory=list)


class MemoryBankFactItem(_Model):
    id: str
    category: FactCategory
    fact_key: str
    fact_text: str
    confidence: float = 0.9
    source_surface: Literal["chat", "voice"] = "chat"
    source_session_id: str = ""
    status: FactStatus = "active"
    created_at: str = ""
    updated_at: str = ""


class MemoryManageFactResult(_Model):
    ok: bool = True
    operation: FactOperation
    fact: MemoryBankFactItem | None = None
    superseded_id: str | None = None
    affected_ids: list[str] = Field(default_factory=list)
    message: str = ""


class MemoryListFactsResult(_Model):
    facts: list[MemoryBankFactItem] = Field(default_factory=list)
    total: int = 0


class ActivityListResult(_Model):
    tasks: list[TaskStatusData] = Field(default_factory=list)


class ActivityCancelResult(_Model):
    ok: bool = True
    task_id: str
    status: str
    message: str = ""


class ActionVerificationInfo(_Model):
    verified: bool
    status: str = "verified"
    outcome_kind: Literal["verified", "unavailable", "failed"] | None = None
    reason: str = ""
    actual: dict[str, Any] = Field(default_factory=dict)
    elapsed_ms: float = 0.0


class PreconditionAbortInfo(_Model):
    status: str = "aborted_precondition"
    reason: str = ""
    step_label: str = ""
    expected_hwnd: int | None = None
    expected_title: str = ""
    expected_process: str = ""
    actual_hwnd: int | None = None
    actual_title: str = ""
    actual_process: str = ""
    message: str = ""


class OsOpenOrFocusAppResult(_Model):
    ok: bool = True
    status: Literal["focused", "launched", "non_interactive_desktop"]
    app: str
    window_title: str | None = None
    hwnd: int | None = None
    executable: str | None = None
    target_path: str | None = None
    error: str | None = None
    verification: ActionVerificationInfo | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    state_diff: dict[str, Any] | None = None


class OsControlMediaVolumeResult(_Model):
    ok: bool = True
    action: MediaVolumeAction
    level: int | None = None
    verification: ActionVerificationInfo | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    state_diff: dict[str, Any] | None = None


class ClipboardItem(_Model):
    index: int = 0
    id: str = ""
    timestamp: str = ""
    kind: str = "text"
    text: str | None = ""
    truncated: bool = False
    char_count: int = 0
    total_chars: int = 0
    width: int | None = None
    height: int | None = None
    format: str | None = None
    image_bytes_base64: str | None = None
    size_bytes: int | None = None
    image: dict[str, Any] | None = None


class OsReadClipboardResult(_Model):
    ok: bool = True
    kind: str = "text"
    text: str = ""
    truncated: bool = False
    char_count: int = 0
    total_chars: int = 0
    image: dict[str, Any] | None = None
    file_paths: list[str] = Field(default_factory=list)
    has_image_files: bool = False
    history_enabled: bool = False
    total_items: int = 0
    items: list[ClipboardItem] = Field(default_factory=list)


class OsSelectClipboardItemResult(_Model):
    ok: bool = True
    success: bool = True
    status: str = "selected"
    index: int = 0
    item_id: str | None = None
    message: str | None = None


class OsOpenUrlResult(_Model):
    ok: bool = True
    success: bool = True
    status: str = "opened"
    url: str
    title: str | None = None
    browser: str | None = None
    message: str | None = None
    routed_to_installed_app: bool = False
    app_name: str | None = None
    window_hwnd: int | None = None
    window_title: str | None = None
    resolution_layer: str | None = None
    guidance: str | None = None
    reused_browser_window: bool = False
    target_id: str | None = None
    is_pwa: bool | None = None
    cdp_used: bool = False
    transport: Literal["mv3_extension", "cdp"] | None = None
    before_url: str | None = None
    after_url: str | None = None
    protocol_scheme: str | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    state_diff: dict[str, Any] | None = None


class OsControlSystemResult(_Model):
    ok: bool = True
    success: bool = True
    action: str = ""
    status: str = "success"
    level: int | None = None
    current_brightness: int | None = None
    window_title: str | None = None
    hwnd: int | None = None
    page: str | None = None
    uri: str | None = None
    message: str | None = None
    rect: dict[str, int] | None = None
    verification: ActionVerificationInfo | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    state_diff: dict[str, Any] | None = None
    aborted_precondition: PreconditionAbortInfo | None = None


class OsWriteClipboardResult(_Model):
    ok: bool = True
    char_count: int = 0


class OsTransformClipboardResult(_Model):
    ok: bool = True
    status: str = "ok"
    action: str = ""
    updated_clipboard: bool = False
    preview: str = ""
    error: str | None = None


class OsSaveClipboardToFileResult(_Model):
    ok: bool = True
    status: str = "saved"
    saved_path: str = ""
    path: str = ""
    filename: str = ""
    size_bytes: int = 0
    kind: str = "text"
    error: str | None = None


class OsOpenPathOrUrlResult(_Model):
    ok: bool = True
    status: Literal["opened", "error", "non_interactive_desktop"] = "opened"
    kind: Literal["file", "url"] | None = None
    target: str = ""
    filename: str | None = None
    error: str | None = None


class OsInspectScreenResult(_Model):
    ok: bool = True
    status: Literal[
        "ok",
        "minimized",
        "not_found",
        "empty",
        "error",
        "non_interactive_desktop",
    ] = "ok"
    source: str | None = None
    hwnd: int | None = None
    capture_id: str | None = None
    capture_bounds: list[int] | None = None
    window_title: str | None = None
    process_name: str | None = None
    question: str | None = None
    width: int | None = None
    height: int | None = None
    image_width: int | None = None
    image_height: int | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    virtual_left: int | None = None
    virtual_top: int | None = None
    dpi_scale: float | None = None
    coord_space: str | None = None
    artifact_path: str | None = None
    uia_text: str | None = None
    text: str | None = None
    message: str | None = None
    image_base64: str | None = None
    image_mime_type: str | None = None


class UiElementItem(_Model):
    index: int
    name: str = ""
    automation_id: str = ""
    control_type: str = ""
    value: str | None = None
    x: int = 0
    y: int = 0


class OsInspectUiElementsResult(_Model):
    ok: bool = True
    status: str | None = None
    source: str | None = None
    transport: Literal["mv3_extension", "cdp"] | None = None
    cdp_available: bool | None = None
    accessibility_coverage: AccessibilityCoverage | None = None
    hint: str | None = None
    message: str | None = None
    error: str | None = None
    window_title: str = ""
    count: int = 0
    elements: list[UiElementItem] = Field(default_factory=list)


class OsClickUiElementResult(_Model):
    ok: bool = True
    status: str = "clicked"
    name: str = ""
    control_type: str = ""
    x: int = 0
    y: int = 0
    method: str = "invoke"
    cdp_available: bool | None = None
    hint: str | None = None
    message: str | None = None
    state_diff: dict[str, Any] | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    reason: str | None = None
    error: str | None = None
    aborted_precondition: PreconditionAbortInfo | None = None


class OsGuiActionResult(_Model):
    ok: bool = True
    status: str = "completed"
    source: str | None = None
    transport: Literal["mv3_extension", "cdp"] | None = None
    action: str = ""
    method: str | None = None
    direction: str | None = None
    x: int | None = None
    y: int | None = None
    physical_x: int | None = None
    physical_y: int | None = None
    expected_hwnd: int | None = None
    actual_hwnd: int | None = None
    coord_space: str | None = None
    clicks: int | None = None
    button: str | None = None
    char_count: int | None = None
    keys: list[str] | None = None
    delta: int | None = None
    seconds: float | None = None
    ref: str | None = None
    url: str | None = None
    title: str | None = None
    before_url: str | None = None
    after_url: str | None = None
    before_title: str | None = None
    after_title: str | None = None
    target_id: str | None = None
    is_pwa: bool | None = None
    cdp_available: bool | None = None
    hint: str | None = None
    message: str | None = None
    state_diff: dict[str, Any] | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    circuit_breaker_tripped: bool | None = None
    suggested_recovery: list[str] | None = None
    entry_method: str | None = None
    clipboard_restored: bool | None = None
    cancelled: bool | None = None
    reason: str | None = None
    error: str | None = None
    aborted_precondition: PreconditionAbortInfo | None = None


class UiSnapshotElement(_Model):
    ref: str
    role: str = ""
    name: str = ""
    text: str | None = None
    value: str | None = None
    bbox: list[int] | None = None
    cx: int | None = None
    cy: int | None = None
    x: int = 0
    y: int = 0
    automation_id: str = ""
    control_type: str = ""
    enabled: bool = True
    focused: bool = False


class OsUiSnapshotResult(_Model):
    ok: bool = True
    status: str | None = None
    source: str | None = None
    transport: Literal["mv3_extension", "cdp"] | None = None
    snapshot_id: str = ""
    hwnd: int | None = None
    window_title: str = ""
    process_name: str | None = None
    url: str | None = None
    title: str | None = None
    target_id: str | None = None
    is_pwa: bool | None = None
    cdp_available: bool | None = None
    accessibility_coverage: AccessibilityCoverage | None = None
    content_element_count: int | None = None
    ocr_element_count: int | None = None
    ocr_available: bool | None = None
    hint: str | None = None
    message: str | None = None
    error: str | None = None
    truncated: bool | None = None
    count: int = 0
    element_count: int | None = None
    elements: list[UiSnapshotElement] = Field(default_factory=list)


class UiDiffChangedValue(_Model):
    ref: str = ""
    role: str = ""
    name: str = ""
    old_value: str | None = None
    new_value: str | None = None


class UiDiff(_Model):
    window_changed: bool = False
    window_title: str = ""
    changed_values: list[UiDiffChangedValue] = Field(default_factory=list)
    added_elements: list[UiSnapshotElement] = Field(default_factory=list)
    removed_count: int = 0


class OsUiActResult(_Model):
    ok: bool = True
    status: str = "completed"
    source: str | None = None
    transport: Literal["mv3_extension", "cdp"] | None = None
    snapshot_id: str = ""
    action: str = ""
    ref: str = ""
    role: str = ""
    name: str = ""
    method: str = ""
    x: int | None = None
    y: int | None = None
    char_count: int | None = None
    interval_ms: int | None = None
    url: str | None = None
    title: str | None = None
    before_url: str | None = None
    after_url: str | None = None
    before_title: str | None = None
    after_title: str | None = None
    target_id: str | None = None
    is_pwa: bool | None = None
    cdp_available: bool | None = None
    hint: str | None = None
    message: str | None = None
    state_diff: dict[str, Any] | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    diff: UiDiff | None = None
    snapshot: OsUiSnapshotResult | None = None
    active_window_title: str | None = None
    active_hwnd: int | None = None
    target_state: dict[str, Any] | None = None
    snapshot_refreshed: bool | None = None
    stale_ref: bool | None = None
    refs_stale: bool | None = None
    view_changed: bool | None = None
    visual_delta: float | None = None
    heading_before: str | None = None
    heading_after: str | None = None
    expected_bounds: list[int] | None = None
    actual_bounds: list[int] | None = None
    cancelled: bool | None = None
    reason: str | None = None
    error: str | None = None
    aborted_precondition: PreconditionAbortInfo | None = None


class OsUiBatchResult(_Model):
    ok: bool = True
    status: Literal[
        "completed",
        "stopped_on_window_change",
        "partial_error",
        "aborted_precondition",
        "cancelled",
    ] = "completed"
    steps_executed: int = 0
    completed_steps: int | None = None
    aborted_at_step: int | None = None
    abort_reason: str | None = None
    step_results: list[dict[str, Any]] = Field(default_factory=list)
    transport: Literal["mv3_extension", "cdp"] | None = None
    state_diff: dict[str, Any] | None = None
    view_changed: bool | None = None
    visual_delta: float | None = None
    heading_before: str | None = None
    heading_after: str | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    diff: UiDiff | None = None
    snapshot: OsUiSnapshotResult | None = None
    cancelled: bool | None = None
    reason: str | None = None
    error: str | None = None
    aborted_precondition: PreconditionAbortInfo | None = None


class OsLocateVisualTargetResult(_Model):
    ok: bool = True
    status: str = "located"
    found: bool = False
    ref: str | None = None
    action: str = "locate"
    matched_label: str = ""
    target_description: str | None = None
    box_2d: list[int] | None = None
    bbox: list[int] | None = None
    x: int | None = None
    y: int | None = None
    cx: int | None = None
    cy: int | None = None
    physical_x: int | None = None
    physical_y: int | None = None
    confidence: float | None = None
    min_confidence: float | None = None
    reason: str | None = None
    model: str | None = None
    window_title: str | None = None
    hwnd: int | None = None
    active_hwnd: int | None = None
    active_window_title: str | None = None
    capture_bounds: list[int] | None = None
    expected_bounds: list[int] | None = None
    actual_bounds: list[int] | None = None
    som_used: bool | None = None
    som_legend: str | None = None
    method: str | None = None
    snapshot_id: str | None = None
    role: str | None = None
    name: str | None = None
    latency_ms: float | None = None
    view_changed: bool | None = None
    visual_delta: float | None = None
    heading_before: str | None = None
    heading_after: str | None = None
    diff: UiDiff | None = None
    state_diff: dict[str, Any] | None = None
    verification_scope: VerificationScope | None = None
    goal_verified: bool | None = None
    stale_ref: bool | None = None
    refs_stale: bool | None = None
    error: str | None = None
    message: str | None = None
    cancelled: bool | None = None
    aborted_precondition: PreconditionAbortInfo | None = None


class OsCancelInflightResult(_Model):
    ok: bool = True
    cancelled: bool = True
    cancelled_count: int = 0


class GitWorktreeItem(_Model):
    path: str
    head: str = ""
    branch: str = ""


class GitCommitItem(_Model):
    sha: str
    subject: str
    oneline: str


class WorkspaceGitInspectResult(_Model):
    ok: bool = True
    repo_path: str
    branch: str
    is_clean: bool = True
    status: str = ""
    staged: list[str] = Field(default_factory=list)
    unstaged: list[str] = Field(default_factory=list)
    untracked: list[str] = Field(default_factory=list)
    worktrees: list[GitWorktreeItem] = Field(default_factory=list)
    recent_commits: list[GitCommitItem] = Field(default_factory=list)
    diff: str | None = None
    diff_truncated: bool = False


class TaskRunResult(_Model):
    ok: bool = True
    task_id: str
    status: Literal["succeeded", "failed", "cancelled"] = "succeeded"
    goal_verified: bool = False
    verification_scope: VerificationScope = "dispatch_only"
    summary: str = ""
    steps_taken: int = 0
    used_tiers: list[str] = Field(default_factory=list)
    abort_reason: str | None = None
    error: str | None = None


class TaskSteerResult(_Model):
    ok: bool = True
    task_id: str
    accepted: bool = True
    message: str = ""


class TaskCancelResult(_Model):
    ok: bool = True
    task_id: str
    cancelled: bool = True
    status: str = "cancelled"
    message: str = ""


McpRiskTier = Literal["read_only", "reversible", "mutating"]


class McpServerItem(_Model):
    name: str
    transport: Literal["stdio", "streamable_http"]
    enabled: bool = True
    connected: bool = False
    tool_count: int = 0
    tags: list[str] = Field(default_factory=list)
    risk_tier: McpRiskTier = Field(default="reversible", title="McpRiskTier")
    error: str | None = None


class McpListServersResult(_Model):
    ok: bool = True
    servers: list[McpServerItem] = Field(default_factory=list)
    total_tools: int = 0


class HarnessShellSnapshotResult(_Model):
    ok: bool = True
    global_seq: int = Field(default=0, ge=0)
    runs: list[HarnessRunSummary] = Field(default_factory=list)
    projects: list[HarnessProject] = Field(default_factory=list)
    adapters: list[HarnessAdapterInfo] = Field(default_factory=list)


class HarnessRunSnapshotResult(_Model):
    ok: bool = True
    run: HarnessRunSummary
    items: list[HarnessTimelineItem] = Field(default_factory=list)
    snapshot_seq: int = Field(default=0, ge=0)
    has_older: bool = False
    next_before_seq: int | None = None
    token_budget: HarnessTokenBudget = Field(default_factory=HarnessTokenBudget)
    artifacts: dict[str, Any] = Field(default_factory=dict)
    pending_approvals: list[dict[str, Any]] = Field(default_factory=list)
    checkpoints: list[HarnessCheckpointItem] = Field(default_factory=list)


class HarnessRunHistoryPageResult(_Model):
    ok: bool = True
    run_id: str
    items: list[HarnessTimelineItem] = Field(default_factory=list)
    has_older: bool = False
    next_before_seq: int | None = None


class HarnessRunCreateResult(_Model):
    ok: bool = True
    run: HarnessRunSummary


class HarnessRunSteerResult(_Model):
    ok: bool = True
    run_id: str
    accepted: bool = True
    message: str = ""


class HarnessRunCancelResult(_Model):
    ok: bool = True
    run_id: str
    cancelled: bool = True
    status: str = "cancelled"
    message: str = ""


class HarnessRunDeleteResult(_Model):
    ok: bool = True
    run_id: str
    deleted: bool = False


class HarnessRunsClearResult(_Model):
    ok: bool = True
    deleted_ids: list[str] = Field(default_factory=list)
    deleted_count: int = Field(default=0, ge=0)


class HarnessRunSetModeResult(_Model):
    ok: bool = True
    run: HarnessRunSummary


class HarnessRunApproveResult(_Model):
    ok: bool = True
    run_id: str
    approval_id: str
    decision: ApprovalDecision
    scope: HarnessApprovalScope = "once"
    resolved: bool = True


class HarnessCheckpointDiffResult(_Model):
    ok: bool = True
    run_id: str
    checkpoint_id: str | None = None
    from_ref: str = ""
    to_ref: str = ""
    diff: str = ""
    diff_stat: str = ""
    changed_files: list[str] = Field(default_factory=list)
    total_lines: int = Field(default=0, ge=0)
    truncated: bool = False
    error: str | None = None


class HarnessCheckpointRollbackResult(_Model):
    ok: bool
    run_id: str
    checkpoint_id: str
    from_ref: str = ""
    to_ref: str = ""
    rolled_back: bool = False
    restored_files: list[str] = Field(default_factory=list)
    message: str = ""
    error: str | None = None


class HarnessProjectsListResult(_Model):
    ok: bool = True
    projects: list[HarnessProject] = Field(default_factory=list)


class HarnessProjectAddResult(_Model):
    ok: bool = True
    project: HarnessProject


class HarnessProjectRemoveResult(_Model):
    ok: bool = True
    project_id: str
    removed: bool


class HarnessAdaptersListResult(_Model):
    ok: bool = True
    adapters: list[HarnessAdapterInfo] = Field(default_factory=list)


METHOD_RESULTS: dict[str, type[_Model]] = {
    "health.ping": HealthPingResult,
    "session.new": SessionNewResult,
    "chat.send": ChatSendResult,
    "chat.focus": ChatFocusResult,
    "approval.respond": ApprovalRespondResult,
    "memory.get": MemoryGetResult,
    "memory.get_daily": MemoryGetDailyResult,
    "memory.episodes": MemoryEpisodesResult,
    "memory.facts": MemoryFactsResult,
    "memory.archive": MemoryArchiveResult,
    "memory.status": MemoryStatusResult,
    "memory.reconsolidate": MemoryReconsolidateResult,
    "memory.forget": MemoryForgetResult,
    "transcripts.list": TranscriptsListResult,
    "transcripts.get": TranscriptsGetResult,
    "dev.emit_sample_task": DevEmitSampleTaskResult,
    "conversations.list": ConversationsListResult,
    "conversations.get": ConversationsGetResult,
    "conversation.list": ConversationsListResult,
    "conversation.get": ConversationsGetResult,
    "conversation.resume": ConversationResumeResult,
    "conversation.rename": ConversationRenameResult,
    "conversation.pin": ConversationPinResult,
    "conversation.export": ConversationExportResult,
    "conversation.delete": ConversationDeleteResult,
    "conversation.delete_all": ConversationDeleteAllResult,
    "conversation.undo_delete": ConversationUndoDeleteResult,
    "settings.get": SettingsGetResult,
    "voice.start_call": VoiceStartCallResult,
    "voice.end_call": VoiceEndCallResult,
    "voice.status": VoiceStatusResult,
    "voice.delegate_task": VoiceDelegateTaskResult,
    "voice.history": VoiceHistoryResult,
    "voice.list_conversations": VoiceListConversationsResult,
    "voice.search_conversations": VoiceSearchConversationsResult,
    "voice.read_conversation": VoiceReadConversationResult,
    "voice.search_memory": VoiceSearchMemoryResult,
    "voice.post_to_active_chat": VoicePostToActiveChatResult,
    "ui.navigate": UiNavigateResult,
    "chat.create_and_open": ChatCreateAndOpenResult,
    "chat.send_from_voice": ChatSendFromVoiceResult,
    "chat.rename": ChatRenameResult,
    "chat.delete": ChatDeleteResult,
    "memory.add_fact": MemoryAddFactResult,
    "memory.delete_fact": MemoryDeleteFactResult,
    "memory.search_episodic": MemorySearchEpisodicResult,
    "memory.manage_fact": MemoryManageFactResult,
    "memory.list_facts": MemoryListFactsResult,
    "activity.list": ActivityListResult,
    "activity.cancel": ActivityCancelResult,
    "os.open_or_focus_app": OsOpenOrFocusAppResult,
    "os.control_media_volume": OsControlMediaVolumeResult,
    "os.read_clipboard": OsReadClipboardResult,
    "os.select_clipboard_item": OsSelectClipboardItemResult,
    "os.open_url": OsOpenUrlResult,
    "os.control_system": OsControlSystemResult,
    "os.write_clipboard": OsWriteClipboardResult,
    "os.transform_clipboard": OsTransformClipboardResult,
    "os.save_clipboard_to_file": OsSaveClipboardToFileResult,
    "os.open_path_or_url": OsOpenPathOrUrlResult,
    "os.inspect_screen": OsInspectScreenResult,
    "os.inspect_ui_elements": OsInspectUiElementsResult,
    "os.click_ui_element": OsClickUiElementResult,
    "os.gui_action": OsGuiActionResult,
    "os.ui_snapshot": OsUiSnapshotResult,
    "os.ui_act": OsUiActResult,
    "os.ui_batch": OsUiBatchResult,
    "os.locate_visual_target": OsLocateVisualTargetResult,
    "os.cancel_inflight": OsCancelInflightResult,
    "workspace.git_inspect": WorkspaceGitInspectResult,
    "task.run": TaskRunResult,
    "task.steer": TaskSteerResult,
    "task.cancel": TaskCancelResult,
    "mcp.list_servers": McpListServersResult,
    "harness.shell_snapshot": HarnessShellSnapshotResult,
    "harness.run_snapshot": HarnessRunSnapshotResult,
    "harness.run_history_page": HarnessRunHistoryPageResult,
    "harness.run_create": HarnessRunCreateResult,
    "harness.run_steer": HarnessRunSteerResult,
    "harness.run_cancel": HarnessRunCancelResult,
    "harness.run_delete": HarnessRunDeleteResult,
    "harness.runs_clear": HarnessRunsClearResult,
    "harness.run_set_mode": HarnessRunSetModeResult,
    "harness.run_approve": HarnessRunApproveResult,
    "harness.checkpoint_diff": HarnessCheckpointDiffResult,
    "harness.checkpoint_rollback": HarnessCheckpointRollbackResult,
    "harness.projects_list": HarnessProjectsListResult,
    "harness.project_add": HarnessProjectAddResult,
    "harness.project_remove": HarnessProjectRemoveResult,
    "harness.adapters_list": HarnessAdaptersListResult,
}
"""Result payload model for each request method (carried in ``ResponseFrame.result``)."""


# --------------------------------------------------------------------------- events


class _Event(_Model):
    frame_type: Literal["event"] = "event"
    request_id: str | None = None
    session_id: str | None = None


class AssistantTokenData(_Model):
    text: str


class ToolCallStartedData(_Model):
    call_id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskTier


class ToolCallFinishedData(_Model):
    call_id: str
    name: str
    is_error: bool
    output: str
    duration_ms: int = Field(description="Execution time, excluding time spent awaiting approval")


class ApprovalRequestedData(_Model):
    approval_id: str
    call_id: str | None = None
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskTier
    timeout_seconds: float


class ApprovalResolvedData(_Model):
    approval_id: str
    decision: ApprovalDecision
    reason: ApprovalReason


class TaskStatusData(_Model):
    task_id: str
    title: str
    status: TaskState
    started_at: str
    kind: TaskKind = "chat_turn"
    finished_at: str | None = None
    next_run_at: str | None = None
    detail: str | None = None


class VoiceStateData(_Model):
    state: VoiceState
    error: str | None = None


class CallStartedData(_Model):
    call_id: str
    call_state: CallState = "active"
    started_at: str | None = None


class CallEndedData(_Model):
    call_id: str
    call_state: CallState = "idle"
    reason: str | None = None
    duration_seconds: float | None = Field(default=None, ge=0.0)


class TranscriptData(_Model):
    role: TranscriptRole
    text: str
    final: bool = False
    call_id: str | None = None
    timestamp: str | None = None


class ScreenCaptureStateData(_Model):
    active: bool
    target: ScreenCaptureTarget | None = None
    call_id: str | None = None


class UsageData(_Model):
    call_id: str | None = None
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cached_tokens: int | None = Field(default=None, ge=0)
    thought_tokens: int | None = Field(default=None, ge=0)


class ErrorData(_Model):
    message: str
    code: str | None = None


class AssistantTokenEvent(_Event):
    event: Literal["assistant_token"] = "assistant_token"
    data: AssistantTokenData


class ToolCallStartedEvent(_Event):
    event: Literal["tool_call_started"] = "tool_call_started"
    data: ToolCallStartedData


class ToolCallFinishedEvent(_Event):
    event: Literal["tool_call_finished"] = "tool_call_finished"
    data: ToolCallFinishedData


class ApprovalRequestedEvent(_Event):
    event: Literal["approval_requested"] = "approval_requested"
    data: ApprovalRequestedData


class ApprovalResolvedEvent(_Event):
    event: Literal["approval_resolved"] = "approval_resolved"
    data: ApprovalResolvedData


class TaskStatusEvent(_Event):
    event: Literal["task_status"] = "task_status"
    data: TaskStatusData


class VoiceStateEvent(_Event):
    event: Literal["voice_state"] = "voice_state"
    data: VoiceStateData


class CallStartedEvent(_Event):
    event: Literal["call_started"] = "call_started"
    data: CallStartedData


class CallEndedEvent(_Event):
    event: Literal["call_ended"] = "call_ended"
    data: CallEndedData


class TranscriptEvent(_Event):
    event: Literal["transcript"] = "transcript"
    data: TranscriptData


class ScreenCaptureStateEvent(_Event):
    event: Literal["screen_capture_state"] = "screen_capture_state"
    data: ScreenCaptureStateData


class UsageEvent(_Event):
    event: Literal["usage"] = "usage"
    data: UsageData


class ErrorEvent(_Event):
    event: Literal["error"] = "error"
    data: ErrorData


class ConversationUpdatedData(_Model):
    session_id: str
    title: str | None = None
    pinned: bool | None = None
    updated_at: str | None = None
    user_message: str | None = None
    assistant_message: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    turns: int | None = None
    request_id: str | None = None


class ConversationUpdatedEvent(_Event):
    event: Literal["conversation_updated"] = "conversation_updated"
    data: ConversationUpdatedData


class ConversationDeletedData(_Model):
    session_ids: list[str] = Field(default_factory=list)
    all: bool = False


class ConversationDeletedEvent(_Event):
    event: Literal["conversation_deleted"] = "conversation_deleted"
    data: ConversationDeletedData


class UiNavigateData(_Model):
    view: UiView = "chat"
    conversation_id: str | None = None
    open_command_palette: bool = False


class UiNavigateEvent(_Event):
    event: Literal["ui.navigate"] = "ui.navigate"
    data: UiNavigateData


class ConversationCreatedData(_Model):
    session_id: str
    title: str
    started_at: str = ""
    updated_at: str = ""
    turns: int = 0
    initial_message: str | None = None
    open_in_ui: bool = True


class ConversationCreatedEvent(_Event):
    event: Literal["conversation_created"] = "conversation_created"
    data: ConversationCreatedData


class MemoryUpdatedData(_Model):
    action: Literal["added", "deleted", "updated"] = "updated"
    fact_id: str | None = None
    section: str | None = None
    text: str | None = None
    removed_count: int = 0
    removed_ids: list[str] = Field(default_factory=list)


class MemoryUpdatedEvent(_Event):
    event: Literal["memory.updated"] = "memory.updated"
    data: MemoryUpdatedData


class TimerFiredData(_Model):
    timer_id: str
    label: str = "Timer"
    duration_seconds: float = 0.0
    fires_at: str
    fired_at: str


class TimerFiredEvent(_Event):
    event: Literal["timer.fired"] = "timer.fired"
    data: TimerFiredData


class ReminderFiredData(_Model):
    reminder_id: str
    message: str
    due_at: str
    fired_at: str


class ReminderFiredEvent(_Event):
    event: Literal["reminder.fired"] = "reminder.fired"
    data: ReminderFiredData


class TaskProgressData(_Model):
    task_id: str
    status: TaskState = "running"
    step: int = 0
    max_steps: int = 12
    tier: str | None = None
    tool: str | None = None
    summary: str = ""
    goal_verified: bool | None = None


class TaskProgressEvent(_Event):
    event: Literal["task.progress"] = "task.progress"
    data: TaskProgressData


class HarnessRunUpdatedData(_Model):
    run_id: str
    seq: int = Field(default=0, ge=0)
    status: HarnessRunStatus = "running"
    adapter: HarnessAdapterId | None = None
    active_model: str | None = None
    effort: HarnessEffortLevel | None = None
    goal_mode: HarnessGoalMode | None = None
    cli_session_id: str | None = None
    interaction_mode: HarnessInteractionMode = "execute"
    permission_mode: HarnessPermissionMode = "supervised"
    model_route: HarnessModelRoute = "auto"
    provider_route: str = "local"
    steps_taken: int = Field(default=0, ge=0)
    max_steps: int = Field(default=35, ge=0)
    token_budget: HarnessTokenBudget = Field(default_factory=HarnessTokenBudget)
    goal_verified: bool | None = None
    verification_scope: VerificationScope = "dispatch_only"
    summary: str = ""
    error: str | None = None
    updated_at: str = ""


class HarnessRunDeletedData(_Model):
    run_id: str


class HarnessItemDeltaData(_Model):
    run_id: str
    seq: int = Field(default=0, ge=0)
    item_id: str
    field: str = "text"
    delta: str = ""


class HarnessItemUpdatedData(_Model):
    run_id: str
    seq: int = Field(default=0, ge=0)
    item: HarnessTimelineItem


class HarnessCommandOutputData(_Model):
    run_id: str
    item_id: str
    stream: HarnessCommandStream = "stdout"
    chunk: str = ""
    truncated: bool = False


class HarnessApprovalRequestedData(_Model):
    run_id: str
    seq: int = Field(default=0, ge=0)
    approval_id: str
    item_id: str | None = None
    tool: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    risk_level: RiskTier = "reversible"
    timeout_seconds: float = 120.0
    reason: str = ""


class HarnessApprovalResolvedData(_Model):
    run_id: str
    seq: int = Field(default=0, ge=0)
    approval_id: str
    item_id: str | None = None
    decision: ApprovalDecision
    scope: HarnessApprovalScope = "once"
    reason: ApprovalReason = "user"


class HarnessCheckpointCapturedData(_Model):
    run_id: str
    seq: int = Field(default=0, ge=0)
    checkpoint: HarnessCheckpointItem


class HarnessRunUpdatedEvent(_Event):
    event: Literal["harness.run_updated"] = "harness.run_updated"
    data: HarnessRunUpdatedData


class HarnessRunDeletedEvent(_Event):
    event: Literal["harness.run_deleted"] = "harness.run_deleted"
    data: HarnessRunDeletedData


class HarnessItemDeltaEvent(_Event):
    event: Literal["harness.item_delta"] = "harness.item_delta"
    data: HarnessItemDeltaData


class HarnessItemUpdatedEvent(_Event):
    event: Literal["harness.item_updated"] = "harness.item_updated"
    data: HarnessItemUpdatedData


class HarnessCommandOutputEvent(_Event):
    event: Literal["harness.command_output"] = "harness.command_output"
    data: HarnessCommandOutputData


class HarnessApprovalRequestedEvent(_Event):
    event: Literal["harness.approval_requested"] = "harness.approval_requested"
    data: HarnessApprovalRequestedData


class HarnessApprovalResolvedEvent(_Event):
    event: Literal["harness.approval_resolved"] = "harness.approval_resolved"
    data: HarnessApprovalResolvedData


class HarnessCheckpointCapturedEvent(_Event):
    event: Literal["harness.checkpoint_captured"] = "harness.checkpoint_captured"
    data: HarnessCheckpointCapturedData


EventFrame = Annotated[
    AssistantTokenEvent
    | ToolCallStartedEvent
    | ToolCallFinishedEvent
    | ApprovalRequestedEvent
    | ApprovalResolvedEvent
    | TaskStatusEvent
    | VoiceStateEvent
    | CallStartedEvent
    | CallEndedEvent
    | TranscriptEvent
    | ScreenCaptureStateEvent
    | UsageEvent
    | ErrorEvent
    | ConversationUpdatedEvent
    | ConversationDeletedEvent
    | UiNavigateEvent
    | ConversationCreatedEvent
    | MemoryUpdatedEvent
    | TimerFiredEvent
    | ReminderFiredEvent
    | TaskProgressEvent
    | HarnessRunUpdatedEvent
    | HarnessRunDeletedEvent
    | HarnessItemDeltaEvent
    | HarnessItemUpdatedEvent
    | HarnessCommandOutputEvent
    | HarnessApprovalRequestedEvent
    | HarnessApprovalResolvedEvent
    | HarnessCheckpointCapturedEvent,
    Field(discriminator="event"),
]
"""Any daemon-to-client event (discriminated by ``event``)."""

# ``isinstance`` target for "is this an event frame".
BaseEvent = _Event

EVENT_NAMES: tuple[str, ...] = (
    "assistant_token",
    "tool_call_started",
    "tool_call_finished",
    "approval_requested",
    "approval_resolved",
    "task_status",
    "voice_state",
    "call_started",
    "call_ended",
    "transcript",
    "screen_capture_state",
    "usage",
    "error",
    "conversation_updated",
    "conversation_deleted",
    "ui.navigate",
    "conversation_created",
    "memory.updated",
    "task.progress",
    "harness.run_updated",
    "harness.run_deleted",
    "harness.item_delta",
    "harness.item_updated",
    "harness.command_output",
    "harness.approval_requested",
    "harness.approval_resolved",
    "harness.checkpoint_captured",
)


# --------------------------------------------------------------------------- parsing

ClientFrame = RequestFrame
ServerFrame = Annotated[ResponseFrame | EventFrame, Field(discriminator="frame_type")]
ProtocolFrame = Annotated[
    RequestFrame | ResponseFrame | EventFrame, Field(discriminator="frame_type")
]

_FRAME_ADAPTER: TypeAdapter[Any] = TypeAdapter(ProtocolFrame)
CLIENT_ADAPTER: TypeAdapter[Any] = TypeAdapter(ClientFrame)
SERVER_ADAPTER: TypeAdapter[Any] = TypeAdapter(ServerFrame)


def parse_frame(raw: str | bytes) -> Any:
    """Parse and validate a raw JSON WebSocket message into a typed frame."""
    return _FRAME_ADAPTER.validate_json(raw)
