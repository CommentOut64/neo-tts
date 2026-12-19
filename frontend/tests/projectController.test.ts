import { readFileSync } from "node:fs";
import path from "node:path";
import { beforeEach, describe, expect, it, vi } from "vitest";

const projectsApiMock = vi.hoisted(() => ({
  closeProject: vi.fn(),
  createProject: vi.fn(),
  discoverProjects: vi.fn(),
  getProjectLibraryConfig: vi.fn(),
  getProjectState: vi.fn(),
  getRecentProjects: vi.fn(),
  importLegacyProject: vi.fn(),
  openProject: vi.fn(),
  pinRecentProject: vi.fn(),
  removeRecentProject: vi.fn(),
  clearMissingRecentProjects: vi.fn(),
  saveProject: vi.fn(),
  saveProjectAs: vi.fn(),
  updateProjectLibraryConfig: vi.fn(),
  renameProject: vi.fn(),
}));

const editSessionApiMock = vi.hoisted(() => ({
  applyChanges: vi.fn(),
  deleteSession: vi.fn(),
  getEditorOperationReceipt: vi.fn(),
  getEditorState: vi.fn(),
  getGroups: vi.fn(),
  getRenderProfiles: vi.fn(),
  getSnapshot: vi.fn(),
  getTimeline: vi.fn(),
  getVoiceBindings: vi.fn(),
  getCurrentCheckpoint: vi.fn(),
  initializeSession: vi.fn(),
  listEdges: vi.fn(),
  listSegments: vi.fn(),
  materializeCheckpoint: vi.fn(),
  redoEditSession: vi.fn(),
  rerenderSegment: vi.fn(),
  resolveEditorOperation: vi.fn(),
  resumeRenderJob: vi.fn(),
  undoEditSession: vi.fn(),
  getRenderJob: vi.fn(),
}));

const dialogMock = vi.hoisted(() => ({
  chooseLegacySessionFile: vi.fn(),
  chooseNeoProjectFile: vi.fn(),
  chooseNeoProjectSavePath: vi.fn(),
}));

const elementPlusMock = vi.hoisted(() => ({
  confirm: vi.fn(),
  prompt: vi.fn(),
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}));

const systemApiMock = vi.hoisted(() => ({
  openFileDialog: vi.fn(),
  openSaveFileDialog: vi.fn(),
  openFolderDialog: vi.fn(),
  getModelLoading: vi.fn().mockResolvedValue({ preferred_model_id: null }),
  setModelLoading: vi.fn(),
}));

const preferencesApiMock = vi.hoisted(() => ({
  getAppPreferences: vi.fn().mockResolvedValue(null),
  updateAppPreferences: vi.fn(),
  getDiagnostics: vi.fn().mockResolvedValue(null),
  clearSystemCaches: vi.fn(),
  suggestProjectFileName: vi.fn().mockResolvedValue({ suggested_name: "" }),
}));

vi.mock("@/api/projects", () => projectsApiMock);
vi.mock("@/api/editSession", () => editSessionApiMock);
vi.mock("@/api/system", () => systemApiMock);
vi.mock("@/api/preferences", () => preferencesApiMock);
vi.mock("@/platform/projectFileDialog", async () => {
  const actual = await vi.importActual<typeof import("../src/platform/projectFileDialog")>(
    "../src/platform/projectFileDialog",
  );
  return {
    ...actual,
    chooseLegacySessionFile: dialogMock.chooseLegacySessionFile,
    chooseNeoProjectFile: dialogMock.chooseNeoProjectFile,
    chooseNeoProjectSavePath: dialogMock.chooseNeoProjectSavePath,
  };
});
vi.mock("element-plus", () => ({
  ElMessageBox: {
    confirm: elementPlusMock.confirm,
    prompt: elementPlusMock.prompt,
  },
  ElMessage: {
    success: elementPlusMock.success,
    error: elementPlusMock.error,
    info: elementPlusMock.info,
    warning: elementPlusMock.warning,
  },
}));

