import { beforeEach, describe, expect, it, vi } from "vitest";
import type { EditorStateResponse } from "../src/types/editSession";

function createDeferred<T>() {
  let resolve: ((value: T) => void) | null = null;
  const promise = new Promise<T>((innerResolve) => {
    resolve = innerResolve;
  });

  return {
    promise,
    resolve(value: T) {
      resolve?.(value);
    },
  };
}

const {
  apiMock,
  runtimeStateMock,
  timelineMock,
  inputDraftMock,
  draftPersistenceMock,
} = vi.hoisted(() => {
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const { ref } = require("vue");

  return {
    apiMock: {
      deleteSession: vi.fn(),
      getEditorState: vi.fn(),
      getSnapshot: vi.fn(),
      initializeSession: vi.fn(),
    },
    runtimeStateMock: {
      currentRenderJob: ref(null),
      trackJob: vi.fn(),
      resetSessionRuntime: vi.fn(),
      installRecoverableCheckpoint: vi.fn(),
    },
    timelineMock: {
      setTimeline: vi.fn(),
    },
    inputDraftMock: {
      text: ref(""),
      source: ref("manual"),
      isEmpty: ref(true),
      draftRevision: ref(0),
      lastSentToSessionRevision: ref(null),
      backfillFromAppliedText: vi.fn(),
      markSentToSession: vi.fn(),
      rememberLastSessionInitialText: vi.fn(),
      handoffFromWorkspace: vi.fn(),
      setText: vi.fn(),
    },
    draftPersistenceMock: {
      clearSnapshot: vi.fn(),
    },
  };
});

vi.mock("@/api/editSession", () => apiMock);
vi.mock("../src/composables/useRuntimeState", () => ({
  useRuntimeState: () => runtimeStateMock,
}));
vi.mock("../src/composables/useTimeline", () => ({
  useTimeline: () => timelineMock,
}));
vi.mock("../src/composables/useInputDraft", () => ({
  useInputDraft: () => inputDraftMock,
}));
vi.mock("../src/composables/useWorkspaceDraftPersistence", () => ({
  useWorkspaceDraftPersistence: () => draftPersistenceMock,
}));

function createReadySnapshot(documentVersion: number, profileId: string, bindingId: string) {
  return {
    session_status: "ready" as const,
    document_id: "doc-1",
    document_version: documentVersion,
    total_segment_count: 1,
    active_job: null,
    segments: [
      {
        raw_text: `正文-${documentVersion}`,
      },
    ],
    default_render_profile_id: profileId,
    default_voice_binding_id: bindingId,
  };
}

function createTimeline(documentVersion: number, timelineId: string, segmentId: string) {
  return {
    timeline_manifest_id: timelineId,
    document_id: "doc-1",
    document_version: documentVersion,
    timeline_version: documentVersion,
    sample_rate: 24000,
    playable_sample_span: [0, 100] as [number, number],
    block_entries: [],
    segment_entries: [
      {
        segment_id: segmentId,
        order_key: 1,
        start_sample: 0,
        end_sample: 100,
        render_status: "ready",
        group_id: null,
        render_profile_id: `profile-${documentVersion}`,
        voice_binding_id: `binding-${documentVersion}`,
      },
    ],
    edge_entries: [],
    markers: [],
  };
}

function createSegment(documentVersion: number, segmentId: string) {
  return {
    segment_id: segmentId,
    document_id: "doc-1",
    order_key: 1,
    previous_segment_id: null,
    next_segment_id: null,
    segment_kind: "speech" as const,
    stem: `第 ${documentVersion} 版`,
    terminal_raw: "",
    terminal_source: "synthetic" as const,
    text_language: "zh",
    render_version: documentVersion,
    render_asset_id: `asset-${documentVersion}`,
    group_id: null,
    render_profile_id: `profile-${documentVersion}`,
    voice_binding_id: `binding-${documentVersion}`,
    render_status: "ready" as const,
    segment_revision: documentVersion,
    effective_duration_samples: 100,
    inference_override: {},
    risk_flags: [],
    assembled_audio_span: [0, 100] as [number, number],
  };
}

