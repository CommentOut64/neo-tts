import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createWorkspaceEditor, type WorkspaceEditorDeps } from "../src/composables/useWorkspaceEditor";
import type { EditorStateResponse } from "../src/types/editSession";
import {
  AUTOPLAY_SELECT_DELAY_MS,
  EDGE_AUTOSYNC_DEBOUNCE_MS,
  TYPING_HISTORY_DEBOUNCE_MS,
} from "../src/types/workspaceEditor";
import { edgePairKey } from "../src/utils/workspaceDocKernel";

export function makeReadyState(version = 1, revision = 1, docId = "doc-1"): EditorStateResponse {
  return {
    state_revision: revision,
    project_id: "proj-1",
    workspace_id: "ws-1",
    session_status: "ready",
    document_id: docId,
    document_version: version,
    head_snapshot_id: `snap-${version}`,
    snapshot: {
      session_status: "ready",
      document_id: docId,
      document_version: version,
      source_text: "第一句。第二句。",
      default_render_profile_id: "prof-1",
      default_voice_binding_id: "bind-1",
      total_segment_count: 2,
      active_job: null,
      segments: [],
      preset_resolution_map: {},
    } as unknown as EditorStateResponse["snapshot"],
    segments: [
      {
        segment_id: "seg-1",
        document_id: docId,
        order_key: 1,
        previous_segment_id: null,
        next_segment_id: "seg-2",
        segment_kind: "speech",
        stem: "第一句",
        terminal_raw: "。",
        terminal_source: "original",
        text_language: "zh",
        render_version: version,
        render_asset_id: "asset-1",
        group_id: null,
        render_profile_id: "prof-1",
        voice_binding_id: "bind-1",
        render_status: "ready",
        segment_revision: version,
        effective_duration_samples: 1000,
        inference_override: {},
        risk_flags: [],
        assembled_audio_span: [0, 1000],
      },
      {
        segment_id: "seg-2",
        document_id: docId,
        order_key: 2,
        previous_segment_id: "seg-1",
        next_segment_id: null,
        segment_kind: "speech",
        stem: "第二句",
        terminal_raw: "。",
        terminal_source: "original",
        text_language: "zh",
        render_version: version,
        render_asset_id: "asset-2",
        group_id: null,
        render_profile_id: "prof-1",
        voice_binding_id: "bind-1",
        render_status: "ready",
        segment_revision: version,
        effective_duration_samples: 1000,
        inference_override: {},
        risk_flags: [],
        assembled_audio_span: [1000, 2000],
      },
    ] as unknown as EditorStateResponse["segments"],
    edges: [
      {
        edge_id: "edge-1-2",
        document_id: docId,
        left_segment_id: "seg-1",
        right_segment_id: "seg-2",
        pause_duration_seconds: 0.3,
        boundary_strategy: "crossfade",
        boundary_strategy_locked: false,
        effective_boundary_strategy: "crossfade",
        pause_sample_count: 7200,
        boundary_sample_count: 100,
        edge_status: "ready",
        edge_version: version,
      },
    ] as unknown as EditorStateResponse["edges"],
    groups: [],
    render_profiles: [
      {
        render_profile_id: "prof-1",
        scope: "session",
        name: "default",
        speed: 1.0,
        top_k: 15,
        top_p: 1.0,
        temperature: 1.0,
        noise_scale: 0.35,
        reference_audio_path: null,
        reference_text: null,
        reference_language: null,
        extra_overrides: {},
      },
    ] as unknown as EditorStateResponse["render_profiles"],
    voice_bindings: [
      {
        voice_binding_id: "bind-1",
        scope: "session",
        voice_id: "demo",
        model_key: "demo",
        sovits_path: null,
        gpt_path: null,
        speaker_meta: {},
      },
    ] as unknown as EditorStateResponse["voice_bindings"],
    timeline: null,
    history: {
      can_undo: version > 1,
      can_redo: false,
      undo_label: version > 1 ? "上一版" : null,
      redo_label: null,
      cursor: version,
      depth: version,
    },
    active_job: null,
    checkpoint: null,
    checkpoint_working_snapshot: null,
    playback_coverage: "complete",
  };
}

export function createMockDeps(initialState: EditorStateResponse = makeReadyState()): WorkspaceEditorDeps {
  return {
    api: {
      getEditorState: vi.fn().mockResolvedValue(initialState),
      applyChanges: vi.fn().mockResolvedValue({
        document_version: (initialState.document_version ?? 1) + 1,
        id_mapping: {},
        job: null,
        snapshot: null,
        history: { can_undo: true, can_redo: false, undo_label: "应用", redo_label: null, cursor: 2, depth: 2 },
      }),
      rerenderSegment: vi.fn(),
      undoEditSession: vi.fn(),
      redoEditSession: vi.fn(),
      resumeRenderJob: vi.fn(),
      materializeCheckpoint: vi.fn(),
      deleteSession: vi.fn().mockResolvedValue(undefined),
      getEditorOperationReceipt: vi.fn(),
      resolveEditorOperation: vi.fn(),
    },
    runtime: {
      trackJob: vi.fn(),
      waitForJobTerminal: vi.fn().mockResolvedValue("completed"),
      clearPausedCheckpointState: vi.fn(),
      resetSessionRuntime: vi.fn(),
      installRecoverableCheckpoint: vi.fn(),
    },
    playback: {
      pause: vi.fn(),
      seekToSegment: vi.fn().mockReturnValue(true),
      play: vi.fn(),
    },
    persistence: {
      saveSnapshot: vi.fn(),
      readCompatibleSnapshot: vi.fn().mockReturnValue(null),
      clearSnapshot: vi.fn(),
    },
    isReadOnly: () => false,
    createRequestId: () => "req-fixed-1",
  };
}

