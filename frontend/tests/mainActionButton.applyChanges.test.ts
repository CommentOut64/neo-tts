import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { nextTick } from "vue";

const apiMock = vi.hoisted(() => ({
  applyChanges: vi.fn(),
  getModelCatalogTree: vi.fn().mockResolvedValue([]),
  commitSegmentRenderProfile: vi.fn(),
  commitSegmentRenderProfileBatch: vi.fn(),
  commitSegmentVoiceBinding: vi.fn(),
  commitSegmentVoiceBindingBatch: vi.fn(),
  commitSessionRenderProfile: vi.fn(),
  commitSessionVoiceBinding: vi.fn(),
  updateEdge: vi.fn(),
}));

const editSessionMock = {
  sessionStatus: { value: "ready" as const },
  formalStateStatus: { value: "ready" as const },
  snapshot: {
    value: {
      session_status: "ready",
      document_id: "doc-1",
      document_version: 3,
      default_render_profile_id: "profile-session",
      default_voice_binding_id: "binding-session",
      total_segment_count: 2,
      active_job: null,
      segments: [],
    },
  },
  segments: { value: [] as any[] },
  groups: { value: [] as any[] },
  renderProfiles: { value: [] as any[] },
  voiceBindings: { value: [] as any[] },
  edges: { value: [] as any[] },
  timeline: { value: null as any },
  refreshFormalSessionState: vi.fn().mockResolvedValue(undefined),
  refreshTimeline: vi.fn().mockResolvedValue(undefined),
};

const runtimeStateMock = {
  canMutate: { value: true },
  trackJob: vi.fn(),
  waitForJobTerminal: vi.fn().mockResolvedValue("completed"),
};

const processingMock = {
  isInteractionLocked: { value: false },
  startEdgeUpdate: vi.fn(),
  acceptJob: vi.fn(),
  fail: vi.fn(),
};

vi.mock("@/api/editSession", () => apiMock);
vi.mock("@/api/modelCatalog", () => ({
  getModelCatalogTree: apiMock.getModelCatalogTree,
}));
vi.mock("@/composables/useEditSession", async () => {
  const { ref } = await vi.importActual<typeof import("vue")>("vue");
  const wrapped = {
    sessionStatus: ref("ready"),
    formalStateStatus: ref("ready"),
    snapshot: ref(editSessionMock.snapshot.value),
    segments: ref(editSessionMock.segments.value),
    groups: ref(editSessionMock.groups.value),
    renderProfiles: ref(editSessionMock.renderProfiles.value),
    voiceBindings: ref(editSessionMock.voiceBindings.value),
    edges: ref(editSessionMock.edges.value),
    timeline: ref(null),
    refreshFormalSessionState: editSessionMock.refreshFormalSessionState,
    refreshTimeline: editSessionMock.refreshTimeline,
  };
  Object.assign(editSessionMock, wrapped);
  return {
    useEditSession: () => wrapped,
  };
});
vi.mock("@/composables/useRuntimeState", async () => {
  const { ref } = await vi.importActual<typeof import("vue")>("vue");
  const wrapped = {
    canMutate: ref(true),
    trackJob: runtimeStateMock.trackJob,
    waitForJobTerminal: runtimeStateMock.waitForJobTerminal,
  };
  Object.assign(runtimeStateMock, wrapped);
  return {
    useRuntimeState: () => wrapped,
  };
});
vi.mock("@/composables/useWorkspaceProcessing", async () => {
  const { ref } = await vi.importActual<typeof import("vue")>("vue");
  const wrapped = {
    isInteractionLocked: ref(false),
    startEdgeUpdate: processingMock.startEdgeUpdate,
    acceptJob: processingMock.acceptJob,
    fail: processingMock.fail,
  };
  Object.assign(processingMock, wrapped);
  return {
    useWorkspaceProcessing: () => wrapped,
  };
});

const baseDir = dirname(fileURLToPath(import.meta.url));

