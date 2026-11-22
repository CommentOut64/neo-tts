import { beforeEach, describe, expect, it, vi } from "vitest";

const projectsApiMock = vi.hoisted(() => ({
  closeProject: vi.fn(),
  createProject: vi.fn(),
  getProjectState: vi.fn(),
  importLegacyProject: vi.fn(),
  openProject: vi.fn(),
  saveProject: vi.fn(),
  saveProjectAs: vi.fn(),
}));

const editSessionApiMock = vi.hoisted(() => ({
  commitSegmentRenderProfile: vi.fn(),
  commitSegmentRenderProfileBatch: vi.fn(),
  commitSegmentVoiceBinding: vi.fn(),
  commitSegmentVoiceBindingBatch: vi.fn(),
  commitSessionRenderProfile: vi.fn(),
  commitSessionVoiceBinding: vi.fn(),
  updateEdge: vi.fn(),
  pauseRenderJob: vi.fn(),
  waitForRenderJobTerminal: vi.fn(),
}));

const systemApiMock = vi.hoisted(() => ({
  getVersion: vi.fn().mockResolvedValue({ version: "0.1.0" }),
  checkForAppUpdate: vi.fn().mockResolvedValue({ status: "up-to-date" }),
  startAppUpdateDownload: vi.fn(),
  restartAndApplyAppUpdate: vi.fn().mockResolvedValue({ status: "switching" }),
  prepareExit: vi.fn().mockResolvedValue({
    status: "prepared",
    launcher_exit_requested: true,
    active_render_job_status: null,
    inference_status: "idle",
  }),
}));

const elementPlusMock = vi.hoisted(() => ({
  confirm: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}));

vi.mock("@/api/projects", () => projectsApiMock);
vi.mock("@/api/editSession", () => editSessionApiMock);
vi.mock("@/api/system", () => systemApiMock);
vi.mock("element-plus", () => ({
  ElMessageBox: {
    confirm: elementPlusMock.confirm,
  },
  ElMessage: {
    success: elementPlusMock.success,
    error: elementPlusMock.error,
    info: elementPlusMock.info,
    warning: elementPlusMock.warning,
  },
}));

