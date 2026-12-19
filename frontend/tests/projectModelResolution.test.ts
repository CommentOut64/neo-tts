import { beforeEach, describe, expect, it, vi } from "vitest";

const apiMock = vi.hoisted(() => ({
  closeProject: vi.fn(),
  createProject: vi.fn(),
  getProjectState: vi.fn(),
  importLegacyProject: vi.fn(),
  openProject: vi.fn(),
  saveProject: vi.fn(),
  saveProjectAs: vi.fn(),
}));

vi.mock("@/api/projects", () => apiMock);

function makeResponse(overrides: Record<string, unknown> = {}) {
  return {
    ok: true,
    project_id: "p-model",
    workspace_id: "w-model",
    target_path: "F:/projects/model.neo",
    save_revision: 2,
    dirty: false,
    last_save_stale: false,
    model_resolution_status: "exact",
    capability: { play: true, export: true, edit: true, render: true, boundary: true },
    ...overrides,
  };
}

describe("projectModelResolution", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
  });

  it("exact 模型解析允许完整编辑、渲染与重边界能力", async () => {
    apiMock.openProject.mockResolvedValue(
      makeResponse({
        model_resolution_status: "exact",
        project: {
          project_id: "p-model",
          model_identity: { model_id: "gsv-v2", model_revision: "rev-1" },
          diagnostics_json: {},
        },
      }),
    );

    const { useProjectLifecycle, useProjectCapability } = await import(
      "../src/composables/useProjectLifecycle"
    );
    const lifecycle = useProjectLifecycle();
    const sharedCap = useProjectCapability();

    await lifecycle.open("F:/projects/model.neo");

    expect(lifecycle.readOnly.value).toBe(false);
    expect(lifecycle.lifecycleState.value).toBe("idle");
    expect(sharedCap.canEdit.value).toBe(true);
    expect(sharedCap.canRender.value).toBe(true);
    expect(sharedCap.canBoundary.value).toBe(true);
    expect(sharedCap.modelDiagnostics.value).toEqual({
      model_identity: { model_id: "gsv-v2", model_revision: "rev-1" },
    });
  });

  it("read_only_degraded 保留试听和导出但禁止编辑、渲染及原路径覆盖保存，仍允许 saveAs", async () => {
    apiMock.openProject.mockResolvedValue(
      makeResponse({
        model_resolution_status: "read_only_degraded",
        capability: { play: true, export: true, edit: false, render: false, boundary: false },
        project: {
          project_id: "p-model",
          model_identity: { model_id: "missing-model", model_revision: "v1" },
          diagnostics_json: { code: "MODEL_MISSING", message: "模型权重缺失" },
        },
      }),
    );
    apiMock.saveProjectAs.mockResolvedValue(
      makeResponse({
        target_path: "F:/projects/copy.neo",
        save_revision: 1,
      }),
    );

    const { useProjectLifecycle, useProjectCapability } = await import(
      "../src/composables/useProjectLifecycle"
    );
    const lifecycle = useProjectLifecycle({
      capture: () => ({ project: { project_id: "p-model" } }),
    });
    const sharedCap = useProjectCapability();

    await lifecycle.open("F:/projects/model.neo");

    expect(lifecycle.readOnly.value).toBe(true);
    expect(lifecycle.lifecycleState.value).toBe("degraded_readonly");
    expect(sharedCap.readOnly.value).toBe(true);
    expect(sharedCap.canPlay.value).toBe(true);
    expect(sharedCap.canExport.value).toBe(true);
    expect(sharedCap.canEdit.value).toBe(false);
    expect(sharedCap.canRender.value).toBe(false);
    expect(sharedCap.modelDiagnostics.value).toMatchObject({
      code: "MODEL_MISSING",
      message: "模型权重缺失",
    });

    await expect(lifecycle.save()).resolves.toBeNull();
    expect(lifecycle.lastError.value?.code).toBe("READ_ONLY_DEGRADED");
    expect(apiMock.saveProject).not.toHaveBeenCalled();

    lifecycle.clearError();
    expect(lifecycle.lifecycleState.value).toBe("degraded_readonly");

    await expect(lifecycle.saveAs("F:/projects/copy.neo")).resolves.toMatchObject({
      target_path: "F:/projects/copy.neo",
    });
    expect(apiMock.saveProjectAs).toHaveBeenCalledOnce();
  });

  it("incompatible 模型状态禁用全部能力", async () => {
    apiMock.openProject.mockResolvedValue(
      makeResponse({
        model_resolution_status: "incompatible",
        capability: { play: false, export: false, edit: false, render: false, boundary: false },
        project: {
          project_id: "p-model",
          diagnostics_json: { code: "MODEL_INCOMPATIBLE", message: "不兼容版本" },
        },
      }),
    );

    const { useProjectLifecycle, useProjectCapability } = await import(
      "../src/composables/useProjectLifecycle"
    );
    const lifecycle = useProjectLifecycle();
    const sharedCap = useProjectCapability();

    await lifecycle.open("F:/projects/model.neo");

    expect(sharedCap.canPlay.value).toBe(false);
    expect(sharedCap.canExport.value).toBe(false);
    expect(sharedCap.canEdit.value).toBe(false);
    expect(sharedCap.modelResolutionStatus.value).toBe("incompatible");
  });

  it("MODEL_RELOCATED 重定位成功后保持可编辑并记录诊断，close 后重置全部状态", async () => {
    apiMock.openProject.mockResolvedValue(
      makeResponse({
        model_resolution_status: "exact",
        project: {
          project_id: "p-model",
          diagnostics_json: { code: "MODEL_RELOCATED", message: "已按哈希重定位模型" },
        },
      }),
    );
    apiMock.closeProject.mockResolvedValue(
      makeResponse({
        project_id: null,
        workspace_id: null,
        target_path: null,
        save_revision: 0,
        dirty: false,
        model_resolution_status: "exact",
        capability: { play: true, export: true, edit: true, render: true, boundary: true },
      }),
    );

    const { useProjectLifecycle, useProjectCapability } = await import(
      "../src/composables/useProjectLifecycle"
    );
    const lifecycle = useProjectLifecycle();
    const sharedCap = useProjectCapability();

    await lifecycle.open("F:/projects/model.neo");
    expect(sharedCap.canEdit.value).toBe(true);
    expect(sharedCap.modelDiagnostics.value).toMatchObject({ code: "MODEL_RELOCATED" });

    await lifecycle.close();
    expect(sharedCap.readOnly.value).toBe(false);
    expect(sharedCap.modelDiagnostics.value).toBeNull();
    expect(sharedCap.lifecycleState.value).toBe("uninitialized");
  });
});
