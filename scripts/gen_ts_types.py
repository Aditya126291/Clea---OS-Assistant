"""Generate TypeScript protocol types from Python Pydantic models.

Usage:
    uv run python scripts/gen_ts_types.py          # write ui/src/protocol/generated.ts
    uv run python scripts/gen_ts_types.py --check  # fail with exit code 1 on drift
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel

_SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from clea.core.protocol import (  # noqa: E402
    METHOD_RESULTS,
    AccessibilityCoverage,
    ActivityCancelRequest,
    ActivityListRequest,
    ApprovalDecision,
    ApprovalReason,
    ApprovalRequestedEvent,
    ApprovalResolvedEvent,
    ApprovalRespondRequest,
    AssistantTokenEvent,
    CallEndedEvent,
    CallStartedEvent,
    CallState,
    ChatCreateAndOpenRequest,
    ChatDeleteRequest,
    ChatFocusRequest,
    ChatImageAttachment,
    ChatRenameRequest,
    ChatSendFromVoiceRequest,
    ChatSendRequest,
    ClipboardItem,
    ConversationCreatedData,
    ConversationCreatedEvent,
    ConversationDeleteAllRequest,
    ConversationDeletedData,
    ConversationDeletedEvent,
    ConversationDeleteRequest,
    ConversationExportRequest,
    ConversationGetRequest,
    ConversationListRequest,
    ConversationPinRequest,
    ConversationRenameRequest,
    ConversationResumeMessage,
    ConversationResumeRequest,
    ConversationSearchHit,
    ConversationSearchSnippet,
    ConversationsGetRequest,
    ConversationsListRequest,
    ConversationSummary,
    ConversationUndoDeleteRequest,
    ConversationUpdatedData,
    ConversationUpdatedEvent,
    DevEmitSampleTaskRequest,
    EpisodicSessionHit,
    ErrorEvent,
    EventFrame,
    FactCategory,
    FactOperation,
    FactStatus,
    GitCommitItem,
    GitWorktreeItem,
    HarnessAdapterId,
    HarnessAdapterInfo,
    HarnessAdaptersListRequest,
    HarnessApprovalRequestedData,
    HarnessApprovalRequestedEvent,
    HarnessApprovalResolvedData,
    HarnessApprovalResolvedEvent,
    HarnessApprovalScope,
    HarnessAttachment,
    HarnessCheckpointCapturedData,
    HarnessCheckpointCapturedEvent,
    HarnessCheckpointDiffRequest,
    HarnessCheckpointItem,
    HarnessCheckpointRollbackRequest,
    HarnessCommandOutputData,
    HarnessCommandOutputEvent,
    HarnessCommandStream,
    HarnessEffortLevel,
    HarnessGoalMode,
    HarnessInteractionMode,
    HarnessItemDeltaData,
    HarnessItemDeltaEvent,
    HarnessItemKind,
    HarnessItemUpdatedData,
    HarnessItemUpdatedEvent,
    HarnessModelRoute,
    HarnessPermissionMode,
    HarnessProject,
    HarnessProjectAddRequest,
    HarnessProjectRemoveRequest,
    HarnessProjectsListRequest,
    HarnessRunApproveRequest,
    HarnessRunCancelRequest,
    HarnessRunCreateRequest,
    HarnessRunHistoryPageRequest,
    HarnessRunSetModeRequest,
    HarnessRunSnapshotRequest,
    HarnessRunStatus,
    HarnessRunSteerRequest,
    HarnessRunSummary,
    HarnessRunUpdatedData,
    HarnessRunUpdatedEvent,
    HarnessShellSnapshotRequest,
    HarnessTimelineItem,
    HarnessTokenBudget,
    HealthPingRequest,
    McpListServersRequest,
    McpServerItem,
    MediaVolumeAction,
    MemoryAddFactRequest,
    MemoryArchiveRequest,
    MemoryBankFactItem,
    MemoryDeleteFactRequest,
    MemoryEpisodesRequest,
    MemoryFactsRequest,
    MemoryForgetRequest,
    MemoryGetDailyRequest,
    MemoryGetRequest,
    MemoryListFactsRequest,
    MemoryManageFactRequest,
    MemoryReconsolidateRequest,
    MemorySearchEpisodicRequest,
    MemorySearchHit,
    MemoryStatusRequest,
    MemoryUpdatedData,
    MemoryUpdatedEvent,
    OsCancelInflightRequest,
    OsClickUiElementRequest,
    OsControlMediaVolumeRequest,
    OsControlSystemRequest,
    OsGuiActionRequest,
    OsInspectScreenRequest,
    OsInspectUiElementsRequest,
    OsLocateVisualTargetRequest,
    OsOpenOrFocusAppRequest,
    OsOpenPathOrUrlRequest,
    OsOpenUrlRequest,
    OsReadClipboardRequest,
    OsSaveClipboardToFileRequest,
    OsSelectClipboardItemRequest,
    OsTransformClipboardRequest,
    OsUiActRequest,
    OsUiBatchRequest,
    OsUiSnapshotRequest,
    OsWriteClipboardRequest,
    ReminderFiredData,
    ReminderFiredEvent,
    RequestFrame,
    ResponseFrame,
    RiskTier,
    ScreenCaptureStateEvent,
    ScreenCaptureTarget,
    SessionNewRequest,
    SettingsGetRequest,
    TaskCancelRequest,
    TaskKind,
    TaskProgressData,
    TaskProgressEvent,
    TaskRunRequest,
    TaskState,
    TaskStatusEvent,
    TaskSteerRequest,
    TimerFiredData,
    TimerFiredEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
    TranscriptEvent,
    TranscriptRole,
    TranscriptsGetRequest,
    TranscriptsListRequest,
    UiActAction,
    UiBatchOp,
    UiBatchStep,
    UiDiff,
    UiDiffChangedValue,
    UiElementItem,
    UiNavigateData,
    UiNavigateEvent,
    UiNavigateRequest,
    UiSnapshotElement,
    UiView,
    UsageEvent,
    VisualGroundAction,
    VoiceConversationListItem,
    VoiceConversationTurnItem,
    VoiceDelegateTaskRequest,
    VoiceEndCallRequest,
    VoiceHistoryMessageItem,
    VoiceHistoryRequest,
    VoiceListConversationsRequest,
    VoicePostToActiveChatRequest,
    VoiceReadConversationRequest,
    VoiceSearchConversationsRequest,
    VoiceSearchMemoryRequest,
    VoiceStartCallRequest,
    VoiceState,
    VoiceStateEvent,
    VoiceStatusRequest,
    VoiceTrigger,
    WorkspaceGitInspectRequest,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
UI_DIR = REPO_ROOT / "ui"
OUTPUT_PATH = UI_DIR / "src" / "protocol" / "generated.ts"


def _build_method_results_model() -> type[BaseModel]:
    fields: dict[str, tuple[Any, Any]] = {
        method.replace(".", "_"): (model, ...) for method, model in METHOD_RESULTS.items()
    }
    from pydantic import create_model

    return create_model("MethodResults", **fields)  # type: ignore[call-overload,no-any-return]


def build_json_schema() -> dict[str, Any]:
    """Build a single JSON Schema covering all protocol frames, events, and results."""
    MethodResults = _build_method_results_model()

    class CleaProtocolSchema(BaseModel):
        request: RequestFrame
        response: ResponseFrame
        event: EventFrame
        method_results: MethodResults  # type: ignore[valid-type]
        risk_tier: RiskTier
        approval_decision: ApprovalDecision
        approval_reason: ApprovalReason
        task_state: TaskState
        task_kind: TaskKind
        harness_interaction_mode: HarnessInteractionMode
        harness_permission_mode: HarnessPermissionMode
        harness_model_route: HarnessModelRoute
        harness_adapter_id: HarnessAdapterId
        harness_run_status: HarnessRunStatus
        harness_approval_scope: HarnessApprovalScope
        harness_command_stream: HarnessCommandStream
        harness_effort_level: HarnessEffortLevel
        harness_goal_mode: HarnessGoalMode
        harness_item_kind: HarnessItemKind
        voice_state: VoiceState
        call_state: CallState
        transcript_role: TranscriptRole
        screen_capture_target: ScreenCaptureTarget
        voice_trigger: VoiceTrigger
        ui_view: UiView
        media_volume_action: MediaVolumeAction
        fact_category: FactCategory
        fact_status: FactStatus
        fact_operation: FactOperation
        # Keep individual members explicit so json2ts always emits named interfaces
        health_ping_request: HealthPingRequest
        session_new_request: SessionNewRequest
        chat_send_request: ChatSendRequest
        chat_image_attachment: ChatImageAttachment
        approval_respond_request: ApprovalRespondRequest
        memory_get_request: MemoryGetRequest
        memory_get_daily_request: MemoryGetDailyRequest
        memory_episodes_request: MemoryEpisodesRequest
        memory_facts_request: MemoryFactsRequest
        memory_archive_request: MemoryArchiveRequest
        memory_status_request: MemoryStatusRequest
        memory_reconsolidate_request: MemoryReconsolidateRequest
        memory_forget_request: MemoryForgetRequest
        transcripts_list_request: TranscriptsListRequest
        transcripts_get_request: TranscriptsGetRequest
        conversations_list_request: ConversationsListRequest
        conversations_get_request: ConversationsGetRequest
        conversation_list_request: ConversationListRequest
        conversation_get_request: ConversationGetRequest
        conversation_resume_request: ConversationResumeRequest
        conversation_rename_request: ConversationRenameRequest
        conversation_pin_request: ConversationPinRequest
        conversation_export_request: ConversationExportRequest
        conversation_delete_request: ConversationDeleteRequest
        conversation_delete_all_request: ConversationDeleteAllRequest
        conversation_undo_delete_request: ConversationUndoDeleteRequest
        conversation_summary: ConversationSummary
        conversation_resume_message: ConversationResumeMessage
        settings_get_request: SettingsGetRequest
        dev_emit_sample_task_request: DevEmitSampleTaskRequest
        chat_focus_request: ChatFocusRequest
        voice_start_call_request: VoiceStartCallRequest
        voice_end_call_request: VoiceEndCallRequest
        voice_status_request: VoiceStatusRequest
        voice_delegate_task_request: VoiceDelegateTaskRequest
        voice_history_request: VoiceHistoryRequest
        voice_list_conversations_request: VoiceListConversationsRequest
        voice_search_conversations_request: VoiceSearchConversationsRequest
        voice_read_conversation_request: VoiceReadConversationRequest
        voice_search_memory_request: VoiceSearchMemoryRequest
        voice_post_to_active_chat_request: VoicePostToActiveChatRequest
        voice_conversation_list_item: VoiceConversationListItem
        conversation_search_snippet: ConversationSearchSnippet
        ui_navigate_request: UiNavigateRequest
        chat_create_and_open_request: ChatCreateAndOpenRequest
        chat_send_from_voice_request: ChatSendFromVoiceRequest
        chat_rename_request: ChatRenameRequest
        chat_delete_request: ChatDeleteRequest
        memory_add_fact_request: MemoryAddFactRequest
        memory_delete_fact_request: MemoryDeleteFactRequest
        memory_search_episodic_request: MemorySearchEpisodicRequest
        memory_manage_fact_request: MemoryManageFactRequest
        memory_list_facts_request: MemoryListFactsRequest
        episodic_session_hit: EpisodicSessionHit
        memory_bank_fact_item: MemoryBankFactItem
        activity_list_request: ActivityListRequest
        activity_cancel_request: ActivityCancelRequest
        os_open_or_focus_app_request: OsOpenOrFocusAppRequest
        os_control_media_volume_request: OsControlMediaVolumeRequest
        os_read_clipboard_request: OsReadClipboardRequest
        os_select_clipboard_item_request: OsSelectClipboardItemRequest
        os_open_url_request: OsOpenUrlRequest
        os_control_system_request: OsControlSystemRequest
        os_write_clipboard_request: OsWriteClipboardRequest
        os_transform_clipboard_request: OsTransformClipboardRequest
        os_save_clipboard_to_file_request: OsSaveClipboardToFileRequest
        os_open_path_or_url_request: OsOpenPathOrUrlRequest
        os_inspect_screen_request: OsInspectScreenRequest
        os_inspect_ui_elements_request: OsInspectUiElementsRequest
        os_click_ui_element_request: OsClickUiElementRequest
        os_gui_action_request: OsGuiActionRequest
        os_ui_snapshot_request: OsUiSnapshotRequest
        os_ui_act_request: OsUiActRequest
        os_ui_batch_request: OsUiBatchRequest
        os_locate_visual_target_request: OsLocateVisualTargetRequest
        os_cancel_inflight_request: OsCancelInflightRequest
        visual_ground_action: VisualGroundAction
        ui_snapshot_element: UiSnapshotElement
        ui_diff: UiDiff
        ui_diff_changed_value: UiDiffChangedValue
        ui_batch_step: UiBatchStep
        ui_act_action: UiActAction
        ui_batch_op: UiBatchOp
        accessibility_coverage: AccessibilityCoverage
        clipboard_item: ClipboardItem
        ui_element_item: UiElementItem
        workspace_git_inspect_request: WorkspaceGitInspectRequest
        task_run_request: TaskRunRequest
        task_steer_request: TaskSteerRequest
        task_cancel_request: TaskCancelRequest
        harness_shell_snapshot_request: HarnessShellSnapshotRequest
        harness_run_snapshot_request: HarnessRunSnapshotRequest
        harness_run_history_page_request: HarnessRunHistoryPageRequest
        harness_run_create_request: HarnessRunCreateRequest
        harness_run_steer_request: HarnessRunSteerRequest
        harness_run_cancel_request: HarnessRunCancelRequest
        harness_run_set_mode_request: HarnessRunSetModeRequest
        harness_run_approve_request: HarnessRunApproveRequest
        harness_checkpoint_diff_request: HarnessCheckpointDiffRequest
        harness_checkpoint_rollback_request: HarnessCheckpointRollbackRequest
        harness_projects_list_request: HarnessProjectsListRequest
        harness_project_add_request: HarnessProjectAddRequest
        harness_project_remove_request: HarnessProjectRemoveRequest
        harness_adapters_list_request: HarnessAdaptersListRequest
        harness_attachment: HarnessAttachment
        harness_project: HarnessProject
        harness_adapter_info: HarnessAdapterInfo
        harness_checkpoint_item: HarnessCheckpointItem
        harness_token_budget: HarnessTokenBudget
        harness_run_summary: HarnessRunSummary
        harness_timeline_item: HarnessTimelineItem
        mcp_list_servers_request: McpListServersRequest
        mcp_server_item: McpServerItem
        git_worktree_item: GitWorktreeItem
        git_commit_item: GitCommitItem
        conversation_search_hit: ConversationSearchHit
        voice_conversation_turn_item: VoiceConversationTurnItem
        memory_search_hit: MemorySearchHit
        voice_history_message_item: VoiceHistoryMessageItem
        assistant_token_event: AssistantTokenEvent
        tool_call_started_event: ToolCallStartedEvent
        tool_call_finished_event: ToolCallFinishedEvent
        approval_requested_event: ApprovalRequestedEvent
        approval_resolved_event: ApprovalResolvedEvent
        task_status_event: TaskStatusEvent
        voice_state_event: VoiceStateEvent
        call_started_event: CallStartedEvent
        call_ended_event: CallEndedEvent
        transcript_event: TranscriptEvent
        screen_capture_state_event: ScreenCaptureStateEvent
        usage_event: UsageEvent
        error_event: ErrorEvent
        conversation_updated_event: ConversationUpdatedEvent
        conversation_deleted_event: ConversationDeletedEvent
        ui_navigate_event: UiNavigateEvent
        conversation_created_event: ConversationCreatedEvent
        memory_updated_event: MemoryUpdatedEvent
        timer_fired_event: TimerFiredEvent
        timer_fired_data: TimerFiredData
        reminder_fired_event: ReminderFiredEvent
        reminder_fired_data: ReminderFiredData
        task_progress_event: TaskProgressEvent
        task_progress_data: TaskProgressData
        harness_run_updated_event: HarnessRunUpdatedEvent
        harness_run_updated_data: HarnessRunUpdatedData
        harness_item_delta_event: HarnessItemDeltaEvent
        harness_item_delta_data: HarnessItemDeltaData
        harness_item_updated_event: HarnessItemUpdatedEvent
        harness_item_updated_data: HarnessItemUpdatedData
        harness_command_output_event: HarnessCommandOutputEvent
        harness_command_output_data: HarnessCommandOutputData
        harness_approval_requested_event: HarnessApprovalRequestedEvent
        harness_approval_requested_data: HarnessApprovalRequestedData
        harness_approval_resolved_event: HarnessApprovalResolvedEvent
        harness_approval_resolved_data: HarnessApprovalResolvedData
        harness_checkpoint_captured_event: HarnessCheckpointCapturedEvent
        harness_checkpoint_captured_data: HarnessCheckpointCapturedData
        conversation_updated_data: ConversationUpdatedData
        conversation_deleted_data: ConversationDeletedData
        ui_navigate_data: UiNavigateData
        conversation_created_data: ConversationCreatedData
        memory_updated_data: MemoryUpdatedData

    return CleaProtocolSchema.model_json_schema(mode="serialization")


_NODE_SCRIPT = r"""
import { compile } from "json-schema-to-typescript";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const schema = JSON.parse(Buffer.concat(chunks).toString("utf-8"));