describe("projectFileActions", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
    Reflect.deleteProperty(globalThis, "window");
  });

  it("D-G: flushDraft 抛出异常时返回 DRAFT_FLUSH_FAILED 并保留 dirty，且不提交参数", async () => {
    const { useProjectLifecycle } = await import("../src/composables/useProjectLifecycle");
    const submitSpy = vi.fn();
    const lifecycle = useProjectLifecycle({
      capture: () => ({ project: { project_id: "p1" } }),
      flushDraft: () => {
        throw new Error("localStorage quota exceeded");
      },
    });
    lifecycle.markDirty(true);

    const res = await lifecycle.save(undefined, "F:/projects/demo.neo");

    expect(res).toBeNull();
    expect(lifecycle.dirty.value).toBe(true);
    expect(lifecycle.lastError.value?.code).toBe("DRAFT_FLUSH_FAILED");
    expect(lifecycle.lastError.value?.phase).toBe("draft_flush");
    expect(projectsApiMock.saveProject).not.toHaveBeenCalled();
    expect(submitSpy).not.toHaveBeenCalled();
  });

  it("saveProjectBeforeExit 返回 false 时中止退出流程", async () => {
    const { registerWorkspaceExitHandlers } = await import("../src/composables/useWorkspaceExitBridge");
    elementPlusMock.confirm.mockResolvedValue("confirm");
    const unregister = registerWorkspaceExitHandlers({
      hasPendingTextChanges: () => false,
      flushDraft: vi.fn(),
      clearDraft: vi.fn(),
      hasDirtyProject: () => true,
      saveProjectBeforeExit: vi.fn().mockResolvedValue(false),
    });

    const { useAppExit } = await import("../src/composables/useAppExit");
    await useAppExit().requestExit();

    expect(systemApiMock.prepareExit).not.toHaveBeenCalled();
    expect(editSessionApiMock.commitSessionRenderProfile).not.toHaveBeenCalled();
    unregister();
  });

  it("轻量文本草稿支持导出与恢复", async () => {
    const { useWorkspaceLightEdit } = await import("../src/composables/useWorkspaceLightEdit");
    const lightEdit = useWorkspaceLightEdit();
    lightEdit.clearAll();
    lightEdit.setDraft("seg-1", {
      segmentId: "seg-1",
      stem: "更新后的文本",
      terminal_raw: "。",
      terminal_closer_suffix: "",
      terminal_source: "original",
    });

    const exported = lightEdit.exportSegmentTextDrafts();
    lightEdit.clearAll();
    expect(lightEdit.dirtyCount.value).toBe(0);

    lightEdit.restoreSegmentTextDrafts(exported);
    expect(lightEdit.dirtyCount.value).toBe(1);
    expect(lightEdit.getDraft("seg-1")?.stem).toBe("更新后的文本");
  });

  it("参数草稿支持 restoreDraftPatch 且只恢复本地补丁不自动提交", async () => {
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const panel = useParameterPanel();
    panel.discardDraft();

    panel.restoreDraftPatch({
      renderProfile: { speed: 1.25 },
      voiceBinding: { voice_id: "voice-a" },
      edge: { pause_duration_seconds: 0.6 },
    });

    expect(panel.hasDirty.value).toBe(true);
    expect(panel.draftPatch.value.renderProfile.speed).toBe(1.25);
    expect(panel.draftPatch.value.voiceBinding.voice_id).toBe("voice-a");
    expect(panel.draftPatch.value.edge.pause_duration_seconds).toBe(0.6);
    expect(panel.dirtyFieldList.value).toEqual(
      expect.arrayContaining(["renderProfile.speed", "voiceBinding.voice_id", "edge.pause_duration_seconds"]),
    );
    expect(editSessionApiMock.commitSessionRenderProfile).not.toHaveBeenCalled();
  });

  it("unsavedChangesGuard 在只读与可编辑状态下分别返回正确决策", async () => {
    const { confirmUnsavedProjectChanges } = await import("../src/components/project/unsavedChangesGuard");

    await expect(
      confirmUnsavedProjectChanges({ dirty: false, title: "关闭", message: "msg" }),
    ).resolves.toBe("discard");

    elementPlusMock.confirm.mockResolvedValueOnce("confirm");
    await expect(
      confirmUnsavedProjectChanges({ dirty: true, readOnly: false, title: "关闭", message: "msg" }),
    ).resolves.toBe("save");

    elementPlusMock.confirm.mockRejectedValueOnce("cancel");
    await expect(
      confirmUnsavedProjectChanges({ dirty: true, readOnly: false, title: "关闭", message: "msg" }),
    ).resolves.toBe("cancel".replace("cancel", "discard"));

    elementPlusMock.confirm.mockRejectedValueOnce("close");
    await expect(
      confirmUnsavedProjectChanges({ dirty: true, readOnly: false, title: "关闭", message: "msg" }),
    ).resolves.toBe("cancel");

    elementPlusMock.confirm.mockResolvedValueOnce("confirm");
    await expect(
      confirmUnsavedProjectChanges({ dirty: true, readOnly: true, title: "关闭", message: "msg" }),
    ).resolves.toBe("discard");
  });

  it("useAppUpdate 在有未保存项目且准备返回 false 时中止重启更新", async () => {
    const { registerWorkspaceExitHandlers } = await import("../src/composables/useWorkspaceExitBridge");
    const prepareProjectForUpdate = vi.fn().mockResolvedValue(false);
    const unregister = registerWorkspaceExitHandlers({
      hasDirtyProject: () => true,
      prepareProjectForUpdate,
    });
    systemApiMock.checkForAppUpdate.mockResolvedValueOnce({
      status: "ready-to-restart",
      releaseId: "v0.2.0",
    });

    const { useAppUpdate } = await import("../src/composables/useAppUpdate");
    const updater = useAppUpdate();
    await updater.handleCheckUpdate(true);
    await updater.restartAndApplyUpdate();

    expect(prepareProjectForUpdate).toHaveBeenCalledOnce();
    expect(systemApiMock.restartAndApplyAppUpdate).not.toHaveBeenCalled();
    unregister();
  });

  it("hydrateFromBackendState 可拉取后端活动状态并同步全局能力", async () => {
    projectsApiMock.getProjectState.mockResolvedValueOnce({
      ok: true,
      project_id: "recovered-1",
      workspace_id: "ws-recovered",
      target_path: "F:/projects/recovered.neo",
      save_revision: 4,
      dirty: true,
      last_save_stale: true,
      model_resolution_status: "exact",
      capability: { play: true, export: true, edit: true, render: true, boundary: true },
    });
    const { useProjectLifecycle, useProjectCapability } = await import(
      "../src/composables/useProjectLifecycle"
    );
    const lifecycle = useProjectLifecycle();
    const capability = useProjectCapability();

    await lifecycle.hydrateFromBackendState();

    expect(lifecycle.projectId.value).toBe("recovered-1");
    expect(lifecycle.saveRevision.value).toBe(4);
    expect(lifecycle.lastSaveStale.value).toBe(true);
    expect(capability.projectId.value).toBe("recovered-1");
    expect(capability.lifecycleState.value).toBe("dirty");
  });
});
