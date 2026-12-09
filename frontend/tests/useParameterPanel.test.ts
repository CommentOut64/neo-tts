import { beforeEach, describe, expect, it, vi } from "vitest";
import { MIXED_VALUE } from "../src/components/workspace/parameter-panel/resolveEffectiveParameters";
import { edgePairKey } from "../src/utils/workspaceDocKernel";
import { makeReadyState } from "./useWorkspaceEditor.test";

const { modelCatalogMock, editorApiMock, runtimeMock, playbackMock, persistenceMock } = vi.hoisted(() => ({
  modelCatalogMock: {
    getModelCatalogTree: vi.fn(),
  },
  editorApiMock: {
    getEditorState: vi.fn(),
    applyChanges: vi.fn(),
    rerenderSegment: vi.fn(),
    undoEditSession: vi.fn(),
    redoEditSession: vi.fn(),
    resumeRenderJob: vi.fn(),
    materializeCheckpoint: vi.fn(),
    deleteSession: vi.fn(),
    getEditorOperationReceipt: vi.fn(),
    resolveEditorOperation: vi.fn(),
    getRenderJob: vi.fn(),
  },
  runtimeMock: {
    trackJob: vi.fn(),
    waitForJobTerminal: vi.fn().mockResolvedValue("completed"),
    clearPausedCheckpointState: vi.fn(),
    resetSessionRuntime: vi.fn(),
    installRecoverableCheckpoint: vi.fn(),
  },
  playbackMock: {
    pause: vi.fn(),
    seekToSegment: vi.fn(),
    play: vi.fn(),
  },
  persistenceMock: {
    saveSnapshot: vi.fn(),
    readCompatibleSnapshot: vi.fn().mockReturnValue(null),
    clearSnapshot: vi.fn(),
  },
}));

vi.mock("@/api/modelCatalog", () => modelCatalogMock);
vi.mock("@/api/editSession", () => editorApiMock);
vi.mock("@/composables/useRuntimeState", () => ({
  useRuntimeState: () => runtimeMock,
}));
vi.mock("@/composables/usePlayback", () => ({
  usePlayback: () => playbackMock,
}));
vi.mock("@/composables/useWorkspaceDraftPersistence", () => ({
  useWorkspaceDraftPersistence: () => persistenceMock,
}));
vi.mock("@/composables/useProjectLifecycle", async () => {
  const { computed } = await import("vue");
  return {
    useProjectCapability: () => ({
      readOnly: computed(() => false),
      canEdit: computed(() => true),
      canRender: computed(() => true),
    }),
  };
});