const banner = [
  "/* eslint-disable */",
  "/**",
  " * AUTO-GENERATED FILE — DO NOT EDIT BY HAND.",
  " * Source of truth: src/clea/core/protocol.py",
  " * Regenerate with: uv run python scripts/gen_ts_types.py",
  " */",
].join("\n");

const ts = await compile(schema, "CleaProtocolSchema", {
  bannerComment: banner,
  additionalProperties: false,
  strictIndexSignatures: true,
  unknownAny: true,
  style: {
    singleQuote: false,
    semi: true,
    tabWidth: 2,
    trailingComma: "all",
  },
});

process.stdout.write(ts);
"""


def _find_node_cwd() -> Path:
    if (UI_DIR / "node_modules").is_dir():
        return UI_DIR
    sibling_ui = REPO_ROOT.parent / "Clea" / "ui"
    if (sibling_ui / "node_modules").is_dir():
        return sibling_ui
    return UI_DIR


def generate_typescript() -> str:
    """Compile the Pydantic JSON Schema into formatted TypeScript via json2ts."""
    schema = build_json_schema()
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", _NODE_SCRIPT],
        cwd=_find_node_cwd(),
        input=json.dumps(schema),
        text=True,
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"json-schema-to-typescript failed (exit {proc.returncode}):\n{proc.stderr}"
        )
    # Normalize CRLF -> LF for cross-platform check consistency
    return proc.stdout.replace("\r\n", "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate TS types from clea.core.protocol")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check that generated.ts matches protocol.py without writing",
    )
    args = parser.parse_args(argv)

    generated = generate_typescript()

    if args.check:
        if not OUTPUT_PATH.exists():
            print(
                f"Missing {OUTPUT_PATH}. Run: uv run python scripts/gen_ts_types.py",
                file=sys.stderr,
            )
            return 1
        current = OUTPUT_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")
        if current != generated:
            print(
                f"{OUTPUT_PATH} is out of date with src/clea/core/protocol.py.\n"
                "Regenerate with: uv run python scripts/gen_ts_types.py",
                file=sys.stderr,
            )
            return 1
        print(f"Protocol TypeScript types are up to date ({OUTPUT_PATH.relative_to(REPO_ROOT)}).")
        return 0

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(generated, encoding="utf-8", newline="\n")
    print(f"Wrote {OUTPUT_PATH.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
