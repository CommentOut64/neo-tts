import { describe, expect, it, vi } from "vitest";
import { createWorkspaceEditor } from "../src/composables/useWorkspaceEditor";
import { createMockDeps, makeReadyState } from "./useWorkspaceEditor.test";

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe("useWorkspaceEditor transactions & finite reconciliation", () => {
  it("首 await 前占锁，重复主提交直接拒绝；完整提交清 Layer 1 并保留 id_mapping uid", async () => {
    const state1 = makeReadyState(1, 1);
    const state2 = makeReadyState(2, 1);
    const applyDeferred = createDeferred<any>();
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(state2);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockReturnValueOnce(applyDeferred.promise);

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.updateSegmentText("seg-1", "改过的第一句。");

    const p1 = editor.submitApplyChanges();
    expect(editor.txState.value).toBe("applying");
    // 并发第二次提交在首 await 前已被拒绝
    const p2 = editor.submitApplyChanges();
    expect(await p2).toBe(false);
    expect(deps.api.applyChanges).toHaveBeenCalledTimes(1);

    applyDeferred.resolve({
      document_version: 2,
      id_mapping: {},
      job: { job_id: "job-1", document_id: "doc-1", status: "queued", progress: 0, message: "" },
      snapshot: null,
      history: state2.history,
    });

    expect(await p1).toBe(true);
    expect(editor.txState.value).toBe("idle");
    expect(editor.canUndoLocal.value).toBe(false);
    expect(deps.runtime.trackJob).toHaveBeenCalledWith(
      expect.objectContaining({ job_id: "job-1" }),
      expect.objectContaining({ refreshSessionOnTerminal: false }),
    );
  });

  it("普通 failed 作业且版本未变时保留本地修改与 Layer 1 历史", async () => {
    const state1 = makeReadyState(1, 1);
    const deps = createMockDeps(state1);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      document_version: 2,
      id_mapping: {},
      job: { job_id: "job-fail", document_id: "doc-1", status: "queued", progress: 0, message: "" },
      snapshot: null,
      history: state1.history,
    });
    (deps.runtime.waitForJobTerminal as ReturnType<typeof vi.fn>).mockResolvedValueOnce("failed");

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.insertSegmentAfter("seg-1", "新增内容");
    expect(editor.canUndoLocal.value).toBe(true);

    const ok = await editor.submitApplyChanges();
    expect(ok).toBe(false);
    expect(editor.txState.value).toBe("idle");
    expect(editor.segments.value).toHaveLength(3);
    expect(editor.canUndoLocal.value).toBe(true);
  });

  it("paused (路线 A) 只读展示，resume failed 保持暂停只读，abandon 调用后端物化并解锁", async () => {
    const state1 = makeReadyState(1, 1);
    const pausedState = makeReadyState(2, 1);
    pausedState.segments = [state1.segments[0]];
    pausedState.checkpoint = {
      checkpoint_id: "cp-1",
      document_id: "doc-1",
      job_id: "job-paused",
      document_version: 2,
      head_snapshot_id: "snap-2",
      timeline_manifest_id: "tl-2",
      working_snapshot_id: "work-2",
      next_segment_cursor: 1,
      completed_segment_ids: ["seg-1"],
      remaining_segment_ids: ["seg-2"],
      status: "paused",
      resume_token: "rt-1",
      updated_at: "2026-12-07T00:00:00Z",
    };
    pausedState.checkpoint_working_snapshot = {
      snapshot_id: "work-2",
      document_id: "doc-1",
      document_version: 2,
      default_render_profile_id: "prof-1",
      default_voice_binding_id: "bind-1",
      segments: state1.segments,
      edges: state1.edges,
      groups: [],
      render_profiles: state1.render_profiles,
      voice_bindings: state1.voice_bindings,
      preset_resolution_map: {},
    };
    const materializedState = makeReadyState(3, 1);
    materializedState.segments[1].render_status = "pending";
    materializedState.segments[1].render_asset_id = null;

    const deps = createMockDeps(pausedState);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(pausedState)
      .mockResolvedValueOnce(materializedState);
    (deps.api.resumeRenderJob as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      job_id: "job-resume-fail",
      document_id: "doc-1",
      status: "queued",
      progress: 0,
      message: "",
    });
    (deps.runtime.waitForJobTerminal as ReturnType<typeof vi.fn>).mockResolvedValueOnce("failed");
    (deps.api.materializeCheckpoint as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      document_id: "doc-1",
      document_version: 3,
      head_snapshot_id: "snap-3",
      timeline_manifest_id: "tl-3",
      playback_coverage: "partial",
      ready_segment_count: 1,
      pending_segment_count: 1,
      history: materializedState.history,
    });

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    expect(editor.activePausedCheckpoint.value?.checkpoint_id).toBe("cp-1");
    expect(editor.canWriteLocal.value).toBe(false); // 暂停态只读
    expect(editor.segments.value).toHaveLength(2); // 完整工作快照展示

    // resume failed 回到暂停态继续只读
    const resumed = await editor.resumeCheckpoint();
    expect(resumed).toBe(false);
    expect(editor.activePausedCheckpoint.value?.checkpoint_id).toBe("cp-1");
    expect(editor.canWriteLocal.value).toBe(false);

    // 显式放弃续跑 -> 调用后端物化并解锁
    const abandoned = await editor.abandonPausedCheckpoint();
    expect(abandoned).toBe(true);
    expect(deps.api.materializeCheckpoint).toHaveBeenCalledTimes(1);
    expect(deps.runtime.clearPausedCheckpointState).toHaveBeenCalledTimes(1);
    expect(editor.activePausedCheckpoint.value).toBeNull();
    expect(editor.canWriteLocal.value).toBe(true);
    expect(editor.segments.value[1].serverId).toBe("seg-2");
  });

  it("cancelled_partial (路线 B) 在同一顶层事务内自动调用物化，保留 serverId", async () => {
    const state1 = makeReadyState(1, 1);
    const cancelledState = makeReadyState(2, 1);
    cancelledState.segments = [state1.segments[0]];
    cancelledState.checkpoint = {
      checkpoint_id: "cp-cancel",
      document_id: "doc-1",
      job_id: "job-cancel",
      document_version: 2,
      head_snapshot_id: "snap-2",
      timeline_manifest_id: "tl-2",
      working_snapshot_id: "work-2",
      next_segment_cursor: 1,
      completed_segment_ids: ["seg-1"],
      remaining_segment_ids: ["seg-2"],
      status: "cancelled_partial",
      resume_token: null,
      updated_at: "2026-12-07T00:00:00Z",
    };
    const materializedState = makeReadyState(3, 1);

    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(cancelledState)
      .mockResolvedValueOnce(materializedState);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      document_version: 2,
      id_mapping: {},
      job: { job_id: "job-cancel", document_id: "doc-1", status: "queued", progress: 0, message: "" },
      snapshot: null,
      history: state1.history,
    });
    (deps.runtime.waitForJobTerminal as ReturnType<typeof vi.fn>).mockResolvedValueOnce("cancelled_partial");
    (deps.api.materializeCheckpoint as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      document_id: "doc-1",
      document_version: 3,
      head_snapshot_id: "snap-3",
      timeline_manifest_id: "tl-3",
      playback_coverage: "partial",
      ready_segment_count: 1,
      pending_segment_count: 1,
      history: materializedState.history,
    });

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.updateSegmentText("seg-1", "修改");

    const ok = await editor.submitApplyChanges();
    expect(ok).toBe(true);
    expect(deps.api.materializeCheckpoint).toHaveBeenCalledTimes(1);
    expect(editor.txState.value).toBe("idle");
    expect(editor.segments.value[1].serverId).toBe("seg-2");
  });

  it("响应丢失时仅查回执一次；404 时调用原子封口一次；封口失败锁定 reconcile_needed", async () => {
    const state1 = makeReadyState(1, 1);
    const deps = createMockDeps(state1);
    (deps.api.applyChanges as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error("Network Error"));
    (deps.api.getEditorOperationReceipt as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce({ response: { status: 404 } })
      .mockRejectedValueOnce({ response: { status: 404 } });
    (deps.api.resolveEditorOperation as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce(new Error("Timeout"))
      .mockResolvedValueOnce({
        client_request_id: "req-fixed-1",
        action: "apply_changes",
        fingerprint: "fp",
        status: "finished",
        outcome: "not_applied",
        id_mapping: {},
        committed: false,
      });

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.updateSegmentText("seg-1", "断网修改");

    const ok = await editor.submitApplyChanges();
    expect(ok).toBe(false);
    expect(deps.api.getEditorOperationReceipt).toHaveBeenCalledTimes(1);
    expect(deps.api.resolveEditorOperation).toHaveBeenCalledTimes(1);
    expect(editor.txState.value).toBe("reconcile_needed");
    expect(editor.canWriteLocal.value).toBe(false);

    // 用户手动触发 reconcileNow -> 重做有限流程并封口成功解锁
    const recovered = await editor.reconcileNow();
    expect(recovered).toBe(true);
    expect(editor.txState.value).toBe("idle");
    expect(editor.canWriteLocal.value).toBe(true);
    expect(editor.segments.value[0].text).toBe("断网修改。");
  });
});
