import { beforeEach, describe, expect, it, vi } from "vitest";

import { MIXED_VALUE } from "../src/components/workspace/parameter-panel/resolveEffectiveParameters";
import type { EditorStateResponse } from "../src/types/editSession";
import { makeReadyState } from "./useWorkspaceEditor.test";

const { modelCatalogMock, editorApiMock, runtimeMock, playbackMock, persistenceMock } = vi.hoisted(() => ({
  modelCatalogMock: {
    getModelCatalogTree: vi.fn(async () => []),
    listModelPresets: vi.fn(async () => []),
    deleteModelPreset: vi.fn(async () => ({ status: "deleted", preset_id: "" })),
    extractCatalogError: vi.fn((err: unknown) => ({
      code: null,
      message: err instanceof Error ? err.message : "error",
    })),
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
    degradeActiveProjectToReadOnly: () => {},
  };
});

function makeStateWithPresetBindings(
  presetIdForSeg2: string,
): EditorStateResponse {
  const state = makeReadyState(1, 1);
  (state.voice_bindings as unknown as Array<Record<string, unknown>>) = [
    {
      voice_binding_id: "bind-a",
      scope: "segment",
      voice_id: "唱诗歌剧",
      model_key: "唱诗歌剧",
      model_id: "model-a",
      model_revision: "rev-a",
      preset_id: "preset-a1",
      preset_revision: "pr-a1",
      sovits_path: null,
      gpt_path: null,
      speaker_meta: {},
    },
    {
      voice_binding_id: "bind-b",
      scope: "segment",
      voice_id: "唱诗歌剧",
      model_key: "唱诗歌剧",
      model_id: "model-a",
      model_revision: "rev-a",
      preset_id: presetIdForSeg2,
      preset_revision: "pr-a2",
      sovits_path: null,
      gpt_path: null,
      speaker_meta: {},
    },
  ];
  (state.segments as unknown as Array<Record<string, unknown>>)[0].voice_binding_id = "bind-a";
  (state.segments as unknown as Array<Record<string, unknown>>)[1].voice_binding_id = "bind-b";
  return state;
}

describe("useParameterPanel · 段级/批量作用域投影模型→预设身份", () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    const { _resetWorkspaceEditorSingletonForTest } = await import(
      "../src/composables/useWorkspaceEditor"
    );
    _resetWorkspaceEditorSingletonForTest();
  });

  it("单段选中时会回显该段的模型与预设", async () => {
    editorApiMock.getEditorState.mockResolvedValue(makeStateWithPresetBindings("preset-a2"));
    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();

    editor.selectSegment("seg-1", { autoPlay: false });
    expect(panel.scopeContext.value.scope).toBe("segment");
    expect(panel.displayValues.value.voiceBinding.model_id).toBe("model-a");
    expect(panel.displayValues.value.voiceBinding.preset_id).toBe("preset-a1");

    const identity = panel.resolveCurrentModelPreset();
    expect(identity.modelId).toBe("model-a");
    expect(identity.presetId).toBe("preset-a1");
  });

  it("多段为同一模型同一预设时回显具体值", async () => {
    editorApiMock.getEditorState.mockResolvedValue(makeStateWithPresetBindings("preset-a1"));
    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();

    editor.selectSegment("seg-1", { autoPlay: false });
    editor.toggleSelectSegment("seg-2");
    expect(panel.scopeContext.value.scope).toBe("batch");
    expect(panel.displayValues.value.voiceBinding.model_id).toBe("model-a");
    expect(panel.displayValues.value.voiceBinding.preset_id).toBe("preset-a1");
  });

  it("多段存在混合预设时预设回退为 MIXED_VALUE（不显示具体值）", async () => {
    editorApiMock.getEditorState.mockResolvedValue(makeStateWithPresetBindings("preset-a2"));
    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();

    editor.selectSegment("seg-1", { autoPlay: false });
    editor.toggleSelectSegment("seg-2");
    expect(panel.displayValues.value.voiceBinding.model_id).toBe("model-a");
    expect(panel.displayValues.value.voiceBinding.preset_id).toBe(MIXED_VALUE);
    const identity = panel.resolveCurrentModelPreset();
    expect(identity.presetId).toBeNull();
  });

  it("删除预设时清理其他段上尚未推理的失效预设覆盖，并允许加载新预设", async () => {
    const state = makeStateWithPresetBindings("preset-a1");
    (state.voice_bindings as unknown as Array<Record<string, unknown>>)[0].preset_id = "preset-a1";
    (state.voice_bindings as unknown as Array<Record<string, unknown>>)[1].preset_id = "preset-a1";
    editorApiMock.getEditorState.mockResolvedValue(state);
    modelCatalogMock.getModelCatalogTree.mockResolvedValue([
      {
        model: {
          model_id: "model-a",
          model_revision: "rev-a",
          version_status: "supported",
          gpt_path_hint: "g.ckpt",
          sovits_path_hint: "s.pth",
          gpt_content_sha256: "g",
          sovits_content_sha256: "s",
          source: "managed",
          capabilities: [],
        },
        presets: [
          {
            preset_id: "preset-a1",
            preset_revision: "pr-a1",
            model_id: "model-a",
            model_revision: "rev-a",
            is_default: true,
            name: "默认",
            speaker_reference_audio_path: "a.wav",
            speaker_reference_text: "默认",
            speaker_reference_language: "zh",
            defaults: {},
            status: "ready",
          },
          {
            preset_id: "preset-a2",
            preset_revision: "pr-a2",
            model_id: "model-a",
            model_revision: "rev-a",
            is_default: false,
            name: "待删",
            speaker_reference_audio_path: "b.wav",
            speaker_reference_text: "待删",
            speaker_reference_language: "zh",
            defaults: {},
            status: "ready",
          },
        ],
      },
    ]);

    const { useWorkspaceEditor } = await import("../src/composables/useWorkspaceEditor");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const editor = useWorkspaceEditor();
    const panel = useParameterPanel();
    await editor.hydrateFromSession();
    await panel.loadPresetTree(true);

    // 先给 seg-1 选上未推理的 preset-a2，再切去选中 seg-2 并删除 preset-a2
    editor.selectSegment("seg-1", { autoPlay: false });
    await panel.selectModelPreset("model-a", "preset-a2");
    expect(editor.working.value.segments[0].bindingOverride?.preset_id).toBe("preset-a2");

    editor.selectSegment("seg-2", { autoPlay: false });
    const deleted = await panel.deletePresetInScope("model-a", "preset-a2");
    expect(deleted).toBe(true);
    // seg-1 上未推理的 preset-a2 应被自动清除回落到基线 preset-a1
    expect(editor.working.value.segments[0].bindingOverride).toBeNull();
    expect(editor.hasPendingChanges.value).toBe(false);
  });
});