describe("useParameterPanel (Phase 5 projection + editor intent)", () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    const { _resetWorkspaceEditorSingletonForTest } = await import("../src/composables/useWorkspaceEditor");
    _resetWorkspaceEditorSingletonForTest();
  });

  it("支持 session / segment / batch / edge 四作用域投影、MIXED_VALUE 混合值与改回消脏", async () => {
    const state = makeReadyState(1, 1);
    editorApiMock.getEditorState.mockResolvedValue(state);

    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");

    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();

    // 1. session 作用域
    expect(panel.scopeContext.value.scope).toBe("session");
    expect(panel.displayValues.value.renderProfile.speed).toBe(1.0);
    panel.updateRenderProfileField("speed", 1.2);
    expect(panel.hasDirty.value).toBe(true);
    expect(panel.dirtyFields.value.has("renderProfile.speed")).toBe(true);
    // 改回基线值自动消脏
    panel.updateRenderProfileField("speed", 1.0);
    expect(panel.hasDirty.value).toBe(false);

    // 2. segment 作用域 + batch MIXED_VALUE
    editor.selectSegment("seg-1", { autoPlay: false });
    expect(panel.scopeContext.value.scope).toBe("segment");
    panel.updateRenderProfileField("speed", 1.3);
    expect(panel.displayValues.value.renderProfile.speed).toBe(1.3);

    editor.toggleSelectSegment("seg-2");
    expect(panel.scopeContext.value.scope).toBe("batch");
    expect(panel.displayValues.value.renderProfile.speed).toBe(MIXED_VALUE);

    // 批量修改一次历史
    const beforeDepth = editor.doc.value.undoStack.length;
    panel.updateRenderProfileField("speed", 1.15);
    expect(editor.doc.value.undoStack.length).toBe(beforeDepth + 1);
    expect(panel.displayValues.value.renderProfile.speed).toBe(1.15);

    // 3. edge 作用域 & 锁定策略忽略
    editor.selectEdge(edgePairKey("seg-1", "seg-2"));
    expect(panel.scopeContext.value.scope).toBe("edge");
    panel.updateEdgeField("pause_duration_seconds", 0.65);
    expect(panel.displayValues.value.edge?.pause_duration_seconds).toBe(0.65);
    expect(panel.dirtyFields.value.has("edge.pause_duration_seconds")).toBe(true);
  });

  it("音色选择解析 catalog 完整身份，过期异步响应被 voiceEpoch 拒绝", async () => {
    const state = makeReadyState(1, 1);
    editorApiMock.getEditorState.mockResolvedValue(state);

    let resolveFirst!: (val: unknown) => void;
    const firstCatalogPromise = new Promise((r) => {
      resolveFirst = r;
    });
    modelCatalogMock.getModelCatalogTree
      .mockReturnValueOnce(firstCatalogPromise)
      .mockResolvedValueOnce([
        {
          model: {
            model_id: "voice-b",
            model_revision: "rev-b",
            gpt_path_hint: "b.ckpt",
            sovits_path_hint: "b.pth",
            version_status: "verified",
          },
          presets: [
            { preset_id: "preset-b", preset_revision: "prev-b", model_id: "voice-b", model_revision: "rev-b" },
          ],
        },
      ]);

    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();

    const p1 = panel.selectVoice("voice-a");
    const p2 = panel.selectVoice("voice-b");
    await p2;
    expect(panel.displayValues.value.voiceBinding.voice_id).toBe("voice-b");

    // 旧的 voice-a catalog 晚到，绝不能覆盖 voice-b
    resolveFirst([
      {
        model: {
          model_id: "voice-a",
          model_revision: "rev-a",
          gpt_path_hint: "a.ckpt",
          sovits_path_hint: "a.pth",
          version_status: "verified",
        },
        presets: [
          { preset_id: "preset-a", preset_revision: "prev-a", model_id: "voice-a", model_revision: "rev-a" },
        ],
      },
    ]);
    await p1;
    expect(panel.displayValues.value.voiceBinding.voice_id).toBe("voice-b");
  });

  it("锁定边界策略的 edge 忽略策略修改，仅允许调整停顿", async () => {
    const state = makeReadyState(1, 1);
    state.edges[0].boundary_strategy_locked = true;
    editorApiMock.getEditorState.mockResolvedValue(state);

    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();

    editor.selectEdge(edgePairKey("seg-1", "seg-2"));
    panel.updateEdgeField("boundary_strategy", "hard_cut");
    expect(panel.displayValues.value.edge?.boundary_strategy).toBe("crossfade");

    panel.updateEdgeField("pause_duration_seconds", 0.55);
    expect(panel.displayValues.value.edge?.pause_duration_seconds).toBe(0.55);
  });

  it("session 作用域应用预设默认参数时同步更新默认停顿，segment/batch 作用域不修改项目停顿", async () => {
    const state = makeReadyState(1, 1);
    editorApiMock.getEditorState.mockResolvedValue(state);

    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();

    // 1. session 作用域仅含 pause_length 也能生效
    expect(panel.scopeContext.value.scope).toBe("session");
    expect(panel.applyPresetDefaultsToCurrentScope({ pause_length: 0.55 }, "仅应用停顿")).toBe(true);
    expect(editor.projectDefaults.value.defaultPauseDurationSeconds).toBe(0.55);

    // 2. session 作用域同时含采样参数和 pause_length
    expect(
      panel.applyPresetDefaultsToCurrentScope(
        { speed: 1.25, pause_length: 0.45 },
        "应用完整预设默认",
      ),
    ).toBe(true);
    expect(panel.displayValues.value.renderProfile.speed).toBe(1.25);
    expect(editor.projectDefaults.value.defaultPauseDurationSeconds).toBe(0.45);

    // 3. segment 作用域忽略仅含 pause_length，且不改项目停顿
    editor.selectSegment("seg-1", { autoPlay: false });
    expect(panel.scopeContext.value.scope).toBe("segment");
    expect(panel.applyPresetDefaultsToCurrentScope({ pause_length: 0.8 }, "段作用域停顿")).toBe(false);
    expect(editor.projectDefaults.value.defaultPauseDurationSeconds).toBe(0.45);
    expect(
      panel.applyPresetDefaultsToCurrentScope(
        { speed: 1.4, pause_length: 0.9 },
        "段作用域预设默认",
      ),
    ).toBe(true);
    expect(panel.displayValues.value.renderProfile.speed).toBe(1.4);
    expect(editor.projectDefaults.value.defaultPauseDurationSeconds).toBe(0.45);

    // 4. batch 作用域同样不改项目停顿
    editor.toggleSelectSegment("seg-2");
    expect(panel.scopeContext.value.scope).toBe("batch");
    expect(panel.applyPresetDefaultsToCurrentScope({ pause_length: 1.1 }, "批量停顿")).toBe(false);
    expect(editor.projectDefaults.value.defaultPauseDurationSeconds).toBe(0.45);
  });
});
