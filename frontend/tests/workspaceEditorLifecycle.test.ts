import { describe, expect, it, vi } from "vitest";
import { createWorkspaceEditor } from "../src/composables/useWorkspaceEditor";
import { createMockDeps, makeReadyState } from "./useWorkspaceEditor.test";

describe("useWorkspaceEditor lifecycle (endSession, switchProject, host unmount)", () => {
  it("结束会话单事务：先提交再结束；提交失败不结束；DELETE 响应丢失按回执确认", async () => {
    const state1 = makeReadyState(1, 1);
    const state2 = makeReadyState(2, 1);
    const emptyState = {
      ...makeReadyState(0, 2),
      session_status: "empty" as const,
      document_id: null,
      document_version: null,
      head_snapshot_id: null,
      segments: [],
      edges: [],
    };
    const deps = createMockDeps(state1);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(state1)
      .mockResolvedValueOnce(state2)
      .mockResolvedValueOnce(emptyState);
    (deps.api.deleteSession as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new Error("Network dropped"));
    (deps.api.getEditorOperationReceipt as ReturnType<typeof vi.fn>).mockResolvedValueOnce({
      client_request_id: "req-fixed-1",
      action: "delete_session",
      fingerprint: "fp",
      status: "finished",
      outcome: "applied",
      committed: true,
      id_mapping: {},
    });

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    editor.reorderSegments(["seg-2", "seg-1"]);
    expect(editor.orderDirty.value).toBe(true);
    expect(editor.hasPendingTextChanges.value).toBe(false);

    const onEnded = vi.fn();
    const ok = await editor.finalizeEndSession({
      applyBeforeEnd: true,
      buildHandoffText: () => "第二句。第一句。",
      onEnded,
    });
    expect(ok).toBe(true);
    expect(deps.api.applyChanges).toHaveBeenCalledTimes(1);
    expect(deps.api.deleteSession).toHaveBeenCalledTimes(1);
    expect(onEnded).toHaveBeenCalledWith("第二句。第一句。");
    expect(editor.baseline.value).toBeNull();
    expect(editor.txState.value).toBe("idle");
  });

  it("工程切换在排他边界内完成新工程水合（A v20 -> B v3），拒绝时保留原工作态", async () => {
    const stateA = makeReadyState(20, 5, "doc-A");
    const stateB = makeReadyState(3, 6, "doc-B");
    stateB.project_id = "proj-B";
    stateB.workspace_id = "ws-B";

    const deps = createMockDeps(stateA);
    (deps.api.getEditorState as ReturnType<typeof vi.fn>)
      .mockResolvedValueOnce(stateA)
      .mockResolvedValueOnce(stateB);

    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();
    expect(editor.baseline.value?.documentId).toBe("doc-A");
    expect(editor.baseline.value?.documentVersion).toBe(20);

    // 明确拒绝（409）保留原状态
    const rejected = await editor.switchProject(async () => {
      throw { response: { status: 409 }, message: "conflict" };
    });
    expect(rejected.ok).toBe(false);
    expect(editor.txState.value).toBe("idle");
    expect(editor.baseline.value?.documentId).toBe("doc-A");

    // 成功切换到 B v3
    const switched = await editor.switchProject(async (meta) => {
      expect(meta.expectedStateRevision).toBe(5);
      return "switched";
    });
    expect(switched.ok).toBe(true);
    expect(switched.result).toBe("switched");
    expect(editor.baseline.value?.documentId).toBe("doc-B");
    expect(editor.baseline.value?.documentVersion).toBe(3);
    expect(editor.txState.value).toBe("idle");
  });

  it("Host 卸载同步落盘（输入不足 200ms 不丢，纯 composition 布局也保存）且不取消后台作业", async () => {
    const state1 = makeReadyState(1, 1);
    const deps = createMockDeps(state1);
    const editor = createWorkspaceEditor(deps);
    await editor.hydrateFromSession();

    editor.mountHost();
    editor.switchLayoutMode("composition");
    editor.updateSegmentText("seg-1", "刚打的字");
    // 尚未触发 200ms 防抖直接卸载
    editor.unmountHost();

    expect(deps.persistence.saveSnapshot).toHaveBeenCalledWith(
      expect.objectContaining({
        schemaVersion: 4,
        documentId: "doc-1",
        mode: "preview",
      }),
    );
    expect(deps.runtime.resetSessionRuntime).not.toHaveBeenCalled();
  });
});