describe("useWorkspaceEditor (local editing, history, autoplay, voiceEpoch)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("打字 500ms 合并为一条历史检查点，滑块手势一轮只记一条", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    editor.updateSegmentText("seg-1", "第一句A");
    editor.updateSegmentText("seg-1", "第一句AB");
    editor.updateSegmentText("seg-1", "第一句ABC");
    expect(editor.canUndoLocal.value).toBe(false);

    vi.advanceTimersByTime(TYPING_HISTORY_DEBOUNCE_MS);
    expect(editor.canUndoLocal.value).toBe(true);
    expect(editor.doc.value.undoStack).toHaveLength(1);

    editor.beginSliderGesture("调节语速");
    editor.patchSegmentsConfig(["seg-1"], { renderProfilePatch: { speed: 1.1 } }, { inSliderGesture: true });
    editor.patchSegmentsConfig(["seg-1"], { renderProfilePatch: { speed: 1.2 } }, { inSliderGesture: true });
    editor.patchSegmentsConfig(["seg-1"], { renderProfilePatch: { speed: 1.3 } }, { inSliderGesture: true });
    editor.commitSliderGesture();
    expect(editor.doc.value.undoStack).toHaveLength(2);

    await editor.undo();
    expect(editor.segments.value[0].renderProfileOverride).toBeNull();
    await editor.undo();
    expect(editor.segments.value[0].text).toBe("第一句。");
  });

  it("单击立即选中且 200ms 后自动播放；关闭自动播放不 seek，切布局取消定时器", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    editor.selectSegment("seg-1");
    expect(editor.selection.value).toEqual({ kind: "segments", uids: ["seg-1"], primaryUid: "seg-1" });
    expect(deps.playback.seekToSegment).not.toHaveBeenCalled();

    vi.advanceTimersByTime(AUTOPLAY_SELECT_DELAY_MS);
    expect(deps.playback.seekToSegment).toHaveBeenCalledWith("seg-1");
    expect(deps.playback.play).toHaveBeenCalledTimes(1);

    // 切布局取消自动播放定时器
    editor.selectSegment("seg-2");
    editor.switchLayoutMode("composition");
    vi.advanceTimersByTime(AUTOPLAY_SELECT_DELAY_MS);
    expect(deps.playback.seekToSegment).toHaveBeenCalledTimes(1);

    // 关闭自动播放后单击不挪播放头
    editor.setAutoPlayEnabled(false);
    editor.selectSegment("seg-2");
    vi.advanceTimersByTime(AUTOPLAY_SELECT_DELAY_MS);
    expect(deps.playback.seekToSegment).toHaveBeenCalledTimes(1);

    // 全选所有段不触发自动播放
    editor.setAutoPlayEnabled(true);
    editor.selectAllSegments();
    expect(editor.selection.value).toEqual({
      kind: "segments",
      uids: ["seg-1", "seg-2"],
      primaryUid: "seg-2",
    });
    vi.advanceTimersByTime(AUTOPLAY_SELECT_DELAY_MS);
    expect(deps.playback.seekToSegment).toHaveBeenCalledTimes(1);
  });

  it("异步音色解析过期 voiceEpoch 拒绝写回", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    const epoch1 = editor.bumpVoiceEpoch();
    editor.bumpVoiceEpoch(); // 模拟更新的音色切换

    const applied = editor.patchSegmentsConfig(
      ["seg-1"],
      { voiceBindingPatch: { voice_id: "old-voice" } },
      { expectedVoiceEpoch: epoch1 },
    );
    expect(applied).toBe(false);
    expect(editor.segments.value[0].bindingOverride).toBeNull();
  });

  it("单脏边 300ms 自动同步，Undo 取消旧定时器", async () => {
    const state1 = makeReadyState(1, 1);
    const state2 = makeReadyState(2, 1);
    state2.edges[0].pause_duration_seconds = 0.7;
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(state2);

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    // 改停顿后立即 Undo -> 取消旧定时器，不发请求
    editor.patchEdge(edgePairKey("seg-1", "seg-2"), { pauseDurationSeconds: 0.7 });
    await editor.undo();
    vi.advanceTimersByTime(EDGE_AUTOSYNC_DEBOUNCE_MS + 50);
    expect(deps.api.applyChanges).not.toHaveBeenCalled();

    // 再次改停顿并等待 300ms -> 触发 edge_syncing 同步提交
    editor.patchEdge(edgePairKey("seg-1", "seg-2"), { pauseDurationSeconds: 0.7 });
    await vi.advanceTimersByTimeAsync(EDGE_AUTOSYNC_DEBOUNCE_MS + 10);
    expect(deps.api.applyChanges).toHaveBeenCalledTimes(1);
    expect(editor.hasPendingChanges.value).toBe(false);
  });

  it("仅删掉句末标点不触发待重推理，失焦退出编辑态自动补回句末标点且不留冗余撤销步", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    // 场景 1：仅删掉句末句号，即使超过防抖窗口也不产生待重推理变更，失焦自动恢复原句末标点
    editor.startEditingSegment("seg-1");
    editor.updateSegmentText("seg-1", "第一句");
    expect(editor.hasPendingChanges.value).toBe(false);
    vi.advanceTimersByTime(600);
    expect(editor.hasPendingChanges.value).toBe(false);

    editor.stopEditingSegment();
    expect(editor.segments.value[0].text).toBe("第一句。");
    expect(editor.hasPendingChanges.value).toBe(false);
    expect(editor.canUndoLocal.value).toBe(false);

    // 场景 2：改动正文且忘记写句末标点，失焦自动按语种补全句号并保留待重推理状态
    editor.startEditingSegment("seg-2");
    editor.updateSegmentText("seg-2", "改成新句子");
    editor.stopEditingSegment();
    expect(editor.segments.value[1].text).toBe("改成新句子。");
    expect(editor.hasPendingChanges.value).toBe(true);
    expect(editor.canUndoLocal.value).toBe(true);
  });

  it("重推理期间按 SSE 逐段实时更新生成中与已完成状态，而不是等作业结束一起更新", async () => {
    const state1 = makeReadyState(1, 1);
    const state2 = makeReadyState(2, 2);
    state2.segments[0].stem = "改第一句";
    state2.segments[0].render_asset_id = "asset-1-v2";
    state2.segments[1].stem = "改第二句";
    state2.segments[1].render_asset_id = "asset-2-v2";

    let emitEvent:
      | ((event: { type: any; payload: any; jobId: string | null }) => void)
      | null = null;
    let resolveTerminal!: (status: "completed" | "failed" | "paused" | "cancelled_partial") => void;

    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(state2);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockResolvedValue({
      document_version: 2,
      id_mapping: {},
      job: {
        job_id: "job-stream",
        document_id: "doc-1",
        status: "queued",
        progress: 0,
        message: "queued",
        cancel_requested: false,
        pause_requested: false,
        updated_at: new Date().toISOString(),
      },
      snapshot: null,
      history: null,
    });
    deps.runtime.onRenderJobEvent = vi.fn((listener) => {
      emitEvent = listener;
      return () => {
        emitEvent = null;
      };
    });
    deps.runtime.waitForJobTerminal = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveTerminal = resolve;
        }),
    );

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.updateSegmentText("seg-1", "改第一句。");
    editor.updateSegmentText("seg-2", "改第二句。");
    const submitPromise = editor.submitApplyChanges();
    await vi.waitFor(() => expect(emitEvent).not.toBeNull());

    // 第 1 段开始推理 -> 仅第 1 段显示 rendering
    emitEvent!({
      jobId: "job-stream",
      type: "job_state_changed",
      payload: {
        job_id: "job-stream",
        status: "rendering",
        phase: "rendering_segments",
        current_segment_id: "seg-1",
      },
    });
    expect(editor.segments.value[0].audioState).toBe("rendering");
    expect(editor.segments.value[1].audioState).toBe("ready");

    // 第 1 段完成 -> 第 1 段立即更新为新资产并标为流式已完成，第 2 段接续 rendering
    emitEvent!({
      jobId: "job-stream",
      type: "segment_completed",
      payload: {
        segment_id: "seg-1",
        order_key: 1,
        render_asset_id: "asset-1-v2",
        render_status: "ready",
        effective_duration_samples: 1500,
      },
    });
    emitEvent!({
      jobId: "job-stream",
      type: "job_state_changed",
      payload: {
        job_id: "job-stream",
        status: "rendering",
        phase: "rendering_segments",
        current_segment_id: "seg-2",
      },
    });
    expect(editor.segments.value[0].audioState).toBe("ready");
    expect(editor.segments.value[0].renderAssetId).toBe("asset-1-v2");
    expect(editor.streamingCompletedByUid.value["seg-1"]).toBeTruthy();
    expect(editor.segments.value[1].audioState).toBe("rendering");
    expect(editor.streamingCompletedByUid.value["seg-2"]).toBeUndefined();

    // 作业终态收敛后清理流式临时覆盖态并同步正式基线
    resolveTerminal("completed");
    expect(await submitPromise).toBe(true);
    expect(editor.streamingCompletedByUid.value).toEqual({});
    expect(editor.streamingRenderingUid.value).toBeNull();
    expect(editor.segments.value[1].renderAssetId).toBe("asset-2-v2");
  });
});