function createEdge(documentVersion: number) {
  return {
    edge_id: `edge-${documentVersion}`,
    document_id: "doc-1",
    left_segment_id: `seg-${documentVersion}`,
    right_segment_id: `seg-${documentVersion + 1}`,
    pause_duration_seconds: 0.35 + documentVersion * 0.01,
    boundary_strategy: "crossfade",
    boundary_strategy_locked: false,
    effective_boundary_strategy: "crossfade",
    pause_sample_count: 20,
    boundary_sample_count: 4,
    edge_status: "ready" as const,
    edge_version: documentVersion,
  };
}

function createRenderProfile(documentVersion: number) {
  return {
    render_profile_id: `profile-${documentVersion}`,
    scope: "session" as const,
    name: `profile-${documentVersion}`,
    speed: 1 + documentVersion * 0.1,
    top_k: 10 + documentVersion,
    top_p: 0.9,
    temperature: 1,
    noise_scale: 0.35,
    reference_audio_path: null,
    reference_text: `参考-${documentVersion}`,
    reference_language: "zh",
    extra_overrides: {},
  };
}

function createVoiceBinding(documentVersion: number) {
  return {
    voice_binding_id: `binding-${documentVersion}`,
    scope: "session" as const,
    voice_id: `voice-${documentVersion}`,
    model_key: `voice-${documentVersion}`,
    gpt_path: `voice-${documentVersion}.ckpt`,
    sovits_path: `voice-${documentVersion}.pth`,
    speaker_meta: {},
  };
}

function createEditorState(
  documentVersion: number,
  overrides: Partial<EditorStateResponse> = {},
): EditorStateResponse {
  const snapshot = createReadySnapshot(
    documentVersion,
    `profile-${documentVersion}`,
    `binding-${documentVersion}`,
  ) as unknown as EditorStateResponse["snapshot"];
  return {
    state_revision: 1,
    project_id: "proj-1",
    workspace_id: "ws-1",
    session_status: "ready",
    document_id: "doc-1",
    document_version: documentVersion,
    head_snapshot_id: `snap-${documentVersion}`,
    snapshot,
    segments: [createSegment(documentVersion, `seg-${documentVersion}`) as unknown as EditorStateResponse["segments"][number]],
    edges: [createEdge(documentVersion) as unknown as EditorStateResponse["edges"][number]],
    groups: [],
    render_profiles: [createRenderProfile(documentVersion) as unknown as EditorStateResponse["render_profiles"][number]],
    voice_bindings: [createVoiceBinding(documentVersion) as unknown as EditorStateResponse["voice_bindings"][number]],
    timeline: createTimeline(documentVersion, `timeline-${documentVersion}`, `seg-${documentVersion}`) as unknown as EditorStateResponse["timeline"],
    history: {
      can_undo: false,
      can_redo: false,
      current_cursor: null,
      entries: [],
    } as unknown as EditorStateResponse["history"],
    active_job: null,
    checkpoint: null,
    checkpoint_working_snapshot: null,
    playback_coverage: "complete",
    ...overrides,
  };
}