function makeActionResponse(overrides: Record<string, unknown> = {}) {
  return {
    ok: true,
    project_id: "p1",
    workspace_id: "w1",
    target_path: "F:/projects/demo.neo",
    display_name: "demo",
    save_revision: 1,
    dirty: false,
    last_save_stale: false,
    model_resolution_status: "exact",
    capability: { play: true, export: true, edit: true, render: true, boundary: true },
    default_projects_dir: "F:/neo-tts/storage/projects",
    show_welcome_on_clean_start: true,
    ...overrides,
  };
}

describe("projectController & projectFileDialog", () => {
  it("重命名可用于只读工程，取消不请求，成功更新名称和列表，不清草稿", async () => {
    const { useProjectController, resetProjectControllerForTests } = await import("../src/composables/useProjectController");
    resetProjectControllerForTests(); const controller = useProjectController();
    const clearLocalDrafts = vi.fn(); const restore = vi.fn();
    controller.registerWorkspaceHooks({ capture: vi.fn(), restore, clearLocalDrafts });
    projectsApiMock.getProjectState.mockResolvedValueOnce(makeActionResponse({ dirty: true, capability: { play: true, export: true, edit: false, render: false, boundary: false } }));
    await controller.hydrateState();
    elementPlusMock.prompt.mockRejectedValueOnce("cancel");
    expect(await controller.handleRenameProject()).toBe(false);
    expect(projectsApiMock.renameProject).not.toHaveBeenCalled();
    elementPlusMock.prompt.mockResolvedValueOnce({ value: "新的名字" });
    projectsApiMock.renameProject.mockResolvedValueOnce(makeActionResponse({ target_path: "F:/projects/新的名字.neo", dirty: true, capability: { play: true, export: true, edit: false, render: false, boundary: false } }));
    expect(await controller.handleRenameProject()).toBe(true);
    expect(controller.displayName.value).toBe("新的名字");
    expect(controller.dirty.value).toBe(true); expect(controller.readOnly.value).toBe(true);
    expect(clearLocalDrafts).not.toHaveBeenCalled(); expect(restore).not.toHaveBeenCalled();
    expect(controller.projectListRevision.value).toBeGreaterThan(0);
  });
  it("新建失败保留原草稿；成功后才清本地且不额外DELETE会话", async () => {
    const { useProjectController, resetProjectControllerForTests } = await import("../src/composables/useProjectController");
    resetProjectControllerForTests();
    const controller = useProjectController();
    const clearLocalDrafts = vi.fn();
    const resetSession = vi.fn();
    controller.registerWorkspaceHooks({ capture: vi.fn(), restore: vi.fn(), clearLocalDrafts, resetSession });
    projectsApiMock.createProject.mockRejectedValueOnce(new Error("new failed"));
    await expect(controller.handleNewProject()).resolves.toBe(false);
    expect(clearLocalDrafts).not.toHaveBeenCalled();
    expect(resetSession).not.toHaveBeenCalled();
    projectsApiMock.createProject.mockImplementationOnce(async () => {
      expect(clearLocalDrafts).not.toHaveBeenCalled();
      expect(resetSession).not.toHaveBeenCalled();
      return makeActionResponse();
    });
    await expect(controller.handleNewProject()).resolves.toBe(true);
    expect(clearLocalDrafts).toHaveBeenCalledOnce();
    expect(resetSession).toHaveBeenCalledOnce();
    expect(editSessionApiMock.deleteSession).not.toHaveBeenCalled();
  });

  it("关闭失败保留原草稿，关闭成功仅重置本地会话", async () => {
    const { useProjectController, resetProjectControllerForTests } = await import("../src/composables/useProjectController");
    resetProjectControllerForTests();
    const controller = useProjectController();
    const clearLocalDrafts = vi.fn();
    const resetSession = vi.fn();
    controller.registerWorkspaceHooks({ capture: vi.fn(), restore: vi.fn(), clearLocalDrafts, resetSession });
    projectsApiMock.closeProject.mockRejectedValueOnce(new Error("close failed"));
    await expect(controller.handleCloseProject()).resolves.toBe(false);
    expect(clearLocalDrafts).not.toHaveBeenCalled();
    projectsApiMock.closeProject.mockResolvedValueOnce(makeActionResponse());
    await expect(controller.handleCloseProject()).resolves.toBe(true);
    expect(clearLocalDrafts).toHaveBeenCalledOnce();
    expect(resetSession).toHaveBeenCalledOnce();
    expect(editSessionApiMock.deleteSession).not.toHaveBeenCalled();
  });

  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
    editSessionApiMock.getCurrentCheckpoint.mockResolvedValue(null);
    Reflect.deleteProperty(globalThis, "window");
    projectsApiMock.getRecentProjects.mockResolvedValue({
      ok: true,
      items: [],
      total: 0,
      missing_count: 0,
    });
  });

  it("extractDirectoryFromPath / extractProjectDisplayName / buildSuggestedProjectFilename 处理路径与非法字符", async () => {
    const {
      buildSuggestedProjectFilename,
      extractDirectoryFromPath,
      extractProjectDisplayName,
    } = await import("../src/platform/projectFileDialog");

    expect(extractDirectoryFromPath("F:\\NeoProjects\\ep1.neo")).toBe("F:\\NeoProjects");
    expect(extractDirectoryFromPath("F:\\ep1.neo")).toBe("F:\\");
    expect(extractDirectoryFromPath("/tmp/projects/ep1.neo")).toBe("/tmp/projects");
    expect(extractDirectoryFromPath(null)).toBeUndefined();

    expect(extractProjectDisplayName("F:\\NeoProjects\\第一集.neo")).toBe("第一集");
    expect(extractProjectDisplayName("  ")).toBeNull();

    expect(
      buildSuggestedProjectFilename({
        targetPath: "F:\\NeoProjects\\第一集.neo",
        text: "忽略正文",
        isSaveAs: true,
      }),
    ).toBe("第一集-副本.neo");

    expect(
      buildSuggestedProjectFilename({
        targetPath: null,
        text: '\n  <测试>: "第一段/内容" 1234567890abcdef  \n第二行',
        isSaveAs: false,
      }),
    ).toBe("测试 第一段内容 1234567.neo");

    expect(
      buildSuggestedProjectFilename({
        targetPath: null,
        text: "   \\/:*?\"<>|  ",
        isSaveAs: false,
      }),
    ).toBe("未命名工程.neo");

    expect(
      buildSuggestedProjectFilename({
        targetPath: "F:\\NeoProjects\\975bbbc9dcd74fbd86c77bc114b9848d.neo",
        text: "真实文本标题",
        isSaveAs: false,
      }),
    ).toBe("真实文本标题.neo");
  });

  it("chooseNeoProjectSavePath 在 Web 端走系统原生另存为端点，Electron 返回空串时显式报错", async () => {
    const { chooseNeoProjectSavePath } = await vi.importActual<
      typeof import("../src/platform/projectFileDialog")
    >("../src/platform/projectFileDialog");
    systemApiMock.openSaveFileDialog.mockResolvedValueOnce("D:/Works/配音工程");

    await expect(chooseNeoProjectSavePath("D:/Works", "默认名称.neo")).resolves.toBe(
      "D:/Works/配音工程.neo",
    );
    expect(systemApiMock.openSaveFileDialog).toHaveBeenCalledWith({
      initialDir: "D:/Works",
      suggestedName: "默认名称.neo",
      accept: ".neo",
    });

    (globalThis as Record<string, unknown>).window = {
      neoTTS: {
        saveProjectFileDialog: vi.fn().mockResolvedValue(""),
      },
    };
    await expect(chooseNeoProjectSavePath("D:/Works", "默认名称.neo")).rejects.toThrow(
      "系统保存对话框未返回有效路径",
    );
  });

  it("跨路由打开 .neo 且未挂载工作区时暂存 pendingRestoreProject 并跳转 /workspace，挂载后一次性消费", async () => {
    projectsApiMock.openProject.mockResolvedValue(
      makeActionResponse({
        project: { project_id: "p1", head_snapshot_id: "snap-1" },
      }),
    );
    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    resetProjectControllerForTests();
    const controller = useProjectController();
    const push = vi.fn().mockResolvedValue(undefined);

    const ok = await controller.openProjectByPath("F:/projects/demo.neo", {
      router: { push } as any,
    });

    expect(ok).toBe(true);
    expect(push).toHaveBeenCalledWith("/workspace");
    expect(controller.consumePendingRestore()).toEqual({
      project: { project_id: "p1", head_snapshot_id: "snap-1" },
      clearLocalDrafts: true,
    });
    expect(controller.consumePendingRestore()).toBeNull();
  });

  it("已挂载工作区钩子时直接调用 restore，而不堆积 pendingRestoreProject", async () => {
    projectsApiMock.openProject.mockResolvedValue(
      makeActionResponse({
        project: { project_id: "p2", head_snapshot_id: "snap-2" },
      }),
    );
    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    resetProjectControllerForTests();
    const controller = useProjectController();
    const restore = vi.fn();
    const push = vi.fn();
    const unregister = controller.registerWorkspaceHooks({
      capture: () => ({ project: { project_id: "p2" } }),
      restore,
    });

    const ok = await controller.openProjectByPath("F:/projects/ep2.neo", {
      router: { push } as any,
    });

    expect(ok).toBe(true);
    expect(restore).toHaveBeenCalledWith(
      { project_id: "p2", head_snapshot_id: "snap-2" },
      { clearLocalDrafts: true },
    );
    expect(push).not.toHaveBeenCalled();
    expect(controller.consumePendingRestore()).toBeNull();
    unregister();
  });

  it("未绑定路径首次保存使用 defaultProjectsDir 作为 initialDir，且无 workspace hooks 时兜底捕获仍可保存", async () => {
    projectsApiMock.getProjectState.mockResolvedValue(
      makeActionResponse({
        project_id: null,
        workspace_id: null,
        target_path: null,
        display_name: null,
        save_revision: 0,
        default_projects_dir: "D:/NeoLibrary",
      }),
    );
    dialogMock.chooseNeoProjectSavePath.mockResolvedValue("D:/NeoLibrary/欢迎使用.neo");
    projectsApiMock.saveProject.mockResolvedValue(
      makeActionResponse({
        target_path: "D:/NeoLibrary/欢迎使用.neo",
        save_revision: 1,
      }),
    );

    const { useInputDraft } = await import("../src/composables/useInputDraft");
    useInputDraft().setText("欢迎使用语音合成工作台。");

    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    resetProjectControllerForTests();
    const controller = useProjectController();
    await controller.hydrateState();

    const saved = await controller.handleSaveProject();

    expect(saved).toBe(true);
    expect(dialogMock.chooseNeoProjectSavePath).toHaveBeenCalledWith(
      "D:/NeoLibrary",
      "欢迎使用语音合成工作台。.neo",
    );
    expect(projectsApiMock.saveProject).toHaveBeenCalledOnce();
    expect(controller.displayName.value).toBe("欢迎使用");
    expect(controller.fileName.value).toBe("欢迎使用.neo");
  });

  it("另存为时默认定位到当前工程所在目录、建议副本文件名并切换到新命名工程", async () => {
    projectsApiMock.openProject.mockResolvedValue(
      makeActionResponse({
        target_path: "E:/Works/第三集.neo",
        project: { project_id: "p3" },
      }),
    );
    dialogMock.chooseNeoProjectSavePath.mockResolvedValue("E:/Works/第三集-副本.neo");
    projectsApiMock.saveProjectAs.mockResolvedValue(
      makeActionResponse({
        target_path: "E:/Works/第三集-副本.neo",
        display_name: "第三集-副本",
        save_revision: 1,
      }),
    );

    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    resetProjectControllerForTests();
    const controller = useProjectController();
    await controller.openProjectByPath("E:/Works/第三集.neo");
    await controller.handleSaveProjectAs();

    expect(dialogMock.chooseNeoProjectSavePath).toHaveBeenCalledWith(
      "E:/Works",
      "第三集-副本.neo",
    );
    expect(projectsApiMock.saveProjectAs).toHaveBeenCalledWith(
      expect.any(Object),
      "E:/Works/第三集-副本.neo",
      undefined,
      { bindTarget: true },
    );
    expect(controller.targetPath.value).toBe("E:/Works/第三集-副本.neo");
    expect(controller.displayName.value).toBe("第三集-副本");
  });

  it("渲染任务进行中阻止新建/打开/关闭并提示先暂停或取消", async () => {
    const { useRuntimeState } = await import("../src/composables/useRuntimeState");
    const runtimeState = useRuntimeState();
    runtimeState.currentRenderJob.value = {
      job_id: "job-running",
      status: "rendering",
      progress: 0.3,
      message: "rendering",
    };
    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    resetProjectControllerForTests();
    const controller = useProjectController();
    controller.markDirty(true);

    expect(controller.renderJobActive.value).toBe(true);
    await expect(controller.handleNewProject()).resolves.toBe(false);
    await expect(controller.handleOpenProject()).resolves.toBe(false);
    await expect(controller.handleCloseProject()).resolves.toBe(false);
    expect(elementPlusMock.confirm).not.toHaveBeenCalled();
    expect(elementPlusMock.warning).toHaveBeenCalledTimes(3);
    runtimeState.currentRenderJob.value = null;
  });

  it("静态检查：AppNavbar 已融合工程胶囊与保存拆分按钮，项目栏与列表展示纯工程名并接入渲染期禁用", () => {
    const navbarSource = readFileSync(
      path.join(process.cwd(), "src", "components", "AppNavbar.vue"),
      "utf-8",
    );
    const workspaceSource = readFileSync(
      path.join(process.cwd(), "src", "views", "WorkspaceView.vue"),
      "utf-8",
    );
    const pillSource = readFileSync(
      path.join(process.cwd(), "src", "components", "project", "ProjectDocumentPill.vue"),
      "utf-8",
    );
    const splitButtonSource = readFileSync(
      path.join(process.cwd(), "src", "components", "project", "ProjectSaveSplitButton.vue"),
      "utf-8",
    );
    const homeSource = readFileSync(
      path.join(process.cwd(), "src", "views", "ProjectsHomeView.vue"),
      "utf-8",
    );

    expect(navbarSource).toContain("ProjectDocumentPill");
    expect(navbarSource).toContain("ProjectSaveSplitButton");
    expect(navbarSource).toContain("关闭当前项目并返回项目页");
    expect(navbarSource).toContain("返回文本重编");
    expect(workspaceSource).not.toContain("ProjectToolbar");
    expect(workspaceSource).not.toContain("pt-16");
    expect(workspaceSource).toContain("py-6");
    expect(pillSource).toContain("controller.displayName.value");
    expect(pillSource).toContain("actionBlockedByJob");
    expect(pillSource).toContain("返回文本重编...");
    expect(pillSource).toContain("关闭当前工程");
    expect(pillSource).not.toContain("新建工程");
    expect(pillSource).toContain('icon="uil:edit"');
    expect(pillSource).toContain(">F2</kbd>");
    expect(splitButtonSource).toContain("<el-button");
    expect(splitButtonSource).not.toContain("<el-dropdown");
    expect(splitButtonSource).not.toContain("<Icon");
    expect(homeSource).toContain("{{ item.name }}");
    expect(homeSource).toContain("controller.handleNewProject(router)");
    expect(homeSource).toContain("deleteProjectFile");
    expect(homeSource).toContain("controller.renderJobActive.value");
  });

  it("全局快捷键 F2 在非编辑焦点且已绑定工程时触发重命名，编辑焦点下忽略", async () => {
    const listeners = new Map<string, EventListener>();
    const fakeWindow = {
      addEventListener: vi.fn((type: string, listener: EventListener) => {
        listeners.set(type, listener);
      }),
      removeEventListener: vi.fn((type: string) => {
        listeners.delete(type);
      }),
    };
    const fakeDocument = {
      activeElement: null as { tagName?: string; isContentEditable?: boolean } | null,
      visibilityState: "visible",
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };
    vi.stubGlobal("window", fakeWindow);
    vi.stubGlobal("document", fakeDocument);

    try {
      const { useProjectController, resetProjectControllerForTests } = await import(
        "../src/composables/useProjectController"
      );
      resetProjectControllerForTests();
      const controller = useProjectController();
      projectsApiMock.getProjectState.mockResolvedValueOnce(makeActionResponse());
      await controller.hydrateState();

      const cleanup = controller.installAppBindings({} as never);
      const keydown = listeners.get("keydown");
      expect(keydown).toBeDefined();

      // 输入框聚焦时不触发 F2 重命名
      fakeDocument.activeElement = { tagName: "INPUT" };
      const inputPreventDefault = vi.fn();
      keydown?.({
        key: "F2",
        ctrlKey: false,
        metaKey: false,
        altKey: false,
        shiftKey: false,
        repeat: false,
        isComposing: false,
        preventDefault: inputPreventDefault,
      } as unknown as KeyboardEvent);
      expect(inputPreventDefault).not.toHaveBeenCalled();
      expect(elementPlusMock.prompt).not.toHaveBeenCalled();

      // 非编辑焦点时触发 F2 重命名
      fakeDocument.activeElement = { tagName: "BODY", isContentEditable: false };
      elementPlusMock.prompt.mockResolvedValueOnce({ value: "快捷键重命名" });
      projectsApiMock.renameProject.mockResolvedValueOnce(
        makeActionResponse({ target_path: "F:/projects/快捷键重命名.neo" }),
      );
      const bodyPreventDefault = vi.fn();
      keydown?.({
        key: "F2",
        ctrlKey: false,
        metaKey: false,
        altKey: false,
        shiftKey: false,
        repeat: false,
        isComposing: false,
        preventDefault: bodyPreventDefault,
      } as unknown as KeyboardEvent);
      await vi.waitFor(() => {
        expect(projectsApiMock.renameProject).toHaveBeenCalledWith("快捷键重命名", "F:/projects/demo.neo");
      });
      expect(bodyPreventDefault).toHaveBeenCalledOnce();
      expect(controller.displayName.value).toBe("快捷键重命名");

      cleanup();
      expect(fakeWindow.removeEventListener).toHaveBeenCalledWith("keydown", keydown);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("三态跃迁：新建进入 draft 并跳转 /text-input，关闭回到 none 并跳转 /projects 且清空输入草稿", async () => {
    projectsApiMock.createProject.mockResolvedValueOnce(
      makeActionResponse({
        project_id: "p-new",
        workspace_id: "w-new",
        target_path: null,
        dirty: false,
      }),
    );
    projectsApiMock.closeProject.mockResolvedValueOnce(
      makeActionResponse({
        project_id: null,
        workspace_id: null,
        target_path: null,
        dirty: false,
      }),
    );

    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    const { useInputDraft } = await import("../src/composables/useInputDraft");
    resetProjectControllerForTests();
    const controller = useProjectController();
    const inputDraft = useInputDraft();
    const push = vi.fn().mockResolvedValue(undefined);

    expect(controller.projectStage.value).toBe("none");

    const created = await controller.handleNewProject({ push } as any);
    expect(created).toBe(true);
    expect(controller.projectStage.value).toBe("draft");
    expect(push).toHaveBeenCalledWith("/text-input");

    inputDraft.setText("草稿正文");
    const closed = await controller.handleCloseProject({ push } as any);
    expect(closed).toBe(true);
    expect(controller.projectStage.value).toBe("none");
    expect(inputDraft.text.value).toBe("");
    expect(push).toHaveBeenLastCalledWith("/projects");
  });

  it("返回文本重编：原子提取最新全文、清空当前分段会话并切回 draft 跳转到 /text-input", async () => {
    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    const { useEditSession } = await import("../src/composables/useEditSession");
    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useInputDraft } = await import("../src/composables/useInputDraft");
    resetProjectControllerForTests();

    const controller = useProjectController();
    const editSession = useEditSession();
    const editor = useWorkspaceEditor();
    const inputDraft = useInputDraft();
    const push = vi.fn().mockResolvedValue(undefined);

    projectsApiMock.openProject.mockResolvedValueOnce(
      makeActionResponse({
        project_id: "p-ws",
        workspace_id: "w-ws",
        target_path: "F:/projects/demo.neo",
        project: { project_id: "p-ws", head_snapshot_id: "snap-1" },
      }),
    );
    await controller.openProjectByPath("F:/projects/demo.neo");
    editSession.sessionStatus.value = "ready";
    editor.doc.value = {
      ...editor.doc.value,
      working: {
        ...editor.doc.value.working,
        segments: [
          { uid: "u1", serverId: "s1", text: "第一句。" } as any,
          { uid: "u2", serverId: "s2", text: "修改后的第二句！" } as any,
        ],
      },
    };
    expect(controller.projectStage.value).toBe("workspace");

    elementPlusMock.confirm.mockResolvedValueOnce("confirm");
    editSessionApiMock.deleteSession.mockResolvedValueOnce(undefined);

    const returned = await controller.handleReturnToTextInput({ push } as any);
    expect(returned).toBe(true);
    expect(editSessionApiMock.deleteSession).toHaveBeenCalledOnce();
    expect(editSession.sessionStatus.value).toBe("empty");
    expect(controller.projectStage.value).toBe("draft");
    expect(controller.dirty.value).toBe(true);
    expect(inputDraft.text.value).toBe("第一句。修改后的第二句！");
    expect(push).toHaveBeenLastCalledWith("/text-input");
  });

  it("起稿态保存不伪造空 head 快照，重新打开草稿工程智能恢复文本并跳转 /text-input", async () => {
    const { useProjectController, resetProjectControllerForTests } = await import(
      "../src/composables/useProjectController"
    );
    const { useEditSession } = await import("../src/composables/useEditSession");
    const { useInputDraft } = await import("../src/composables/useInputDraft");
    resetProjectControllerForTests();

    const controller = useProjectController();
    const editSession = useEditSession();
    const inputDraft = useInputDraft();
    const push = vi.fn().mockResolvedValue(undefined);

    projectsApiMock.createProject.mockResolvedValueOnce(
      makeActionResponse({
        project_id: "p-draft",
        workspace_id: "w-draft",
        target_path: null,
        dirty: false,
      }),
    );
    await controller.handleNewProject({ push } as any);
    inputDraft.setText("退回文本输入页保存的草稿正文");

    dialogMock.chooseNeoProjectSavePath.mockResolvedValueOnce("F:/projects/draft.neo");
    projectsApiMock.saveProject.mockResolvedValueOnce(
      makeActionResponse({
        project_id: "p-draft",
        workspace_id: "w-draft",
        target_path: "F:/projects/draft.neo",
        save_revision: 1,
        dirty: false,
      }),
    );
    const saved = await controller.handleSaveProject();
    expect(saved).toBe(true);
    const savedPayload = projectsApiMock.saveProject.mock.calls.at(-1)?.[0] as Record<string, any>;
    expect(savedPayload.project.head_snapshot_id).toBeNull();
    expect(savedPayload.snapshots).toEqual([]);
    expect(savedPayload.project.draft_payload.inputDraft.text).toBe("退回文本输入页保存的草稿正文");

    // 模拟重开该草稿工程（即便兼容旧版带 0 段 head_snapshot_id，只要后端判定 session_status=empty 即回 /text-input）
    editSession.resetSessionState();
    editSessionApiMock.getEditorState.mockResolvedValueOnce({
      state_revision: 2,
      project_id: "p-draft",
      workspace_id: "w-draft",
      session_status: "empty",
      snapshot: null,
    });
    projectsApiMock.openProject.mockResolvedValueOnce(
      makeActionResponse({
        project_id: "p-draft",
        workspace_id: "w-draft",
        target_path: "F:/projects/draft.neo",
        dirty: false,
        project: {
          project_id: "p-draft",
          head_snapshot_id: "p-draft-head-0",
          head_revision: 0,
          draft_payload: savedPayload.project.draft_payload,
        },
      }),
    );
    inputDraft.resetDraft();

    const reopened = await controller.openProjectByPath("F:/projects/draft.neo", {
      router: { push } as any,
    });
    expect(reopened).toBe(true);
    expect(push).toHaveBeenLastCalledWith("/text-input");
    expect(inputDraft.text.value).toBe("退回文本输入页保存的草稿正文");
    expect(controller.projectStage.value).toBe("draft");
    expect(controller.dirty.value).toBe(false);
  });
});