describe("Single-step applyChanges & debounced edge pause auto-sync (S5-3)", () => {
  beforeEach(async () => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    const { useSegmentStore } = await import("../src/composables/useSegmentStore");
    const { useSegmentSelection } = await import("../src/composables/useSegmentSelection");
    const store = useSegmentStore();
    useSegmentSelection().clearSelection();

    const seg1 = {
      segment_id: "seg-1",
      document_id: "doc-1",
      order_key: 0,
      previous_segment_id: null,
      next_segment_id: "seg-2",
      segment_kind: "speech" as const,
      text: "第一句。",
      text_language: "zh",
      render_version: 1,
      render_asset_id: "a1",
      group_id: null,
      render_profile_id: null,
      voice_binding_id: null,
      render_status: "ready" as const,
      segment_revision: 1,
      effective_duration_samples: 1000,
      inference_override: {},
      risk_flags: [],
      assembled_audio_span: [0, 1000] as [number, number],
    };
    const seg2 = {
      ...seg1,
      segment_id: "seg-2",
      order_key: 1,
      previous_segment_id: "seg-1",
      next_segment_id: null,
      text: "第二句。",
      render_asset_id: "a2",
    };
    const edge1 = {
      edge_id: "edge-1",
      document_id: "doc-1",
      left_segment_id: "seg-1",
      right_segment_id: "seg-2",
      pause_duration_seconds: 0.3,
      boundary_strategy: "latent_overlap_then_equal_power_crossfade",
      boundary_strategy_locked: false,
      effective_boundary_strategy: "latent_overlap_then_equal_power_crossfade",
      pause_sample_count: 9600,
      boundary_sample_count: 0,
      edge_status: "ready" as const,
      edge_version: 1,
    };

    editSessionMock.segments.value = [seg1, seg2];
    editSessionMock.edges.value = [edge1];
    store.hydrateFromSession(editSessionMock.snapshot.value as any, [seg1, seg2], [edge1]);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("改文本 + 改参数无需先提交参数，MainActionButton 单步直通 applyChanges", async () => {
    const mainBtnSrc = readFileSync(
      resolve(baseDir, "../src/components/workspace/MainActionButton.vue"),
      "utf8",
    );
    expect(mainBtnSrc).toContain("buildApplyChangesRequest");
    expect(mainBtnSrc).toContain("reconcileApplyResult");
    expect(mainBtnSrc).not.toContain("ParameterDraftBar");

    const { useSegmentStore } = await import("../src/composables/useSegmentStore");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const store = useSegmentStore();
    const panel = useParameterPanel();

    store.updateSegmentText("seg-1", "改写后的第一句。", { debounceMs: 0 });
    panel.updateRenderProfileField("speed", 1.25);
    await nextTick();

    const payload = store.buildApplyChangesRequest({ triggerRender: true });
    expect(payload.default_config_patch?.render_profile?.speed).toBe(1.25);
    expect(payload.segment_ops).toContainEqual({
      op: "update",
      segment_id: "seg-1",
      text: "改写后的第一句。",
    });
  });

  it("调整段间停顿在 300ms 防抖后自动调用 applyChanges 并保留未提交文本草稿", async () => {
    apiMock.applyChanges.mockResolvedValue({
      document_version: 4,
      id_mapping: {},
      job: null,
      snapshot: null,
      history: {
        can_undo: true,
        can_redo: false,
        undo_label: "停顿 0.30 -> 0.75",
        redo_label: null,
        cursor: 2,
        depth: 2,
      },
    });

    const { useSegmentStore } = await import("../src/composables/useSegmentStore");
    const { useParameterPanel } = await import("../src/composables/useParameterPanel");
    const { useSegmentSelection } = await import("../src/composables/useSegmentSelection");
    const store = useSegmentStore();
    const panel = useParameterPanel();
    const selection = useSegmentSelection();

    store.updateSegmentText("seg-1", "尚未提交的新文本", { debounceMs: 0 });
    selection.selectEdge("edge-1");
    await nextTick();

    panel.updateEdgeField("pause_duration_seconds", 0.75);
    vi.advanceTimersByTime(250);
    expect(apiMock.applyChanges).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(100);
    expect(apiMock.applyChanges).toHaveBeenCalledTimes(1);
    expect(apiMock.applyChanges).toHaveBeenCalledWith(
      expect.objectContaining({
        base_document_version: 3,
        edge_patches: [
          expect.objectContaining({
            left_id: "seg-1",
            right_id: "seg-2",
            pause_duration_seconds: 0.75,
          }),
        ],
        trigger_render: true,
      }),
    );
    expect(store.baseDocumentVersion.value).toBe(4);
    expect(store.visibleSegments.value[0].text).toBe("尚未提交的新文本");
  });
});