describe("useEditSession formal state bundle", () => {
  beforeEach(() => {
    vi.resetModules();
    vi.clearAllMocks();
    runtimeStateMock.currentRenderJob.value = null;
    inputDraftMock.text.value = "";
    inputDraftMock.source.value = "manual";
    inputDraftMock.isEmpty.value = true;
    inputDraftMock.draftRevision.value = 0;
    inputDraftMock.lastSentToSessionRevision.value = null;
  });

  it("刷新ready会话会重新跟踪后端续跑/重推理任务，重复发现不重订阅", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();
    const activeJob = { job_id: "resume-in-flight", status: "rendering", progress: 0.4, message: "继续中" };
    const state = createEditorState(2, {
      active_job: activeJob as unknown as EditorStateResponse["active_job"],
      snapshot: {
        ...createReadySnapshot(2, "profile-2", "binding-2"),
        active_job: activeJob,
      } as unknown as EditorStateResponse["snapshot"],
    });
    apiMock.getEditorState.mockResolvedValue(state);
    await editSession.discoverSession();
    expect(runtimeStateMock.trackJob).toHaveBeenCalledExactlyOnceWith(activeJob);
    runtimeStateMock.currentRenderJob.value = activeJob;
    await editSession.discoverSession();
    expect(runtimeStateMock.trackJob).toHaveBeenCalledOnce();
  });

  it("发现后端空会话会清除旧checkpoint和运行态", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();
    apiMock.getEditorState.mockResolvedValue(
      createEditorState(0, {
        session_status: "empty",
        document_id: null,
        document_version: null,
        head_snapshot_id: null,
        snapshot: { session_status: "empty", active_job: null } as unknown as EditorStateResponse["snapshot"],
        segments: [],
        edges: [],
        timeline: null,
        playback_coverage: "none",
      }),
    );
    await editSession.discoverSession();
    expect(runtimeStateMock.resetSessionRuntime).toHaveBeenCalledOnce();
    expect(editSession.sessionStatus.value).toBe("empty");
    expect(editSession.snapshot.value).toBeNull();
    expect(editSession.checkpointWorkingSnapshot.value).toBeNull();
  });

  it("正式状态恢复时单次读取加载checkpoint及其完整工作快照，忽略其他文档的旧checkpoint", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();
    const checkpoint = { document_id: "doc-1", checkpoint_id: "cp-1" } as unknown as EditorStateResponse["checkpoint"];
    const workingProjection = {
      snapshot_id: "work-1",
      document_id: "doc-1",
      document_version: 2,
      default_render_profile_id: "profile-2",
      default_voice_binding_id: "binding-2",
      segments: [createSegment(2, "seg-2")],
      edges: [],
      groups: [],
      render_profiles: [createRenderProfile(2)],
      voice_bindings: [createVoiceBinding(2)],
      preset_resolution_map: {},
    } as unknown as EditorStateResponse["checkpoint_working_snapshot"];

    apiMock.getEditorState.mockResolvedValueOnce(
      createEditorState(2, {
        checkpoint,
        checkpoint_working_snapshot: workingProjection,
        playback_coverage: "partial",
      }),
    );
    await editSession.refreshFormalSessionState();
    expect(runtimeStateMock.installRecoverableCheckpoint).toHaveBeenLastCalledWith(checkpoint);
    expect(editSession.checkpointWorkingSnapshot.value).toEqual(workingProjection);
    expect(editSession.playbackCoverage.value).toBe("partial");

    apiMock.getEditorState.mockResolvedValueOnce(
      createEditorState(2, {
        checkpoint: { ...checkpoint!, document_id: "old-doc" },
        checkpoint_working_snapshot: workingProjection,
        playback_coverage: "complete",
      }),
    );
    await editSession.refreshFormalSessionState();
    expect(runtimeStateMock.installRecoverableCheckpoint).toHaveBeenLastCalledWith(null);
    expect(editSession.checkpointWorkingSnapshot.value).toBeNull();
  });

  it("清空会话使旧formal bundle失效，不会把旧checkpoint装回新工作区", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();
    const deferred = createDeferred<EditorStateResponse>();
    apiMock.getEditorState.mockReturnValueOnce(deferred.promise);
    const pending = editSession.refreshFormalSessionState();
    await Promise.resolve();
    editSession.resetSessionState();
    deferred.resolve(
      createEditorState(2, {
        checkpoint: { document_id: "doc-1", checkpoint_id: "stale-cp" } as unknown as EditorStateResponse["checkpoint"],
      }),
    );
    await pending;
    expect(editSession.sessionStatus.value).toBe("empty");
    expect(editSession.snapshot.value).toBeNull();
    expect(runtimeStateMock.installRecoverableCheckpoint).not.toHaveBeenCalled();
    expect(runtimeStateMock.resetSessionRuntime).toHaveBeenCalledOnce();
  });

  it("refreshFormalSessionState 在一致读取返回前不会暴露半刷新状态", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();

    editSession.sessionStatus.value = "ready";
    editSession.snapshot.value = createReadySnapshot(1, "profile-1", "binding-1") as unknown as EditorStateResponse["snapshot"];
    editSession.timeline.value = createTimeline(1, "timeline-1", "seg-1") as unknown as EditorStateResponse["timeline"];
    editSession.segments.value = [createSegment(1, "seg-1") as unknown as EditorStateResponse["segments"][number]];
    editSession.segmentsLoaded.value = true;
    editSession.edges.value = [createEdge(1) as unknown as EditorStateResponse["edges"][number]];
    editSession.edgesLoaded.value = true;
    editSession.groups.value = [];
    editSession.renderProfiles.value = [createRenderProfile(1) as unknown as EditorStateResponse["render_profiles"][number]];
    editSession.voiceBindings.value = [createVoiceBinding(1) as unknown as EditorStateResponse["voice_bindings"][number]];
    editSession.sessionResourcesLoaded.value = true;

    const stateDeferred = createDeferred<EditorStateResponse>();
    apiMock.getEditorState.mockReturnValueOnce(stateDeferred.promise);

    const refreshPromise = editSession.refreshFormalSessionState();
    await Promise.resolve();

    expect(editSession.snapshot.value?.document_version).toBe(1);
    expect(editSession.timeline.value?.timeline_manifest_id).toBe("timeline-1");
    expect(editSession.renderProfiles.value[0]?.render_profile_id).toBe("profile-1");
    expect(editSession.voiceBindings.value[0]?.voice_binding_id).toBe("binding-1");

    stateDeferred.resolve(createEditorState(2));
    await refreshPromise;

    expect(editSession.snapshot.value?.document_version).toBe(2);
    expect(editSession.timeline.value?.timeline_manifest_id).toBe("timeline-2");
    expect(editSession.renderProfiles.value[0]?.render_profile_id).toBe("profile-2");
    expect(editSession.voiceBindings.value[0]?.voice_binding_id).toBe("binding-2");
    expect(timelineMock.setTimeline).toHaveBeenCalledWith(
      expect.objectContaining({ timeline_manifest_id: "timeline-2" }),
    );
  });

  it("appliedText 会基于 segment display_text 口径派生", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();

    editSession.snapshot.value = {
      session_status: "ready",
      document_id: "doc-1",
      document_version: 1,
      total_segment_count: 2,
      active_job: null,
      segments: [
        {
          ...createSegment(1, "seg-1"),
          stem: "第一句",
          terminal_raw: "？！",
          terminal_closer_suffix: "”",
          terminal_source: "original",
          detected_language: "zh",
        },
        {
          ...createSegment(1, "seg-2"),
          order_key: 2,
          stem: "Hello world",
          terminal_raw: "",
          terminal_closer_suffix: "",
          terminal_source: "synthetic",
          detected_language: "en",
        },
      ],
      default_render_profile_id: "profile-1",
      default_voice_binding_id: "binding-1",
    } as unknown as EditorStateResponse["snapshot"];

    expect(editSession.appliedText.value).toBe('第一句？！”Hello world.');
  });

  it("旧的 formal refresh 晚到时不会覆盖更新的正式状态", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();

    const firstDeferred = createDeferred<EditorStateResponse>();
    apiMock.getEditorState
      .mockReturnValueOnce(firstDeferred.promise)
      .mockResolvedValueOnce(createEditorState(3));

    const firstRefresh = editSession.refreshFormalSessionState();
    const secondRefresh = editSession.refreshFormalSessionState();

    await secondRefresh;

    expect(editSession.snapshot.value?.document_version).toBe(3);
    expect(editSession.renderProfiles.value[0]?.render_profile_id).toBe("profile-3");
    expect(editSession.voiceBindings.value[0]?.voice_binding_id).toBe("binding-3");

    firstDeferred.resolve(createEditorState(2));
    await firstRefresh;

    expect(editSession.snapshot.value?.document_version).toBe(3);
    expect(editSession.timeline.value?.timeline_manifest_id).toBe("timeline-3");
    expect(editSession.renderProfiles.value[0]?.render_profile_id).toBe("profile-3");
    expect(editSession.voiceBindings.value[0]?.voice_binding_id).toBe("binding-3");
  });

  it("syncFromEditorState 会同步更新 timeline 与正式资源供播放器消费", async () => {
    const { useEditSession } = await import("../src/composables/useEditSession");
    const editSession = useEditSession();

    const nextState = createEditorState(4);
    editSession.syncFromEditorState(nextState);

    expect(editSession.snapshot.value?.document_version).toBe(4);
    expect(editSession.timeline.value?.timeline_manifest_id).toBe("timeline-4");
    expect(timelineMock.setTimeline).toHaveBeenCalledWith(
      expect.objectContaining({ timeline_manifest_id: "timeline-4" }),
    );
  });
});
