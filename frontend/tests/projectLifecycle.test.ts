import { beforeEach, describe, expect, it, vi } from "vitest";

const apiMock = vi.hoisted(() => ({
  closeProject: vi.fn(),
  createProject: vi.fn(),
  openProject: vi.fn(),
  saveProject: vi.fn(),
  saveProjectAs: vi.fn(),
  importLegacyProject: vi.fn(),
  renameProject: vi.fn(),
}));

vi.mock("@/api/projects", () => apiMock);

function response(overrides: Record<string, unknown> = {}) {
  return {
    ok: true,
    project_id: "p1",
    workspace_id: "w1",
    save_revision: 1,
    dirty: false,
    capability: { play: true, export: true, edit: true, render: true, boundary: true },
    ...overrides,
  };
}

describe("useProjectLifecycle", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
  });

  it("重命名保留只读能力和草稿，不捕获、flush或restore；失败保旧路径", async () => {
    const { useProjectLifecycle } = await import("../src/composables/useProjectLifecycle");
    const capture = vi.fn(); const flushDraft = vi.fn(); const restore = vi.fn();
    const lifecycle = useProjectLifecycle({ capture, flushDraft, restore });
    apiMock.openProject.mockResolvedValueOnce(response({ target_path: "F:/old.neo", capability: { play: true, export: true, edit: false, render: false, boundary: false } }));
    await lifecycle.open("F:/old.neo");
    restore.mockClear(); lifecycle.markDirty(true);
    apiMock.renameProject.mockRejectedValueOnce(new Error("conflict"));
    expect(await lifecycle.rename("new")).toBeNull();
    expect(lifecycle.targetPath.value).toBe("F:/old.neo");
    expect(lifecycle.dirty.value).toBe(true);
    apiMock.renameProject.mockResolvedValueOnce(response({ target_path: "F:/new.neo", dirty: true, capability: { play: true, export: true, edit: false, render: false, boundary: false } }));
    await lifecycle.rename("new");
    expect(apiMock.renameProject).toHaveBeenLastCalledWith("new", "F:/old.neo");
    expect(lifecycle.targetPath.value).toBe("F:/new.neo");
    expect(lifecycle.readOnly.value).toBe(true); expect(lifecycle.dirty.value).toBe(true);
    expect(capture).not.toHaveBeenCalled(); expect(flushDraft).not.toHaveBeenCalled(); expect(restore).not.toHaveBeenCalled();
  });

  it("保存前执行捕获，成功后更新 revision", async () => {
    apiMock.saveProject.mockResolvedValue(response({ save_revision: 2 }));
    const { useProjectLifecycle } = await import("../src/composables/useProjectLifecycle");
    const capture = vi.fn().mockResolvedValue({ project: { project_id: "p1" } });
    const flushDraft = vi.fn();
    const lifecycle = useProjectLifecycle({ capture, flushDraft });

    lifecycle.markDirty(true);
    await expect(lifecycle.save()).resolves.toMatchObject({ save_revision: 2 });

    expect(capture).toHaveBeenCalledOnce();
    expect(flushDraft).toHaveBeenCalledOnce();
    expect(apiMock.saveProject).toHaveBeenCalledWith({ project: { project_id: "p1" } }, undefined);
    expect(lifecycle.saveRevision.value).toBe(2);
    expect(lifecycle.dirty.value).toBe(false);
  });

  it("保存失败保留 dirty 并暴露错误", async () => {
    apiMock.saveProject.mockRejectedValue(new Error("disk full"));
    const { useProjectLifecycle } = await import("../src/composables/useProjectLifecycle");
    const lifecycle = useProjectLifecycle({ capture: () => ({ project: {} }) });
    lifecycle.markDirty(true);

    await expect(lifecycle.save()).resolves.toBeNull();

    expect(lifecycle.dirty.value).toBe(true);
    expect(lifecycle.lastError.value?.code).toBe("PROJECT_REQUEST_FAILED");
  });

  it("打开只读降级项目后安装能力集", async () => {
    apiMock.openProject.mockResolvedValue(response({
      project: { project_id: "p1" },
      capability: { play: true, export: true, edit: false, render: false, boundary: false },
      dirty: false,
    }));
    const { useProjectLifecycle } = await import("../src/composables/useProjectLifecycle");
    const restore = vi.fn();
    const lifecycle = useProjectLifecycle({ restore });

    await lifecycle.open("F:/projects/demo.neo");

    expect(restore).toHaveBeenCalledWith({ project_id: "p1" });
    expect(lifecycle.readOnly.value).toBe(true);
    expect(lifecycle.capability.value.edit).toBe(false);
  });

  it("保存传入目标路径时透传 target 并更新 targetPath", async () => {
    apiMock.saveProject.mockResolvedValue(
      response({ save_revision: 1, target_path: "F:/projects/demo.neo" }),
    );
    const { useProjectLifecycle } = await import("../src/composables/useProjectLifecycle");
    const lifecycle = useProjectLifecycle({
      capture: () => ({ project: { project_id: "p1" } }),
    });

    await expect(lifecycle.save(undefined, "F:/projects/demo.neo")).resolves.toMatchObject({
      target_path: "F:/projects/demo.neo",
    });
    expect(apiMock.saveProject).toHaveBeenCalledWith(
      { project: { project_id: "p1" } },
      undefined,
      "F:/projects/demo.neo",
    );
    expect(lifecycle.targetPath.value).toBe("F:/projects/demo.neo");
  });

  it("关闭项目调用后端 /close 并重置本地与只读状态", async () => {
    apiMock.openProject.mockResolvedValue(
      response({
        project: { project_id: "p1" },
        target_path: "F:/projects/demo.neo",
        model_resolution_status: "read_only_degraded",
        capability: { play: true, export: true, edit: false, render: false, boundary: false },
      }),
    );
    apiMock.closeProject.mockResolvedValue(
      response({
        project_id: null,
        workspace_id: null,
        target_path: null,
        save_revision: 0,
        dirty: false,
        model_resolution_status: "exact",
        capability: { play: true, export: true, edit: true, render: true, boundary: true },
      }),
    );
    const { useProjectLifecycle } = await import("../src/composables/useProjectLifecycle");
    const lifecycle = useProjectLifecycle();

    await lifecycle.open("F:/projects/demo.neo");
    expect(lifecycle.readOnly.value).toBe(true);
    expect(lifecycle.targetPath.value).toBe("F:/projects/demo.neo");

    await expect(lifecycle.close()).resolves.toMatchObject({ workspace_id: null });
    expect(apiMock.closeProject).toHaveBeenCalledOnce();
    expect(lifecycle.workspaceId.value).toBeNull();
    expect(lifecycle.targetPath.value).toBeNull();
    expect(lifecycle.readOnly.value).toBe(false);
    expect(lifecycle.capability.value.edit).toBe(true);
  });
});
