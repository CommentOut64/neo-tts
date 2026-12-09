import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createWorkspaceEditor } from "../src/composables/useWorkspaceEditor";
import {
  AUTOPLAY_SELECT_DELAY_MS,
  EDGE_AUTOSYNC_DEBOUNCE_MS,
} from "../src/types/workspaceEditor";
import { edgePairKey } from "../src/utils/workspaceDocKernel";
import { createMockDeps, makeReadyState } from "./useWorkspaceEditor.test";

describe("useWorkspaceEditor audit invariants (F1-F11)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("F1: 组合多段文本更新以单次工作态与单条历史原子发布", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    const changed = editor.updateMultipleSegmentsText([
      { idOrUid: "seg-1", text: "改第一句。" },
      { idOrUid: "seg-2", text: "改第二句。" },
    ]);
    expect(changed).toBe(true);
    expect(editor.segments.value.map((s) => s.text)).toEqual(["改第一句。", "改第二句。"]);
    expect(editor.doc.value.undoStack).toHaveLength(1);

    await editor.undo();
    expect(editor.segments.value.map((s) => s.text)).toEqual(["第一句。", "第二句。"]);
  });

  it("F2: 存在本地未提交修改时，禁止跨层调用后端 redo/undo 覆盖工作态", async () => {
    const state = makeReadyState(2, 2);
    state.history = {
      can_undo: true,
      can_redo: true,
      current_index: 1,
      total_entries: 3,
      undo_label: "上一步",
      redo_label: "下一步",
    };
    const deps = createMockDeps(state);
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    // 产生本地修改后，旧后端 redo 不可用且不会覆盖本地工作态
    editor.updateSegmentText("seg-1", "本地新改写。");
    expect(editor.canRedo.value).toBe(false);
    const redoOk = await editor.redo();
    expect(redoOk).toBe(false);
    expect(deps.api.redoEditSession).not.toHaveBeenCalled();
    expect(editor.segments.value[0].text).toBe("本地新改写。");

    // 模拟恢复草稿后（无本地 undo 栈但有本地差值），undo 同样不得跨层覆盖草稿
    const exported = editor.exportDraftDiff()!;
    editor.restoreDraftDiff(exported);
    expect(editor.canUndoLocal.value).toBe(false);
    expect(editor.hasPendingChanges.value).toBe(true);
    expect(editor.canUndo.value).toBe(false);
    const undoOk = await editor.undo();
    expect(undoOk).toBe(false);
    expect(deps.api.undoEditSession).not.toHaveBeenCalled();
    expect(editor.segments.value[0].text).toBe("本地新改写。");
  });

  it("F3: 迟到的被动水合响应不得覆盖请求期间的新本地编辑", async () => {
    const initialState = makeReadyState(1, 1);
    const staleLaterState = makeReadyState(2, 1);
    let resolveDelayedGet!: (val: ReturnType<typeof makeReadyState>) => void;
    const delayedPromise = new Promise<ReturnType<typeof makeReadyState>>((resolve) => {
      resolveDelayedGet = resolve;
    });

    const deps = createMockDeps(initialState);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(initialState)
      .mockReturnValueOnce(delayedPromise);

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    const pendingHydrate = editor.hydrateFromSession();
    // 在迟到 GET 返回前用户进行了本地编辑
    editor.updateSegmentText("seg-1", "用户输入的新内容。");
    resolveDelayedGet(staleLaterState);
    await pendingHydrate;

    expect(editor.segments.value[0].text).toBe("用户输入的新内容。");
    expect(editor.hasPendingChanges.value).toBe(true);
  });

  it("F4: accepted 回执遇到已失败且 active_job 缺失的作业时保留本地工作态与 Layer 1 历史", async () => {
    const state = makeReadyState(1, 1);
    const deps = createMockDeps(state);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error("network drop"));
    (deps.api.getEditorOperationReceipt as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      client_request_id: "req-f4",
      action: "apply_changes",
      status: "accepted",
      outcome: null,
      committed: false,
      job_id: "job-failed-gone",
      id_mapping: {},
    });
    deps.api.getRenderJob = vi.fn().mockResolvedValueOnce({
      job_id: "job-failed-gone",
      document_id: "doc-1",
      status: "failed",
      progress: 0,
      message: "推理异常",
    });

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.updateSegmentText("seg-1", "待提交的新文本。");
    editor.flushAllPendingHistory();

    await editor.submitApplyChanges();
    expect(editor.segments.value[0].text).toBe("待提交的新文本。");
    expect(editor.hasPendingChanges.value).toBe(true);
    expect(editor.canUndoLocal.value).toBe(true);
    expect(editor.txState.value).toBe("idle");
  });

  it("F5: 滑块手势期间仅产生一条历史，且边停顿 300ms 自动同步在手势结束后启动", async () => {
    const state1 = makeReadyState(1, 1);
    const state2 = makeReadyState(2, 1);
    state2.edges[0].pause_duration_seconds = 0.85;
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(state2);

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    const key = edgePairKey("seg-1", "seg-2");

    editor.beginSliderGesture("调整段间停顿");
    editor.patchEdge(key, { pauseDurationSeconds: 0.5 });
    editor.patchEdge(key, { pauseDurationSeconds: 0.7 });
    editor.patchEdge(key, { pauseDurationSeconds: 0.85 });

    // 手势尚未结束，即使停留超过 300ms 也不应提前触发自动同步
    await vi.advanceTimersByTimeAsync(EDGE_AUTOSYNC_DEBOUNCE_MS + 200);
    expect(deps.api.applyChanges).not.toHaveBeenCalled();

    // 结束手势：结算为唯一一条撤销记录并开始 300ms 倒计时
    editor.commitSliderGesture();
    expect(editor.doc.value.undoStack).toHaveLength(1);
    await vi.advanceTimersByTimeAsync(EDGE_AUTOSYNC_DEBOUNCE_MS + 20);
    expect(deps.api.applyChanges).toHaveBeenCalledTimes(1);
  });

  it("F6: undo 移除新增段后自动裁剪失效选区回 global", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    const insertedUid = editor.insertSegmentAfter("seg-2", "临时新增段。");
    expect(insertedUid).toBeTruthy();
    expect(editor.selection.value).toEqual({
      kind: "segments",
      uids: [insertedUid],
      primaryUid: insertedUid,
    });

    await editor.undo();
    expect(editor.selection.value).toEqual({ kind: "global" });
  });

  it("F7: 存在空白分段时阻止提交、给出错误提示并定位首个空白段", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    editor.updateSegmentText("seg-2", "   ");
    const ok = await editor.submitApplyChanges();
    expect(ok).toBe(false);
    expect(deps.api.applyChanges).not.toHaveBeenCalled();
    expect(editor.lastError.value).toContain("空白分段");
    expect(editor.selection.value).toEqual({
      kind: "segments",
      uids: ["seg-2"],
      primaryUid: "seg-2",
    });
  });

  it("F8: 组合编辑态激活期间选中段落不触发自动播放", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    editor.setCompositionEditing(true);
    editor.selectSegment("seg-1", { autoPlay: true });
    vi.advanceTimersByTime(AUTOPLAY_SELECT_DELAY_MS + 50);
    expect(deps.playback.seekToSegment).not.toHaveBeenCalled();
    expect(deps.playback.play).not.toHaveBeenCalled();
  });

  it("F11: 存在未提交修改时协调层 randomDraw 入口直接拒绝", async () => {
    const deps = createMockDeps();
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    editor.updateSegmentText("seg-2", "未提交文本。");
    const ok = await editor.randomDraw("seg-1");
    expect(ok).toBe(false);
    expect(deps.api.rerenderSegment).not.toHaveBeenCalled();
  });

  it("R1: 有限对账中 failed 作业遇到版本变化时绝不递归查回执，保留工作态并锁定 reconcile_needed", async () => {
    const state1 = makeReadyState(1, 1);
    const stateDifferentVersion = makeReadyState(2, 2);
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValue(stateDifferentVersion);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error("network drop"));
    (deps.api.getEditorOperationReceipt as ReturnType<typeof vi.fn>).mockResolvedValue({
      client_request_id: "req-r1",
      action: "apply_changes",
      status: "accepted",
      outcome: null,
      committed: false,
      job_id: "job-r1-failed",
      id_mapping: {},
    });
    deps.api.getRenderJob = vi.fn().mockResolvedValue({
      job_id: "job-r1-failed",
      document_id: "doc-1",
      status: "failed",
      progress: 0,
      message: "推理失败",
    });

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.updateSegmentText("seg-1", "本地未提交文本。");
    editor.flushAllPendingHistory();

    const ok = await editor.submitApplyChanges();
    expect(ok).toBe(false);
    // 严格只查询一次回执，不存在递归请求链
    expect(deps.api.getEditorOperationReceipt).toHaveBeenCalledTimes(1);
    expect(editor.txState.value).toBe("reconcile_needed");
    expect(editor.segments.value[0].text).toBe("本地未提交文本。");
    expect(editor.canUndoLocal.value).toBe(true);
  });

  it("R2: 作业查询失败时不得凭任意版本差异推断本请求成功并清空本地工作态", async () => {
    const state1 = makeReadyState(1, 1);
    const stateOtherVersion = makeReadyState(3, 5);
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValue(stateOtherVersion);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error("network drop"));
    (deps.api.getEditorOperationReceipt as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      client_request_id: "req-r2",
      action: "apply_changes",
      status: "accepted",
      outcome: null,
      committed: false,
      job_id: "job-r2-missing",
      id_mapping: {},
    });
    deps.api.getRenderJob = vi.fn().mockRejectedValueOnce(new Error("404 job gone"));

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.updateSegmentText("seg-1", "绝不可被误清的文本。");
    editor.flushAllPendingHistory();

    const ok = await editor.submitApplyChanges();
    expect(ok).toBe(false);
    expect(editor.txState.value).toBe("reconcile_needed");
    expect(editor.segments.value[0].text).toBe("绝不可被误清的文本。");
    expect(editor.hasPendingChanges.value).toBe(true);
    expect(editor.canUndoLocal.value).toBe(true);
  });

  it("R3: 423 触发只读降级回调并保留本地修改；409 活动作业自动接管；409 版本冲突不覆盖本地脏工作态", async () => {
    // 1. 423 模型锁定 -> 触发 onReadOnlyLocked 且保留本地修改
    const onReadOnlyLocked = vi.fn();
    const deps423 = createMockDeps();
    deps423.onReadOnlyLocked = onReadOnlyLocked;
    (deps423.api.applyChanges as ReturnType<typeof vi.fn>).mockRejectedValueOnce(
      Object.assign(new Error("模型缺失或锁定"), { status: 423 }),
    );
    const editor423 = createWorkspaceEditor(deps423);
    await editor423.hydrateFromSession();
    editor423.updateSegmentText("seg-1", "423 保留文本。");
    editor423.flushAllPendingHistory();

    const ok423 = await editor423.submitApplyChanges();
    expect(ok423).toBe(false);
    expect(onReadOnlyLocked).toHaveBeenCalledTimes(1);
    expect(editor423.segments.value[0].text).toBe("423 保留文本。");
    expect(editor423.txState.value).toBe("idle");

    // 2. 409 存在活动作业 -> 自动调用 runtime.trackJob 接管，同时保留本地修改
    const state1 = makeReadyState(1, 1);
    const stateWithActiveJob = makeReadyState(2, 1);
    stateWithActiveJob.active_job = {
      job_id: "job-active-409",
      document_id: "doc-1",
      status: "rendering",
      progress: 0.4,
      message: "正在生成",
    };
    const deps409Job = createMockDeps(state1);
    (deps409Job.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(stateWithActiveJob);
    (deps409Job.api.applyChanges as ReturnType<typeof vi.fn>).mockRejectedValueOnce(
      Object.assign(new Error("已有活动作业"), { status: 409 }),
    );
    const editor409Job = createWorkspaceEditor(deps409Job);
    await editor409Job.hydrateFromSession();
    editor409Job.updateSegmentText("seg-1", "409 活动作业保留文本。");
    editor409Job.flushAllPendingHistory();

    const ok409Job = await editor409Job.submitApplyChanges();
    expect(ok409Job).toBe(false);
    expect(deps409Job.runtime.trackJob).toHaveBeenCalledWith(
      stateWithActiveJob.active_job,
      { refreshSessionOnTerminal: false },
    );
    expect(editor409Job.segments.value[0].text).toBe("409 活动作业保留文本。");
    expect(editor409Job.hasPendingChanges.value).toBe(true);

    // 3. 409 版本冲突且有本地修改 -> 绝不覆盖本地工作态，保留 Layer 1 并提示冲突
    const stateConflict = makeReadyState(3, 2);
    const deps409Ver = createMockDeps(state1);
    (deps409Ver.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(stateConflict);
    (deps409Ver.api.applyChanges as ReturnType<typeof vi.fn>).mockRejectedValueOnce(
      Object.assign(new Error("version conflict"), { status: 409 }),
    );
    const editor409Ver = createWorkspaceEditor(deps409Ver);
    await editor409Ver.hydrateFromSession();
    editor409Ver.updateSegmentText("seg-1", "409 版本冲突保留文本。");
    editor409Ver.flushAllPendingHistory();

    const ok409Ver = await editor409Ver.submitApplyChanges();
    expect(ok409Ver).toBe(false);
    expect(editor409Ver.segments.value[0].text).toBe("409 版本冲突保留文本。");
    expect(editor409Ver.canUndoLocal.value).toBe(true);
    expect(editor409Ver.lastError.value).toContain("409");
  });
});
