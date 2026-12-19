import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createWorkspaceEditor } from "../src/composables/useWorkspaceEditor";
import { EDGE_AUTOSYNC_DEBOUNCE_MS } from "../src/types/workspaceEditor";
import { edgePairKey } from "../src/utils/workspaceDocKernel";
import { createMockDeps, makeReadyState } from "./useWorkspaceEditor.test";

describe("Single-step applyChanges & debounced edge pause auto-sync (Phase 5)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("改文本 + 改参数无需先提交参数，主提交单步直通 applyChanges", async () => {
    const state1 = makeReadyState(1, 1);
    const state2 = makeReadyState(2, 1);
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(state2);

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    editor.updateSegmentText("seg-1", "改过的第一句。");
    editor.patchSegmentsConfig(["seg-1"], { renderProfilePatch: { speed: 1.25 } });

    expect(editor.hasPendingTextChanges.value).toBe(true);
    expect(editor.hasPendingParamChanges.value).toBe(true);

    const ok = await editor.submitApplyChanges();
    expect(ok).toBe(true);
    expect(deps.api.applyChanges).toHaveBeenCalledTimes(1);
    expect(deps.api.applyChanges).toHaveBeenCalledWith(
      expect.objectContaining({
        document_id: "doc-1",
        base_document_version: 1,
        segment_ops: [
          expect.objectContaining({
            op: "update",
            segment_id: "seg-1",
            text: "改过的第一句。",
            render_profile: { speed: 1.25 },
          }),
        ],
      }),
      expect.objectContaining({
        clientRequestId: "req-fixed-1",
        expectedStateRevision: 1,
      }),
    );
  });

  it("纯调段间停顿在 300ms 防抖后自动调用 applyChanges；有文本草稿时不触发独立边同步而是折入主提交", async () => {
    const state1 = makeReadyState(1, 1);
    const state2 = makeReadyState(2, 1);
    state2.edges[0].pause_duration_seconds = 0.75;
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(state2);

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    // 1. 有文本草稿时改停顿 -> 不发独立边请求
    editor.updateSegmentText("seg-1", "未提交文本");
    editor.patchEdge(edgePairKey("seg-1", "seg-2"), { pauseDurationSeconds: 0.75 });
    await vi.advanceTimersByTimeAsync(EDGE_AUTOSYNC_DEBOUNCE_MS + 50);
    expect(deps.api.applyChanges).not.toHaveBeenCalled();

    // 2. 撤销文本修改后，仅剩单脏边 -> 300ms 后自动同步
    editor.flushAllPendingHistory();
    await editor.undo(); // 撤销停顿
    await editor.undo(); // 撤销文本
    editor.patchEdge(edgePairKey("seg-1", "seg-2"), { pauseDurationSeconds: 0.75 });
    await vi.advanceTimersByTimeAsync(EDGE_AUTOSYNC_DEBOUNCE_MS + 50);
    expect(deps.api.applyChanges).toHaveBeenCalledTimes(1);
  });
});
