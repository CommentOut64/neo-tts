import { computed, ref, shallowRef } from "vue";
import {
  applyChanges,
  deleteSession,
  getEditorOperationReceipt,
  getEditorState,
  getRenderJob,
  materializeCheckpoint,
  redoEditSession,
  rerenderSegment,
  resolveEditorOperation,
  resumeRenderJob,
  undoEditSession,
} from "@/api/editSession";
import { extractStatusCode } from "@/api/requestSupport";
import { useEditSession } from "@/composables/useEditSession";
import { usePlayback } from "@/composables/usePlayback";
import {
  degradeActiveProjectToReadOnly,
  useProjectCapability,
} from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useWorkspaceDraftPersistence } from "@/composables/useWorkspaceDraftPersistence";
import type {
  ApplyChangesRequest,
  ApplyChangesResponse,
  EditSessionSnapshot,
  EditorOperationReceipt,
  EditorStateResponse,
  FencedOperationMeta,
  MaterializeCheckpointRequest,
  MaterializeCheckpointResponse,
  RenderJobEventType,
  RenderJobResponse,
  RenderJobStatus,
  RenderProfilePatch,
  ResolveOperationRequest,
  VoiceBindingPatch,
} from "@/types/editSession";
import {
  AUTOPLAY_SELECT_DELAY_MS,
  DRAFT_SAVE_DEBOUNCE_MS,
  EDGE_AUTOSYNC_DEBOUNCE_MS,
  TYPING_HISTORY_DEBOUNCE_MS,
  type CommittedBaseline,
  type EditorLayoutMode,
  type EditorTxState,
  type PausedSubmission,
  type PendingRemoteOperationContext,
  type SelectionState,
  type WorkingDraft,
  type WorkspaceDocState,
  type WorkspaceDraftDiff,
} from "@/types/workspaceEditor";
import {
  applyDefaultsToAllSegments as kernelApplyDefaultsToAllSegments,
  applyWorkspaceDraftDiff,
  buildApplyChangesRequest,
  buildPausedWorkingDraft,
  clearLocalHistory,
  cloneWorkingDraft,
  completeSegmentTerminalPunctuation,
  createEmptyDocState,
  deleteSegments as kernelDeleteSegments,
  deriveEditorDiff,
  exportWorkspaceDraftDiff,
  findEligibleAutoSyncEdge,
  hydrateFromEditorState,
  insertSegmentAfter as kernelInsertSegmentAfter,
  mergeWithNextSegment as kernelMergeWithNextSegment,
  patchEdge as kernelPatchEdge,
  patchProjectDefaults as kernelPatchProjectDefaults,
  patchSegmentsConfig as kernelPatchSegmentsConfig,
  pushHistoryCheckpoint,
  reconcileWorkingPresetsWithCatalog as kernelReconcileWorkingPresetsWithCatalog,
  redoLocalHistory,
  reorderSegments as kernelReorderSegments,
  resolveEdgeKey,
  resolveUid,
  sanitizeSelection,
  splitSegmentAt as kernelSplitSegmentAt,
  undoLocalHistory,
  updateMultipleSegmentsText as kernelUpdateMultipleSegmentsText,
  updateSegmentText as kernelUpdateSegmentText,
  type SegmentConfigPatchInput,
} from "@/utils/workspaceDocKernel";
import type { CatalogTreeItem } from "@/api/modelCatalog";
import {
  WORKSPACE_DRAFT_SCHEMA_VERSION,
  type WorkspaceDraftMode,
  type WorkspaceDraftSnapshot,
} from "@/utils/workspaceDraftSnapshot";

export interface WorkspaceEditorDeps {
  api: {
    getEditorState: () => Promise<EditorStateResponse>;
    applyChanges: (body: ApplyChangesRequest, meta?: FencedOperationMeta) => Promise<ApplyChangesResponse>;
    rerenderSegment: (segmentId: string, meta?: FencedOperationMeta) => Promise<RenderJobResponse>;
    undoEditSession: (meta?: FencedOperationMeta) => Promise<EditSessionSnapshot>;
    redoEditSession: (meta?: FencedOperationMeta) => Promise<EditSessionSnapshot>;
    resumeRenderJob: (jobId: string, meta?: FencedOperationMeta) => Promise<RenderJobResponse>;
    materializeCheckpoint: (
      checkpointId: string,
      body: MaterializeCheckpointRequest,
      meta?: FencedOperationMeta,
    ) => Promise<MaterializeCheckpointResponse>;
    deleteSession: (meta?: FencedOperationMeta) => Promise<void>;
    getEditorOperationReceipt: (clientRequestId: string) => Promise<EditorOperationReceipt>;
    resolveEditorOperation: (
      clientRequestId: string,
      body: ResolveOperationRequest,
    ) => Promise<EditorOperationReceipt>;
    getRenderJob?: (jobId: string) => Promise<RenderJobResponse>;
  };
  runtime: {
    trackJob: (
      job: RenderJobResponse,
      options?: { initialRendering?: boolean; refreshSessionOnTerminal?: boolean },
    ) => void;
    waitForJobTerminal: (jobId: string) => Promise<"completed" | "failed" | "paused" | "cancelled_partial">;
    clearPausedCheckpointState: () => void;
    resetSessionRuntime: () => void;
    installRecoverableCheckpoint: (cp: EditorStateResponse["checkpoint"]) => void;
    onRenderJobEvent?: (
      listener: (event: {
        type: RenderJobEventType;
        payload: any;
        jobId: string | null;
      }) => void,
    ) => () => void;
  };
  playback: {
    pause: () => void;
    seekToSegment?: (segmentId: string) => boolean | void;
    play?: () => Promise<void> | void;
  };
  persistence: {
    saveSnapshot: (snapshot: WorkspaceDraftSnapshot) => void;
    readCompatibleSnapshot: (input: {
      documentId: string;
      documentVersion: number;
      segmentIds: string[];
    }) => WorkspaceDraftSnapshot | null;
    clearSnapshot: (documentId: string) => void;
  };
  isReadOnly: () => boolean;
  onReadOnlyLocked?: (reason: string) => void;
  onSessionStateSynced?: (state: EditorStateResponse) => void;
  createRequestId?: () => string;
}

function defaultCreateRequestId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `req-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function toDraftMode(layout: EditorLayoutMode): WorkspaceDraftMode {
  return layout === "composition" ? "preview" : "editing";
}

function fromDraftMode(mode: WorkspaceDraftMode): EditorLayoutMode {
  return mode === "preview" ? "composition" : "list";
}

function readHttpStatus(error: unknown): number | null {
  const fromAxios = extractStatusCode(error);
  if (fromAxios !== null) return fromAxios;
  if (error && typeof error === "object") {
    const rec = error as { status?: unknown; response?: { status?: unknown } };
    if (typeof rec.response?.status === "number") return rec.response.status;
    if (typeof rec.status === "number") return rec.status;
  }
  return null;
}

function isExplicitRejectionError(error: unknown): boolean {
  const status = readHttpStatus(error);
  return status !== null && status >= 400 && status < 500 && status !== 408 && status !== 429;
}

function isTerminalStatus(status: RenderJobStatus | string | null | undefined): boolean {
  return status === "completed" || status === "failed" || status === "paused" || status === "cancelled_partial";
}

export function createWorkspaceEditor(deps: WorkspaceEditorDeps) {
  const doc = shallowRef<WorkspaceDocState>(createEmptyDocState());
  const selection = shallowRef<SelectionState>({ kind: "global" });
  const txState = ref<EditorTxState>("idle");
  const layoutMode = ref<EditorLayoutMode>("list");
  const editingUid = ref<string | null>(null);
  const isCompositionEditing = ref<boolean>(false);
  const autoPlayEnabled = ref<boolean>(true);
  const pausedSubmission = shallowRef<PausedSubmission | null>(null);
  const pendingOp = shallowRef<PendingRemoteOperationContext | null>(null);
  const lastError = ref<string | null>(null);
  const lastStateRevision = ref<number>(0);
  const streamingRenderingUid = ref<string | null>(null);
  const streamingCompletedByUid = ref<
    Record<string, { renderAssetId: string; effectiveDurationSamples: number | null }>
  >({});

  let txEpoch = 0;
  let localMutationSeq = 0;
  let voiceEpoch = 0;
  let lastHydrationKey: string | null = null;
  let pendingApplyAfterEdgeSync = false;
  let hostMounted = false;

  // 有限生命周期定时器与手势检查点
  let typingTimer: ReturnType<typeof setTimeout> | null = null;
  let typingBeforeWorking: { uid: string; label: string; working: WorkingDraft } | null = null;
  let sliderBeforeWorking: { label: string; working: WorkingDraft } | null = null;
  let autoPlayTimer: ReturnType<typeof setTimeout> | null = null;
  let draftSaveTimer: ReturnType<typeof setTimeout> | null = null;
  let edgeAutoSyncTimer: ReturnType<typeof setTimeout> | null = null;

  const genRequestId = deps.createRequestId ?? defaultCreateRequestId;

  // ---------- 派生投影 ----------

  const baseline = computed<CommittedBaseline | null>(() => doc.value.baseline);
  const working = computed<WorkingDraft>(() => doc.value.working);
  const segments = computed(() => {
    const rawSegments = doc.value.working.segments;
    const activeUid = streamingRenderingUid.value;
    const completedMap = streamingCompletedByUid.value;
    if (activeUid === null && Object.keys(completedMap).length === 0) {
      return rawSegments;
    }
    return rawSegments.map((seg) => {
      const completed = completedMap[seg.uid];
      if (completed) {
        return {
          ...seg,
          audioState: "ready" as const,
          renderAssetId: completed.renderAssetId,
          effectiveDurationSamples:
            completed.effectiveDurationSamples ?? seg.effectiveDurationSamples,
        };
      }
      if (activeUid === seg.uid) {
        return {
          ...seg,
          audioState: "rendering" as const,
        };
      }
      return seg;
    });
  });
  const edges = computed(() => doc.value.working.edges);
  const projectDefaults = computed(() => doc.value.working.projectDefaults);

  const derivedDiff = computed(() => deriveEditorDiff(doc.value.baseline, doc.value.working));
  const hasPendingTextChanges = computed(() => derivedDiff.value.hasPendingTextChanges);
  const orderDirty = computed(() => derivedDiff.value.orderDirty);
  const hasPendingParamChanges = computed(() => derivedDiff.value.hasPendingParamChanges);
  const hasPendingEdgeChanges = computed(() => derivedDiff.value.hasPendingEdgeChanges);
  const hasPendingDefaultChanges = computed(() => derivedDiff.value.hasPendingDefaultChanges);
  const hasPendingChanges = computed(() => derivedDiff.value.hasPendingChanges);
  const pendingRenderCount = computed(() => derivedDiff.value.pendingRenderCount);
  const draftSignature = computed(() => `${layoutMode.value}|${derivedDiff.value.draftSignature}`);

  const isEditingText = computed(() => editingUid.value !== null || isCompositionEditing.value);

  const canUndoLocal = computed(() => doc.value.undoStack.length > 0);
  const canRedoLocal = computed(() => doc.value.redoStack.length > 0);
  // 双历史栈分支规则（F2）：存在未提交本地修改时禁止静默跨层调用后端 undo/redo 覆盖工作态
  const canUndo = computed(
    () =>
      canUndoLocal.value ||
      (!hasPendingChanges.value && Boolean(doc.value.baseline?.backendHistory.can_undo)),
  );
  const canRedo = computed(
    () =>
      canRedoLocal.value ||
      (!hasPendingChanges.value && Boolean(doc.value.baseline?.backendHistory.can_redo)),
  );

  const activePausedCheckpoint = computed(() => pausedSubmission.value?.checkpoint ?? null);

  const canWriteLocal = computed(
    () =>
      doc.value.baseline !== null &&
      txState.value === "idle" &&
      pausedSubmission.value === null &&
      !deps.isReadOnly(),
  );

  const canStartRemoteTx = computed(
    () => txState.value === "idle" && !deps.isReadOnly(),
  );

  const isBusy = computed(() => txState.value !== "idle");

  // ---------- 定时器与手势管理 ----------

  function cancelAutoPlayTimer() {
    if (autoPlayTimer !== null) {
      clearTimeout(autoPlayTimer);
      autoPlayTimer = null;
    }
  }

  function cancelDraftSaveTimer() {
    if (draftSaveTimer !== null) {
      clearTimeout(draftSaveTimer);
      draftSaveTimer = null;
    }
  }

  function cancelEdgeAutoSyncTimer() {
    if (edgeAutoSyncTimer !== null) {
      clearTimeout(edgeAutoSyncTimer);
      edgeAutoSyncTimer = null;
    }
  }

  function isWorkingSnapshotTextEqual(a: WorkingDraft, b: WorkingDraft): boolean {
    if (a.segments.length !== b.segments.length || a.edges.length !== b.edges.length) {
      return false;
    }
    return JSON.stringify(a) === JSON.stringify(b);
  }

  function flushTypingHistory() {
    if (typingTimer !== null) {
      clearTimeout(typingTimer);
      typingTimer = null;
    }
    if (typingBeforeWorking) {
      const { working: before, label } = typingBeforeWorking;
      typingBeforeWorking = null;
      if (!isWorkingSnapshotTextEqual(before, doc.value.working)) {
        doc.value = pushHistoryCheckpoint(doc.value, before, doc.value.working, label);
      }
    }
  }

  /**
   * 退出编辑态（失焦或切换段落）时补全缺失句末标点，确保展示态与基线一致且不残留无意义历史栈。
   */
  function completeMissingSegmentTerminals(targetUids?: string[] | null) {
    const baseline = doc.value.baseline;
    if (!baseline) return;
    const targetSet = targetUids ? new Set(targetUids) : null;
    let changed = false;
    const nextSegments = doc.value.working.segments.map((seg) => {
      const base = seg.serverId ? baseline.segmentsByServerId[seg.serverId] ?? null : null;
      const shouldInspect = targetSet
        ? targetSet.has(seg.uid)
        : !base || seg.text !== base.text;
      if (!shouldInspect) {
        return seg;
      }
      const completed = completeSegmentTerminalPunctuation(seg, base);
      if (completed === seg.text) {
        return seg;
      }
      changed = true;
      return { ...seg, text: completed };
    });
    if (!changed) return;

    const nextWorking = { ...doc.value.working, segments: nextSegments };
    // 若防抖已先把“删掉标点前”的快照压入 undoStack，恢复一致后撤销栈顶的冗余空步
    let nextUndo = doc.value.undoStack;
    while (
      nextUndo.length > 0 &&
      isWorkingSnapshotTextEqual(nextUndo[nextUndo.length - 1].working, nextWorking)
    ) {
      nextUndo = nextUndo.slice(0, -1);
    }
    doc.value = {
      ...doc.value,
      working: nextWorking,
      undoStack: nextUndo,
    };
    localMutationSeq += 1;
    scheduleDraftSave();
  }

  function flushSliderHistory() {
    if (sliderBeforeWorking) {
      const { working: before, label } = sliderBeforeWorking;
      sliderBeforeWorking = null;
      if (!isWorkingSnapshotTextEqual(before, doc.value.working)) {
        doc.value = pushHistoryCheckpoint(doc.value, before, doc.value.working, label);
      }
    }
  }

  function flushAllPendingHistory() {
    flushTypingHistory();
    flushSliderHistory();
  }

  function flushDraftSync() {
    cancelDraftSaveTimer();
    const base = doc.value.baseline;
    if (!base) return;
    if (pausedSubmission.value) return;
    const diff = derivedDiff.value;
    const hasCustomLayout = layoutMode.value === "composition";
    if (!diff.hasPendingChanges && !hasCustomLayout) {
      deps.persistence.clearSnapshot(base.documentId);
      return;
    }
    const draftDiff = exportWorkspaceDraftDiff(base, doc.value.working, diff);
    deps.persistence.saveSnapshot({
      schemaVersion: WORKSPACE_DRAFT_SCHEMA_VERSION,
      documentId: base.documentId,
      documentVersion: base.documentVersion,
      segmentIds: [...base.orderedServerIds],
      mode: toDraftMode(layoutMode.value),
      draftDiff,
      updatedAt: new Date().toISOString(),
    });
  }

  function scheduleDraftSave() {
    cancelDraftSaveTimer();
    if (!doc.value.baseline || pausedSubmission.value) return;
    draftSaveTimer = setTimeout(() => {
      draftSaveTimer = null;
      flushDraftSync();
    }, DRAFT_SAVE_DEBOUNCE_MS);
  }

  function scheduleEdgeAutoSyncIfEligible() {
    cancelEdgeAutoSyncTimer();
    if (!canWriteLocal.value) return;
    const eligible = findEligibleAutoSyncEdge(doc.value.baseline, doc.value.working, derivedDiff.value);
    if (!eligible) return;
    const scheduledEpoch = txEpoch;
    edgeAutoSyncTimer = setTimeout(() => {
      edgeAutoSyncTimer = null;
      if (scheduledEpoch !== txEpoch || !canWriteLocal.value) return;
      void runEdgeAutoSync();
    }, EDGE_AUTOSYNC_DEBOUNCE_MS);
  }

  // ---------- 同步原子发布 ----------

  function publishLocalTransition(
    nextDoc: WorkspaceDocState,
    nextSelection: SelectionState,
    nextEditingUid: string | null,
    options: { rescheduleEdgeSync?: boolean } = {},
  ) {
    const prunedSelection = sanitizeSelection(nextDoc.working, nextSelection);
    const prunedEditingUid =
      nextEditingUid && nextDoc.working.segments.some((s) => s.uid === nextEditingUid)
        ? nextEditingUid
        : null;
    doc.value = nextDoc;
    localMutationSeq += 1;
    selection.value = prunedSelection;
    editingUid.value = prunedEditingUid;
    scheduleDraftSave();
    if (options.rescheduleEdgeSync !== false) {
      scheduleEdgeAutoSyncIfEligible();
    } else {
      cancelEdgeAutoSyncTimer();
    }
  }

  // ---------- 选区与自动播放 ----------

  function scheduleAutoPlayForUid(uid: string) {
    cancelAutoPlayTimer();
    if (!autoPlayEnabled.value || txState.value !== "idle" || isEditingText.value) return;
    const capturedEpoch = txEpoch;
    autoPlayTimer = setTimeout(() => {
      autoPlayTimer = null;
      if (
        capturedEpoch !== txEpoch ||
        !autoPlayEnabled.value ||
        txState.value !== "idle" ||
        isEditingText.value
      ) {
        return;
      }
      const seg = doc.value.working.segments.find((s) => s.uid === uid);
      if (!seg || !seg.serverId || seg.audioState !== "ready" || !seg.renderAssetId) {
        return;
      }
      const seekOk = deps.playback.seekToSegment?.(seg.serverId);
      if (seekOk !== false) {
        void deps.playback.play?.();
      }
    }, AUTOPLAY_SELECT_DELAY_MS);
  }

  function selectSegment(idOrUid: string, options: { autoPlay?: boolean } = {}) {
    const uid = resolveUid(doc.value.working, idOrUid);
    if (!uid) return;
    selection.value = { kind: "segments", uids: [uid], primaryUid: uid };
    if (options.autoPlay !== false && autoPlayEnabled.value) {
      scheduleAutoPlayForUid(uid);
    } else {
      cancelAutoPlayTimer();
    }
  }

  function toggleSelectSegment(idOrUid: string) {
    cancelAutoPlayTimer();
    const uid = resolveUid(doc.value.working, idOrUid);
    if (!uid) return;
    if (selection.value.kind !== "segments") {
      selection.value = { kind: "segments", uids: [uid], primaryUid: uid };
      return;
    }
    const existing = new Set(selection.value.uids);
    if (existing.has(uid)) {
      existing.delete(uid);
      const remaining = Array.from(existing);
      if (remaining.length === 0) {
        selection.value = { kind: "global" };
      } else {
        const nextPrimary =
          selection.value.primaryUid === uid
            ? remaining[remaining.length - 1]
            : selection.value.primaryUid;
        selection.value = { kind: "segments", uids: remaining, primaryUid: nextPrimary };
      }
    } else {
      existing.add(uid);
      selection.value = { kind: "segments", uids: Array.from(existing), primaryUid: uid };
    }
  }

  function rangeSelectSegment(idOrUid: string) {
    cancelAutoPlayTimer();
    const uid = resolveUid(doc.value.working, idOrUid);
    if (!uid) return;
    const allUids = doc.value.working.segments.map((s) => s.uid);
    const primary =
      selection.value.kind === "segments" ? selection.value.primaryUid : null;
    if (!primary) {
      selection.value = { kind: "segments", uids: [uid], primaryUid: uid };
      return;
    }
    const startIdx = allUids.indexOf(primary);
    const endIdx = allUids.indexOf(uid);
    if (startIdx === -1 || endIdx === -1) {
      selection.value = { kind: "segments", uids: [uid], primaryUid: uid };
      return;
    }
    const [min, max] = startIdx <= endIdx ? [startIdx, endIdx] : [endIdx, startIdx];
    selection.value = {
      kind: "segments",
      uids: allUids.slice(min, max + 1),
      primaryUid: primary,
    };
  }

  function selectEdge(edgeIdOrKey: string) {
    cancelAutoPlayTimer();
    const key = resolveEdgeKey(doc.value.working, edgeIdOrKey);
    if (!key) return;
    selection.value = { kind: "edge", edgeKey: key };
  }

  function clearSelection() {
    cancelAutoPlayTimer();
    selection.value = { kind: "global" };
  }

  function selectAllSegments() {
    cancelAutoPlayTimer();
    const allUids = doc.value.working.segments.map((s) => s.uid);
    if (allUids.length === 0) {
      return;
    }
    const currentPrimary =
      selection.value.kind === "segments" && allUids.includes(selection.value.primaryUid)
        ? selection.value.primaryUid
        : allUids[0];
    selection.value = {
      kind: "segments",
      uids: allUids,
      primaryUid: currentPrimary,
    };
  }

  function setAutoPlayEnabled(enabled: boolean) {
    autoPlayEnabled.value = enabled;
    if (!enabled) {
      cancelAutoPlayTimer();
    }
  }

  function startEditingSegment(idOrUid: string) {
    cancelAutoPlayTimer();
    if (!canWriteLocal.value) return;
    const uid = resolveUid(doc.value.working, idOrUid);
    if (!uid) return;
    if (editingUid.value && editingUid.value !== uid) {
      completeMissingSegmentTerminals([editingUid.value]);
      flushTypingHistory();
    }
    editingUid.value = uid;
    selection.value = { kind: "segments", uids: [uid], primaryUid: uid };
  }

  function setCompositionEditing(active: boolean) {
    if (active) {
      cancelAutoPlayTimer();
      isCompositionEditing.value = true;
      return;
    }
    if (!isCompositionEditing.value) return;
    isCompositionEditing.value = false;
    stopEditingSegment();
  }

  function stopEditingSegment(idOrUid?: string) {
    const targetUid = idOrUid
      ? resolveUid(doc.value.working, idOrUid)
      : editingUid.value;
    completeMissingSegmentTerminals(targetUid ? [targetUid] : null);
    flushTypingHistory();
    editingUid.value = null;
    isCompositionEditing.value = false;
  }

  function switchLayoutMode(nextMode: EditorLayoutMode) {
    if (layoutMode.value === nextMode) return;
    cancelAutoPlayTimer();
    stopEditingSegment();
    flushSliderHistory();
    layoutMode.value = nextMode;
    scheduleDraftSave();
  }

  // ---------- 本地编辑意图 ----------

  function updateSegmentText(idOrUid: string, nextText: string): boolean {
    if (!canWriteLocal.value) return false;
    const uid = resolveUid(doc.value.working, idOrUid);
    if (!uid) return false;
    flushSliderHistory();
    if (typingBeforeWorking && typingBeforeWorking.uid !== uid) {
      flushTypingHistory();
    }
    const before = cloneWorkingDraft(doc.value.working);
    const result = kernelUpdateSegmentText(
      doc.value.working,
      selection.value,
      editingUid.value,
      uid,
      nextText,
    );
    if (!result.changed) return false;

    if (!typingBeforeWorking) {
      typingBeforeWorking = { uid, label: result.historyLabel, working: before };
    }
    if (typingTimer !== null) clearTimeout(typingTimer);
    typingTimer = setTimeout(() => {
      flushTypingHistory();
    }, TYPING_HISTORY_DEBOUNCE_MS);

    publishLocalTransition(
      { ...doc.value, working: result.nextWorking },
      result.nextSelection,
      result.nextEditingUid,
      { rescheduleEdgeSync: false },
    );
    return true;
  }

  function updateMultipleSegmentsText(
    updates: Array<{ idOrUid: string; text: string }>,
    historyLabel = "编辑组合文本",
  ): boolean {
    if (!canWriteLocal.value || updates.length === 0) return false;
    const resolved: Array<{ uid: string; text: string }> = [];
    for (const item of updates) {
      const uid = resolveUid(doc.value.working, item.idOrUid);
      if (uid) {
        resolved.push({ uid, text: item.text });
      }
    }
    if (resolved.length === 0) return false;
    if (resolved.length === 1) {
      return updateSegmentText(resolved[0].uid, resolved[0].text);
    }
    return applyImmediateLocalMutation(
      () =>
        kernelUpdateMultipleSegmentsText(
          doc.value.working,
          selection.value,
          editingUid.value,
          resolved,
          historyLabel,
        ),
      { rescheduleEdgeSync: false },
    );
  }

  function applyImmediateLocalMutation(
    mutator: () => {
      nextWorking: WorkingDraft;
      nextSelection: SelectionState;
      nextEditingUid: string | null;
      historyLabel: string;
      changed: boolean;
    },
    options: { rescheduleEdgeSync?: boolean } = {},
  ): boolean {
    if (!canWriteLocal.value) return false;
    flushAllPendingHistory();
    cancelAutoPlayTimer();
    const before = cloneWorkingDraft(doc.value.working);
    const result = mutator();
    if (!result.changed) return false;
    const nextDoc = pushHistoryCheckpoint(doc.value, before, result.nextWorking, result.historyLabel);
    publishLocalTransition(nextDoc, result.nextSelection, result.nextEditingUid, options);
    return true;
  }

  function insertSegmentAfter(afterIdOrUid: string | null, text = "", textLanguage?: string): string | null {
    if (!canWriteLocal.value) return null;
    const afterUid = afterIdOrUid === null ? null : resolveUid(doc.value.working, afterIdOrUid);
    let createdUid: string | null = null;
    applyImmediateLocalMutation(
      () => {
        const res = kernelInsertSegmentAfter(
          doc.value.baseline,
          doc.value.working,
          selection.value,
          afterUid,
          text,
          textLanguage,
        );
        createdUid = res.createdUid;
        return res;
      },
      { rescheduleEdgeSync: false },
    );
    return createdUid;
  }

  function deleteSegments(idsOrUids: string[]): boolean {
    const uids = idsOrUids
      .map((id) => resolveUid(doc.value.working, id))
      .filter((u): u is string => u !== null);
    return applyImmediateLocalMutation(
      () =>
        kernelDeleteSegments(
          doc.value.baseline,
          doc.value.working,
          selection.value,
          editingUid.value,
          uids,
        ),
      { rescheduleEdgeSync: false },
    );
  }

  function splitSegmentAt(idOrUid: string, splitOffset: number): string | null {
    const uid = resolveUid(doc.value.working, idOrUid);
    if (!uid) return null;
    let createdUid: string | null = null;
    applyImmediateLocalMutation(
      () => {
        const res = kernelSplitSegmentAt(
          doc.value.baseline,
          doc.value.working,
          selection.value,
          uid,
          splitOffset,
        );
        createdUid = res.createdUid;
        return res;
      },
      { rescheduleEdgeSync: false },
    );
    return createdUid;
  }

  function mergeWithNextSegment(idOrUid: string): boolean {
    const uid = resolveUid(doc.value.working, idOrUid);
    if (!uid) return false;
    return applyImmediateLocalMutation(
      () =>
        kernelMergeWithNextSegment(
          doc.value.baseline,
          doc.value.working,
          selection.value,
          uid,
        ),
      { rescheduleEdgeSync: false },
    );
  }

  function reorderSegments(orderedIdsOrUids: string[]): boolean {
    const uids = orderedIdsOrUids
      .map((id) => resolveUid(doc.value.working, id))
      .filter((u): u is string => u !== null);
    return applyImmediateLocalMutation(
      () =>
        kernelReorderSegments(
          doc.value.baseline,
          doc.value.working,
          selection.value,
          editingUid.value,
          uids,
        ),
      { rescheduleEdgeSync: false },
    );
  }

  function beginSliderGesture(label = "调整参数") {
    if (!canWriteLocal.value) return;
    flushTypingHistory();
    if (!sliderBeforeWorking) {
      sliderBeforeWorking = { label, working: cloneWorkingDraft(doc.value.working) };
    }
  }

  function commitSliderGesture() {
    const hadGesture = sliderBeforeWorking !== null;
    flushSliderHistory();
    if (hadGesture) {
      // 边停顿滑块手势结束后再启动 300ms 自动同步，避免拖动停留期间提前提交（F5）
      scheduleEdgeAutoSyncIfEligible();
    }
  }

  function patchSegmentsConfig(
    idsOrUids: string[],
    patch: SegmentConfigPatchInput,
    options: { historyLabel?: string; expectedVoiceEpoch?: number; inSliderGesture?: boolean } = {},
  ): boolean {
    if (!canWriteLocal.value) return false;
    if (options.expectedVoiceEpoch !== undefined && options.expectedVoiceEpoch !== voiceEpoch) {
      return false;
    }
    const uids = idsOrUids
      .map((id) => resolveUid(doc.value.working, id))
      .filter((u): u is string => u !== null);
    if (options.inSliderGesture ?? sliderBeforeWorking !== null) {
      const res = kernelPatchSegmentsConfig(
        doc.value.baseline,
        doc.value.working,
        selection.value,
        editingUid.value,
        uids,
        patch,
        options.historyLabel,
      );
      if (!res.changed) return false;
      publishLocalTransition(
        { ...doc.value, working: res.nextWorking },
        res.nextSelection,
        res.nextEditingUid,
        { rescheduleEdgeSync: false },
      );
      return true;
    }
    return applyImmediateLocalMutation(
      () =>
        kernelPatchSegmentsConfig(
          doc.value.baseline,
          doc.value.working,
          selection.value,
          editingUid.value,
          uids,
          patch,
          options.historyLabel,
        ),
      { rescheduleEdgeSync: false },
    );
  }

  function patchProjectDefaults(
    patch: {
      renderProfilePatch?: RenderProfilePatch;
      voiceBindingPatch?: VoiceBindingPatch;
      applyDefaultToAll?: boolean;
      defaultPauseDurationSeconds?: number;
    },
    options: { historyLabel?: string; expectedVoiceEpoch?: number; inSliderGesture?: boolean } = {},
  ): boolean {
    if (!canWriteLocal.value) return false;
    if (options.expectedVoiceEpoch !== undefined && options.expectedVoiceEpoch !== voiceEpoch) {
      return false;
    }
    if (options.inSliderGesture ?? sliderBeforeWorking !== null) {
      const res = kernelPatchProjectDefaults(
        doc.value.baseline,
        doc.value.working,
        selection.value,
        editingUid.value,
        patch,
        options.historyLabel,
      );
      if (!res.changed) return false;
      publishLocalTransition(
        { ...doc.value, working: res.nextWorking },
        res.nextSelection,
        res.nextEditingUid,
        { rescheduleEdgeSync: false },
      );
      return true;
    }
    return applyImmediateLocalMutation(
      () =>
        kernelPatchProjectDefaults(
          doc.value.baseline,
          doc.value.working,
          selection.value,
          editingUid.value,
          patch,
          options.historyLabel,
        ),
      { rescheduleEdgeSync: false },
    );
  }

  function applyDefaultsToAllSegments(
    options: { historyLabel?: string } = {},
  ): boolean {
    if (!canWriteLocal.value) return false;
    return applyImmediateLocalMutation(
      () =>
        kernelApplyDefaultsToAllSegments(
          doc.value.working,
          selection.value,
          editingUid.value,
          options.historyLabel,
        ),
      { rescheduleEdgeSync: false },
    );
  }

  function patchEdge(
    edgeIdOrKey: string,
    patch: { pauseDurationSeconds?: number; boundaryStrategy?: string },
    options: { historyLabel?: string; inSliderGesture?: boolean } = {},
  ): boolean {
    if (!canWriteLocal.value) return false;
    const key = resolveEdgeKey(doc.value.working, edgeIdOrKey);
    if (!key) return false;
    if (options.inSliderGesture ?? sliderBeforeWorking !== null) {
      const res = kernelPatchEdge(
        doc.value.working,
        selection.value,
        editingUid.value,
        key,
        patch,
        options.historyLabel,
      );
      if (!res.changed) return false;
      publishLocalTransition(
        { ...doc.value, working: res.nextWorking },
        res.nextSelection,
        res.nextEditingUid,
        { rescheduleEdgeSync: false },
      );
      return true;
    }
    return applyImmediateLocalMutation(
      () =>
        kernelPatchEdge(
          doc.value.working,
          selection.value,
          editingUid.value,
          key,
          patch,
          options.historyLabel,
        ),
      { rescheduleEdgeSync: true },
    );
  }

  function bumpVoiceEpoch(): number {
    voiceEpoch += 1;
    return voiceEpoch;
  }

  function getVoiceEpoch(): number {
    return voiceEpoch;
  }

  function reconcileWorkingPresetsWithCatalog(catalogTree: CatalogTreeItem[]): boolean {
    const base = doc.value.baseline;
    if (!base || catalogTree.length === 0) return false;
    const res = kernelReconcileWorkingPresetsWithCatalog(base, doc.value.working, catalogTree);
    if (!res.changed) return false;
    doc.value = {
      ...doc.value,
      working: res.nextWorking,
    };
    localMutationSeq += 1;
    selection.value = sanitizeSelection(res.nextWorking, selection.value);
    scheduleDraftSave();
    return true;
  }

  // ---------- 水合 ----------

  function clearStreamingSegmentOverlay() {
    streamingRenderingUid.value = null;
    if (Object.keys(streamingCompletedByUid.value).length > 0) {
      streamingCompletedByUid.value = {};
    }
  }

  async function waitForJobWithStreamingProgress(
    jobId: string,
    idMapping: Record<string, string>,
  ): Promise<"completed" | "failed" | "paused" | "cancelled_partial"> {
    clearStreamingSegmentOverlay();
    const uidByServerId = new Map<string, string>();
    for (const seg of doc.value.working.segments) {
      if (seg.serverId) {
        uidByServerId.set(seg.serverId, seg.uid);
      }
    }
    for (const [localUid, serverId] of Object.entries(idMapping)) {
      if (localUid && serverId) {
        uidByServerId.set(serverId, localUid);
      }
    }

    const unsubscribe = deps.runtime.onRenderJobEvent?.((event) => {
      if (event.jobId !== jobId) return;
      if (event.type === "job_state_changed") {
        const phase = event.payload?.phase;
        const status = event.payload?.status;
        if (phase === "rendering_segments" || status === "rendering") {
          const serverSegId = event.payload?.current_segment_id;
          const uid = typeof serverSegId === "string" ? uidByServerId.get(serverSegId) ?? null : null;
          if (uid && !streamingCompletedByUid.value[uid]) {
            streamingRenderingUid.value = uid;
          }
        } else if (phase === "composing_audio" || phase === "committing") {
          streamingRenderingUid.value = null;
        }
      } else if (event.type === "segment_completed") {
        const serverSegId = event.payload?.segment_id;
        const uid = typeof serverSegId === "string" ? uidByServerId.get(serverSegId) ?? null : null;
        if (!uid) return;
        const renderAssetId =
          typeof event.payload?.render_asset_id === "string"
            ? event.payload.render_asset_id
            : "";
        const effectiveDurationSamples =
          typeof event.payload?.effective_duration_samples === "number"
            ? event.payload.effective_duration_samples
            : null;
        streamingCompletedByUid.value = {
          ...streamingCompletedByUid.value,
          [uid]: { renderAssetId, effectiveDurationSamples },
        };
        if (streamingRenderingUid.value === uid) {
          streamingRenderingUid.value = null;
        }
      }
    });

    try {
      return await deps.runtime.waitForJobTerminal(jobId);
    } finally {
      unsubscribe?.();
    }
  }

  function applyEditorStateToDoc(
    state: EditorStateResponse,
    options: {
      idMapping?: Record<string, string> | null;
      restoreLocalDraft?: boolean;
    } = {},
  ) {
    clearStreamingSegmentOverlay();
    lastStateRevision.value = state.state_revision;
    deps.onSessionStateSynced?.(state);

    if (state.session_status !== "ready" || !state.document_id || state.document_version === null) {
      clearStreamingSegmentOverlay();
    doc.value = createEmptyDocState();
      selection.value = { kind: "global" };
      editingUid.value = null;
      pausedSubmission.value = null;
      lastHydrationKey = `empty:${state.state_revision}`;
      return;
    }

    const hydrated = hydrateFromEditorState(state, doc.value, options.idMapping);
    const cp = state.checkpoint && state.checkpoint.document_id === state.document_id ? state.checkpoint : null;

    if (cp && state.checkpoint_working_snapshot && cp.remaining_segment_ids.length > 0) {
      const pausedWorking = buildPausedWorkingDraft(
        state.checkpoint_working_snapshot,
        cp.completed_segment_ids,
        doc.value.working,
        options.idMapping,
      );
      doc.value = {
        baseline: hydrated.baseline,
        working: pausedWorking,
        undoStack: [],
        redoStack: [],
      };
      pausedSubmission.value = {
        checkpoint: cp,
        workingSnapshot: state.checkpoint_working_snapshot,
        idMapping: options.idMapping ? { ...options.idMapping } : {},
      };
      deps.runtime.installRecoverableCheckpoint(cp);
    } else {
      let nextWorking = hydrated.working;
      if (options.restoreLocalDraft && hydrated.baseline) {
        const saved = deps.persistence.readCompatibleSnapshot({
          documentId: hydrated.baseline.documentId,
          documentVersion: hydrated.baseline.documentVersion,
          segmentIds: hydrated.baseline.orderedServerIds,
        });
        if (saved) {
          layoutMode.value = fromDraftMode(saved.mode);
          const restored = applyWorkspaceDraftDiff(hydrated.baseline, saved.draftDiff);
          if (restored) {
            nextWorking = restored;
          }
        }
      }
      doc.value = {
        baseline: hydrated.baseline,
        working: nextWorking,
        undoStack: [],
        redoStack: [],
      };
      pausedSubmission.value = null;
      deps.runtime.installRecoverableCheckpoint(null);
    }

    selection.value = { kind: "global" };
    editingUid.value = null;
    isCompositionEditing.value = false;
    localMutationSeq += 1;
    lastHydrationKey = `${state.state_revision}:${state.document_id}:${state.document_version}:${cp?.checkpoint_id ?? "none"}`;
  }

  async function hydrateFromSession(options: { force?: boolean; restoreLocalDraft?: boolean } = {}) {
    if (!options.force && txState.value !== "idle") {
      return;
    }
    const capturedEpoch = txEpoch;
    const capturedMutationSeq = localMutationSeq;
    const capturedDocId = doc.value.baseline?.documentId ?? null;
    const state = await deps.api.getEditorState();
    // 迟到水合保护（F3）：请求期间若已发生事务推进、本地编辑或状态切换，丢弃旧水合响应
    if (!options.force) {
      if (txState.value !== "idle") return;
      if (capturedEpoch !== txEpoch || capturedMutationSeq !== localMutationSeq) return;
      if (hasPendingChanges.value && capturedDocId !== null && state.document_id === capturedDocId) {
        return;
      }
    }
    const key =
      state.session_status === "ready"
        ? `${state.state_revision}:${state.document_id}:${state.document_version}:${state.checkpoint?.checkpoint_id ?? "none"}`
        : `empty:${state.state_revision}`;
    if (!options.force && key === lastHydrationKey) {
      return;
    }
    applyEditorStateToDoc(state, { restoreLocalDraft: options.restoreLocalDraft ?? true });
  }

  // ---------- 有限回执对账（2.4） ----------

  async function runFiniteReconcile(
    ctx: PendingRemoteOperationContext,
    capturedEpoch: number,
  ): Promise<boolean> {
    if (capturedEpoch !== txEpoch) return false;
    txState.value = "reconciling";
    let receipt: EditorOperationReceipt | null = null;
    try {
      receipt = await deps.api.getEditorOperationReceipt(ctx.clientRequestId);
    } catch (err) {
      if (capturedEpoch !== txEpoch) return false;
      if (readHttpStatus(err) === 404) {
        // 仅在 404 时调用一次原子封口
        try {
          receipt = await deps.api.resolveEditorOperation(ctx.clientRequestId, {
            action: ctx.action,
            fingerprint: ctx.fingerprint,
            expected_state_revision: ctx.expectedStateRevision,
          });
        } catch {
          if (capturedEpoch !== txEpoch) return false;
          pendingOp.value = { ...ctx, reason: "封口请求失败，需手动重试对账" };
          txState.value = "reconcile_needed";
          return false;
        }
      } else {
        pendingOp.value = { ...ctx, reason: "查询操作回执失败，需手动重试对账" };
        txState.value = "reconcile_needed";
        return false;
      }
    }

    if (capturedEpoch !== txEpoch) return false;
    const updatedCtx: PendingRemoteOperationContext = { ...ctx, lastReceipt: receipt };

    if (receipt.outcome === "not_applied") {
      // 确定未执行，恢复原工作态与写资格
      pendingOp.value = null;
      txState.value = "idle";
      return true;
    }

    if (receipt.status === "accepted" && receipt.job_id) {
      // 已受理异步作业（F4/R1/R2）：按 active_job 或回执 job_id 查询真实终态；
      // 无法核实目标文档与作业真实结果时保守进入 reconcile_needed，严禁凭任意版本差异推断成功或递归对账
      try {
        const state = await deps.api.getEditorState();
        if (capturedEpoch !== txEpoch) return false;
        if (state.active_job && state.active_job.job_id === receipt.job_id) {
          if (!isTerminalStatus(state.active_job.status)) {
            deps.runtime.trackJob(state.active_job, { refreshSessionOnTerminal: false });
            const settled = await waitForJobWithStreamingProgress(
              receipt.job_id,
              receipt.id_mapping,
            );
            if (capturedEpoch !== txEpoch) return false;
            return await convergeAfterJobTerminal(
              settled,
              receipt.id_mapping,
              updatedCtx,
              capturedEpoch,
              { fromReconcile: true },
            );
          }
          return await convergeAfterJobTerminal(
            state.active_job.status as "completed" | "failed" | "paused" | "cancelled_partial",
            receipt.id_mapping,
            updatedCtx,
            capturedEpoch,
            { fromReconcile: true },
          );
        }

        if (deps.api.getRenderJob) {
          try {
            const job = await deps.api.getRenderJob(receipt.job_id);
            if (capturedEpoch !== txEpoch) return false;
            if (!isTerminalStatus(job.status)) {
              deps.runtime.trackJob(job, { refreshSessionOnTerminal: false });
              const settled = await waitForJobWithStreamingProgress(
                receipt.job_id,
                receipt.id_mapping,
              );
              if (capturedEpoch !== txEpoch) return false;
              return await convergeAfterJobTerminal(
                settled,
                receipt.id_mapping,
                updatedCtx,
                capturedEpoch,
                { fromReconcile: true },
              );
            }
            return await convergeAfterJobTerminal(
              job.status as "completed" | "failed" | "paused" | "cancelled_partial",
              receipt.id_mapping,
              updatedCtx,
              capturedEpoch,
              { fromReconcile: true },
            );
          } catch {
            // 作业查询失败时不臆断成功或失败，继续仅检查可信 checkpoint / committed 回执
          }
        }

        if (
          state.checkpoint &&
          state.checkpoint.job_id === receipt.job_id &&
          (updatedCtx.documentId === null || state.document_id === updatedCtx.documentId)
        ) {
          const cpStatus =
            state.checkpoint.status === "cancelled_partial" ? "cancelled_partial" : "paused";
          return await convergeAfterJobTerminal(
            cpStatus,
            receipt.id_mapping,
            updatedCtx,
            capturedEpoch,
            { fromReconcile: true },
          );
        }

        const docMatches = updatedCtx.documentId === null || state.document_id === updatedCtx.documentId;
        const receiptVersionMatches =
          receipt.result_document_version === null ||
          receipt.result_document_version === undefined ||
          state.document_version === receipt.result_document_version;
        if (receipt.committed && docMatches && receiptVersionMatches) {
          return await convergeAfterJobTerminal(
            "completed",
            receipt.id_mapping,
            updatedCtx,
            capturedEpoch,
            { fromReconcile: true },
          );
        }

        pendingOp.value = { ...updatedCtx, reason: "无法确认已受理作业的真实终态，请手动重试对账" };
        txState.value = "reconcile_needed";
        return false;
      } catch {
        if (capturedEpoch !== txEpoch) return false;
        pendingOp.value = { ...updatedCtx, reason: "拉取已受理作业状态失败" };
        txState.value = "reconcile_needed";
        return false;
      }
    }

    if (receipt.status === "finished") {
      try {
        const state = await deps.api.getEditorState();
        if (capturedEpoch !== txEpoch) return false;
        if (receipt.outcome === "failed" && !receipt.committed) {
          // 普通未提交失败：保留原 working 与 Layer 1
          lastError.value = receipt.error_detail ?? "操作执行失败";
          pendingOp.value = null;
          txState.value = "idle";
          return true;
        }
        if (receipt.outcome === "cancelled_partial" && state.checkpoint) {
          return await materializeInCurrentTx(state, updatedCtx, capturedEpoch);
        }
        applyEditorStateToDoc(state, { idMapping: receipt.id_mapping });
        if (receipt.committed && state.document_id) {
          deps.persistence.clearSnapshot(state.document_id);
        }
        pendingOp.value = null;
        txState.value = "idle";
        return true;
      } catch {
        if (capturedEpoch !== txEpoch) return false;
        pendingOp.value = { ...updatedCtx, reason: "回执已终结但刷新一致状态失败" };
        txState.value = "reconcile_needed";
        return false;
      }
    }

    // registered 且未完成（如安装发布未完成），保持锁定等待后续对账
    pendingOp.value = { ...updatedCtx, reason: "后端操作仍处于已登记待恢复状态" };
    txState.value = "reconcile_needed";
    return false;
  }

  async function reconcileNow(): Promise<boolean> {
    if (txState.value !== "reconcile_needed" || !pendingOp.value) {
      return false;
    }
    const capturedEpoch = ++txEpoch;
    return runFiniteReconcile(pendingOp.value, capturedEpoch);
  }

  // ---------- 路线 B：同一事务内物化 cancelled_partial ----------

  async function materializeInCurrentTx(
    stateWithCheckpoint: EditorStateResponse,
    ctx: PendingRemoteOperationContext,
    capturedEpoch: number,
  ): Promise<boolean> {
    const cp = stateWithCheckpoint.checkpoint;
    if (!cp || !cp.working_snapshot_id) {
      pendingOp.value = { ...ctx, reason: "缺少可物化的 checkpoint 工作快照" };
      txState.value = "reconcile_needed";
      return false;
    }
    const matReqId = genRequestId();
    try {
      await deps.api.materializeCheckpoint(
        cp.checkpoint_id,
        {
          document_id: cp.document_id,
          base_document_version: cp.document_version,
          working_snapshot_id: cp.working_snapshot_id,
        },
        {
          clientRequestId: matReqId,
          expectedStateRevision: stateWithCheckpoint.state_revision,
          documentId: cp.document_id,
          baseDocumentVersion: cp.document_version,
        },
      );
      if (capturedEpoch !== txEpoch) return false;
      const freshState = await deps.api.getEditorState();
      if (capturedEpoch !== txEpoch) return false;
      applyEditorStateToDoc(freshState, { idMapping: ctx.idMapping });
      deps.runtime.clearPausedCheckpointState();
      if (freshState.document_id) deps.persistence.clearSnapshot(freshState.document_id);
      pendingOp.value = null;
      txState.value = "idle";
      return true;
    } catch (error) {
      if (capturedEpoch !== txEpoch) return false;
      lastError.value = error instanceof Error ? error.message : String(error);
      // 物化失败绝不假装解锁
      pendingOp.value = {
        ...ctx,
        clientRequestId: matReqId,
        action: "materialize_checkpoint",
        expectedStateRevision: stateWithCheckpoint.state_revision,
        reason: "取消后物化 checkpoint 失败，请重试对账",
      };
      txState.value = "reconcile_needed";
      return false;
    }
  }

  // ---------- 作业终态统一收敛 ----------

  async function convergeAfterJobTerminal(
    settledStatus: "completed" | "failed" | "paused" | "cancelled_partial",
    idMapping: Record<string, string>,
    ctx: PendingRemoteOperationContext,
    capturedEpoch: number,
    options: { fromReconcile?: boolean } = {},
  ): Promise<boolean> {
    if (capturedEpoch !== txEpoch) return false;

    const escalateOrLock = (reason: string): Promise<boolean> => {
      if (options.fromReconcile) {
        // R1: 单轮对账内严格只查一次回执，绝不递归回调 runFiniteReconcile
        pendingOp.value = { ...ctx, reason };
        txState.value = "reconcile_needed";
        return Promise.resolve(false);
      }
      return runFiniteReconcile(ctx, capturedEpoch);
    };

    if (settledStatus === "failed") {
      clearStreamingSegmentOverlay();
      try {
        const fresh = await deps.api.getEditorState();
        if (capturedEpoch !== txEpoch) return false;
        if (
          fresh.document_id === ctx.documentId &&
          fresh.document_version === ctx.baseDocumentVersion
        ) {
          // 普通未提交失败：保留原 baseline / working / Layer 1
          lastStateRevision.value = fresh.state_revision;
          lastError.value = "渲染任务失败，本地修改已保留";
          pendingOp.value = null;
          txState.value = "idle";
          return false;
        }
        // 版本已变化，进入对账确认（若已处于对账中则保留 working 并锁定 reconcile_needed）
        return escalateOrLock("作业失败但服务端版本已变化，请手动重试对账");
      } catch {
        if (capturedEpoch !== txEpoch) return false;
        return escalateOrLock("作业失败后拉取一致状态失败，请手动重试对账");
      }
    }

    try {
      const fresh = await deps.api.getEditorState();
      if (capturedEpoch !== txEpoch) return false;

      if (settledStatus === "cancelled_partial") {
        if (fresh.checkpoint) {
          return await materializeInCurrentTx(fresh, { ...ctx, idMapping }, capturedEpoch);
        }
        // 取消时未产生 partial checkpoint（例如首段尚未完成），若版本未变则保留工作态
        if (fresh.document_id === ctx.documentId && fresh.document_version === ctx.baseDocumentVersion) {
          lastStateRevision.value = fresh.state_revision;
          pendingOp.value = null;
          txState.value = "idle";
          return false;
        }
        return escalateOrLock("作业取消后服务端版本已变化，请手动重试对账");
      }

      if (settledStatus === "paused") {
        // 路线 A：完成前缀入基线，完整工作态只读展示，清 Layer 1
        applyEditorStateToDoc(fresh, { idMapping });
        if (fresh.document_id) deps.persistence.clearSnapshot(fresh.document_id);
        pendingOp.value = null;
        txState.value = "idle";
        return true;
      }

      if (ctx.documentId !== null && fresh.document_id !== ctx.documentId) {
        return escalateOrLock("服务端文档身份与当前请求不一致，请手动重试对账");
      }

      // completed：完整提交
      applyEditorStateToDoc(fresh, { idMapping });
      if (fresh.document_id) deps.persistence.clearSnapshot(fresh.document_id);
      pendingOp.value = null;
      txState.value = "idle";
      return true;
    } catch {
      if (capturedEpoch !== txEpoch) return false;
      return escalateOrLock("作业终态后刷新一致状态失败，请手动重试对账");
    }
  }

  async function handleExplicitRejection(error: unknown, capturedEpoch: number): Promise<void> {
    const status = readHttpStatus(error);
    const message = error instanceof Error ? error.message : String(error);
    lastError.value = message;

    // R3: 423 模型不可用/锁定 -> 主动降级到只读能力态，保留本地修改
    if (status === 423) {
      lastError.value = message || "当前模型不可用，已切换为只读模式，本地修改已保留";
      deps.onReadOnlyLocked?.(lastError.value);
      return;
    }

    // R3: 409 冲突 -> 拉取一致状态，区分活动作业接管与版本冲突（有本地差值绝不覆写 working）
    if (status === 409) {
      try {
        const fresh = await deps.api.getEditorState();
        if (capturedEpoch !== txEpoch) return;
        if (fresh.active_job && !isTerminalStatus(fresh.active_job.status)) {
          lastStateRevision.value = fresh.state_revision;
          deps.runtime.trackJob(fresh.active_job, { refreshSessionOnTerminal: false });
          lastError.value = "已有正在进行的渲染作业，已自动接管进度跟踪，本地修改已保留";
          return;
        }
        if (!hasPendingChanges.value) {
          applyEditorStateToDoc(fresh);
          lastError.value = "服务端版本已更新，已同步最新正式状态";
          return;
        }
        lastError.value = "服务端版本已变更（409 冲突），本地修改已保留，请确认后再提交";
      } catch {
        // 拉取冲突上下文失败时保持原错误提示与本地工作态
      }
    }
  }

  // ---------- 远程动作 ----------

  async function executeApplyCore(
    capturedEpoch: number,
    options: { historyLabel?: string | null; triggerRender?: boolean } = {},
  ): Promise<boolean> {
    const base = doc.value.baseline;
    if (!base) return false;
    // F7 空段提交前校验：定位首个空白段并阻断无效提交
    const firstEmptySeg = doc.value.working.segments.find((s) => s.text.trim().length === 0);
    if (firstEmptySeg) {
      lastError.value = "存在空白分段，请补充文本或删除该段后再提交";
      selection.value = {
        kind: "segments",
        uids: [firstEmptySeg.uid],
        primaryUid: firstEmptySeg.uid,
      };
      if (layoutMode.value === "list") {
        editingUid.value = firstEmptySeg.uid;
      }
      return false;
    }
    const diff = derivedDiff.value;
    if (!diff.hasPendingChanges && diff.pendingRenderCount === 0) {
      return true;
    }

    const capturedWorking = cloneWorkingDraft(doc.value.working);
    const body = buildApplyChangesRequest(base, capturedWorking, diff, {
      triggerRender: options.triggerRender ?? true,
      historyLabel: options.historyLabel ?? null,
    });
    const clientRequestId = genRequestId();
    const expectedStateRevision = lastStateRevision.value;
    const ctx: PendingRemoteOperationContext = {
      clientRequestId,
      action: "apply_changes",
      fingerprint: JSON.stringify(body),
      expectedStateRevision,
      documentId: base.documentId,
      baseDocumentVersion: base.documentVersion,
      capturedWorking,
      reason: "提交响应丢失",
    };

    let response: ApplyChangesResponse;
    try {
      response = await deps.api.applyChanges(body, {
        clientRequestId,
        expectedStateRevision,
        documentId: base.documentId,
        baseDocumentVersion: base.documentVersion,
      });
    } catch (error) {
      if (capturedEpoch !== txEpoch) return false;
      if (isExplicitRejectionError(error)) {
        await handleExplicitRejection(error, capturedEpoch);
        return false;
      }
      return await runFiniteReconcile(ctx, capturedEpoch);
    }

    if (capturedEpoch !== txEpoch) return false;
    const idMapping = response.id_mapping ?? {};

    if (response.job) {
      deps.runtime.trackJob(response.job, { refreshSessionOnTerminal: false });
      const settled = await waitForJobWithStreamingProgress(
        response.job.job_id,
        idMapping,
      );
      if (capturedEpoch !== txEpoch) return false;
      return await convergeAfterJobTerminal(settled, idMapping, { ...ctx, jobId: response.job.job_id, idMapping }, capturedEpoch);
    }

    // 同步完成提交
    try {
      const fresh = await deps.api.getEditorState();
      if (capturedEpoch !== txEpoch) return false;
      applyEditorStateToDoc(fresh, { idMapping });
      if (fresh.document_id) deps.persistence.clearSnapshot(fresh.document_id);
      return true;
    } catch {
      if (capturedEpoch !== txEpoch) return false;
      return await runFiniteReconcile({ ...ctx, idMapping }, capturedEpoch);
    }
  }

  async function submitApplyChanges(options: { historyLabel?: string | null } = {}): Promise<boolean> {
    if (txState.value === "edge_syncing") {
      // 仅置单一等待布尔槽，边同步成功后重新捕获主提交
      pendingApplyAfterEdgeSync = true;
      return false;
    }
    if (!canWriteLocal.value) {
      return false;
    }
    const capturedEpoch = ++txEpoch;
    txState.value = "applying";
    lastError.value = null;
    cancelAutoPlayTimer();
    cancelEdgeAutoSyncTimer();
    cancelDraftSaveTimer();
    stopEditingSegment();
    flushAllPendingHistory();
    deps.playback.pause();

    const ok = await executeApplyCore(capturedEpoch, options);
    if (capturedEpoch === txEpoch && txState.value === "applying") {
      txState.value = "idle";
    }
    return ok;
  }

  async function runEdgeAutoSync(): Promise<boolean> {
    if (!canWriteLocal.value) return false;
    const eligible = findEligibleAutoSyncEdge(doc.value.baseline, doc.value.working, derivedDiff.value);
    if (!eligible) return false;

    const capturedEpoch = ++txEpoch;
    txState.value = "edge_syncing";
    pendingApplyAfterEdgeSync = false;
    cancelAutoPlayTimer();
    cancelDraftSaveTimer();
    flushAllPendingHistory();

    const ok = await executeApplyCore(capturedEpoch, {
      historyLabel: "调整段间停顿",
      triggerRender: true,
    });

    if (capturedEpoch !== txEpoch) {
      return ok;
    }
    const shouldFollowUpApply = ok && pendingApplyAfterEdgeSync && txState.value === "edge_syncing";
    pendingApplyAfterEdgeSync = false;
    if (txState.value === "edge_syncing") {
      txState.value = "idle";
    }
    if (shouldFollowUpApply) {
      return await submitApplyChanges();
    }
    return ok;
  }

  async function randomDraw(idOrUid?: string): Promise<boolean> {
    if (!canWriteLocal.value || !doc.value.baseline || hasPendingChanges.value) return false;
    const targetUid =
      idOrUid !== undefined
        ? resolveUid(doc.value.working, idOrUid)
        : selection.value.kind === "segments"
          ? selection.value.primaryUid
          : null;
    if (!targetUid) return false;
    const seg = doc.value.working.segments.find((s) => s.uid === targetUid);
    if (!seg?.serverId) return false;

    const capturedEpoch = ++txEpoch;
    txState.value = "random_drawing";
    lastError.value = null;
    cancelAutoPlayTimer();
    cancelEdgeAutoSyncTimer();
    stopEditingSegment();
    flushAllPendingHistory();
    deps.playback.pause();

    const base = doc.value.baseline;
    const clientRequestId = genRequestId();
    const expectedStateRevision = lastStateRevision.value;
    const ctx: PendingRemoteOperationContext = {
      clientRequestId,
      action: "rerender_segment",
      fingerprint: `rerender:${seg.serverId}`,
      expectedStateRevision,
      documentId: base.documentId,
      baseDocumentVersion: base.documentVersion,
      capturedWorking: cloneWorkingDraft(doc.value.working),
      reason: "抽卡请求响应丢失",
    };

    try {
      const job = await deps.api.rerenderSegment(seg.serverId, {
        clientRequestId,
        expectedStateRevision,
        documentId: base.documentId,
        baseDocumentVersion: base.documentVersion,
      });
      if (capturedEpoch !== txEpoch) return false;
      deps.runtime.trackJob(job, { refreshSessionOnTerminal: false });
      const settled = await waitForJobWithStreamingProgress(job.job_id, {});
      if (capturedEpoch !== txEpoch) return false;
      return await convergeAfterJobTerminal(settled, {}, { ...ctx, jobId: job.job_id }, capturedEpoch);
    } catch (error) {
      if (capturedEpoch !== txEpoch) return false;
      if (isExplicitRejectionError(error)) {
        await handleExplicitRejection(error, capturedEpoch);
        if (capturedEpoch === txEpoch) {
          txState.value = "idle";
        }
        return false;
      }
      return await runFiniteReconcile(ctx, capturedEpoch);
    }
  }

  // ---------- 历史（Layer 1 优先 → Layer 2 后端） ----------

  async function undo(): Promise<boolean> {
    if (txState.value !== "idle" || pausedSubmission.value !== null || deps.isReadOnly()) {
      return false;
    }
    flushAllPendingHistory();
    cancelEdgeAutoSyncTimer();
    cancelAutoPlayTimer();

    if (doc.value.undoStack.length > 0) {
      const next = undoLocalHistory(doc.value);
      if (!next) return false;
      publishLocalTransition(next, selection.value, null, { rescheduleEdgeSync: true });
      return true;
    }

    if (hasPendingChanges.value) return false;
    const base = doc.value.baseline;
    if (!base || !base.backendHistory.can_undo) return false;
    stopEditingSegment();
    return await stepBackendHistory("undo");
  }

  async function redo(): Promise<boolean> {
    if (txState.value !== "idle" || pausedSubmission.value !== null || deps.isReadOnly()) {
      return false;
    }
    flushAllPendingHistory();
    cancelEdgeAutoSyncTimer();
    cancelAutoPlayTimer();

    if (doc.value.redoStack.length > 0) {
      const next = redoLocalHistory(doc.value);
      if (!next) return false;
      publishLocalTransition(next, selection.value, null, { rescheduleEdgeSync: true });
      return true;
    }

    if (hasPendingChanges.value) return false;
    const base = doc.value.baseline;
    if (!base || !base.backendHistory.can_redo) return false;
    stopEditingSegment();
    return await stepBackendHistory("redo");
  }

  async function stepBackendHistory(direction: "undo" | "redo"): Promise<boolean> {
    const base = doc.value.baseline;
    if (!base) return false;
    const capturedEpoch = ++txEpoch;
    txState.value = "history_stepping";
    lastError.value = null;
    deps.playback.pause();

    const clientRequestId = genRequestId();
    const expectedStateRevision = lastStateRevision.value;
    const ctx: PendingRemoteOperationContext = {
      clientRequestId,
      action: direction,
      fingerprint: `${direction}:${base.documentId}:${base.documentVersion}`,
      expectedStateRevision,
      documentId: base.documentId,
      baseDocumentVersion: base.documentVersion,
      capturedWorking: cloneWorkingDraft(doc.value.working),
      reason: `后端 ${direction} 响应丢失`,
    };

    try {
      const meta: FencedOperationMeta = {
        clientRequestId,
        expectedStateRevision,
        documentId: base.documentId,
        baseDocumentVersion: base.documentVersion,
      };
      if (direction === "undo") {
        await deps.api.undoEditSession(meta);
      } else {
        await deps.api.redoEditSession(meta);
      }
      if (capturedEpoch !== txEpoch) return false;
      const fresh = await deps.api.getEditorState();
      if (capturedEpoch !== txEpoch) return false;
      applyEditorStateToDoc(fresh);
      if (fresh.document_id) deps.persistence.clearSnapshot(fresh.document_id);
      txState.value = "idle";
      return true;
    } catch (error) {
      if (capturedEpoch !== txEpoch) return false;
      if (isExplicitRejectionError(error)) {
        await handleExplicitRejection(error, capturedEpoch);
        if (capturedEpoch === txEpoch) {
          txState.value = "idle";
        }
        return false;
      }
      return await runFiniteReconcile(ctx, capturedEpoch);
    }
  }

  // ---------- 暂停续跑与后端物化放弃 ----------

  async function resumeCheckpoint(): Promise<boolean> {
    if (!canStartRemoteTx.value || !pausedSubmission.value) return false;
    const prevPaused = pausedSubmission.value;
    const cp = prevPaused.checkpoint;

    const capturedEpoch = ++txEpoch;
    txState.value = "applying";
    lastError.value = null;
    cancelAutoPlayTimer();
    deps.playback.pause();

    const clientRequestId = genRequestId();
    const expectedStateRevision = lastStateRevision.value;
    const ctx: PendingRemoteOperationContext = {
      clientRequestId,
      action: "resume_render_job",
      fingerprint: `resume:${cp.job_id}:${cp.document_version}`,
      expectedStateRevision,
      documentId: cp.document_id,
      baseDocumentVersion: cp.document_version,
      capturedWorking: cloneWorkingDraft(doc.value.working),
      idMapping: { ...prevPaused.idMapping },
      reason: "续跑请求响应丢失",
    };

    try {
      const job = await deps.api.resumeRenderJob(cp.job_id, {
        clientRequestId,
        expectedStateRevision,
        documentId: cp.document_id,
        baseDocumentVersion: cp.document_version,
      });
      if (capturedEpoch !== txEpoch) return false;
      deps.runtime.trackJob(job, { refreshSessionOnTerminal: false });
      const settled = await waitForJobWithStreamingProgress(
        job.job_id,
        prevPaused.idMapping,
      );
      if (capturedEpoch !== txEpoch) return false;

      if (settled === "failed") {
        clearStreamingSegmentOverlay();
        // 续跑失败：回到原暂停上下文，继续只读，不解锁！
        pausedSubmission.value = prevPaused;
        deps.runtime.installRecoverableCheckpoint(cp);
        lastError.value = "续跑任务失败，已保持暂停只读状态";
        txState.value = "idle";
        return false;
      }
      return await convergeAfterJobTerminal(settled, prevPaused.idMapping, { ...ctx, jobId: job.job_id }, capturedEpoch);
    } catch (error) {
      if (capturedEpoch !== txEpoch) return false;
      if (isExplicitRejectionError(error)) {
        pausedSubmission.value = prevPaused;
        lastError.value = error instanceof Error ? error.message : String(error);
        txState.value = "idle";
        return false;
      }
      return await runFiniteReconcile(ctx, capturedEpoch);
    }
  }

  async function abandonPausedCheckpoint(): Promise<boolean> {
    if (!canStartRemoteTx.value || !pausedSubmission.value) return false;
    const prevPaused = pausedSubmission.value;
    const cp = prevPaused.checkpoint;

    const capturedEpoch = ++txEpoch;
    txState.value = "applying";
    lastError.value = null;
    cancelAutoPlayTimer();
    deps.playback.pause();

    const clientRequestId = genRequestId();
    const expectedStateRevision = lastStateRevision.value;
    const ctx: PendingRemoteOperationContext = {
      clientRequestId,
      action: "materialize_checkpoint",
      fingerprint: `materialize:${cp.checkpoint_id}:${cp.working_snapshot_id}`,
      expectedStateRevision,
      documentId: cp.document_id,
      baseDocumentVersion: cp.document_version,
      capturedWorking: cloneWorkingDraft(doc.value.working),
      idMapping: { ...prevPaused.idMapping },
      reason: "放弃续跑物化响应丢失",
    };

    try {
      await deps.api.materializeCheckpoint(
        cp.checkpoint_id,
        {
          document_id: cp.document_id,
          base_document_version: cp.document_version,
          working_snapshot_id: cp.working_snapshot_id,
        },
        {
          clientRequestId,
          expectedStateRevision,
          documentId: cp.document_id,
          baseDocumentVersion: cp.document_version,
        },
      );
      if (capturedEpoch !== txEpoch) return false;
      const fresh = await deps.api.getEditorState();
      if (capturedEpoch !== txEpoch) return false;
      applyEditorStateToDoc(fresh, { idMapping: prevPaused.idMapping });
      deps.runtime.clearPausedCheckpointState();
      if (fresh.document_id) deps.persistence.clearSnapshot(fresh.document_id);
      txState.value = "idle";
      return true;
    } catch (error) {
      if (capturedEpoch !== txEpoch) return false;
      if (isExplicitRejectionError(error)) {
        // 拒绝时保持暂停上下文只读
        pausedSubmission.value = prevPaused;
        lastError.value = error instanceof Error ? error.message : String(error);
        txState.value = "idle";
        return false;
      }
      return await runFiniteReconcile(ctx, capturedEpoch);
    }
  }

  // ---------- 结束会话单事务（2.5.5 & 2.5.6） ----------

  async function finalizeEndSession(options: {
    applyBeforeEnd: boolean;
    buildHandoffText: () => string;
    onEnded?: (handoffText: string) => void;
  }): Promise<boolean> {
    if (txState.value !== "idle") return false;
    const capturedEpoch = ++txEpoch;
    txState.value = "ending_session";
    lastError.value = null;
    cancelAutoPlayTimer();
    cancelEdgeAutoSyncTimer();
    flushAllPendingHistory();
    deps.playback.pause();

    // 结束前同步落盘现有草稿
    flushDraftSync();

    if (options.applyBeforeEnd) {
      const applied = await executeApplyCore(capturedEpoch, { historyLabel: "结束前应用修改" });
      if (capturedEpoch !== txEpoch) return false;
      if (!applied || pausedSubmission.value !== null) {
        // 提交失败或进入暂停态，保留会话不结束
        if (txState.value === "ending_session") {
          txState.value = "idle";
        }
        return false;
      }
    }

    const base = doc.value.baseline;
    const handoffText = options.buildHandoffText();
    const clientRequestId = genRequestId();
    const expectedStateRevision = lastStateRevision.value;
    const ctx: PendingRemoteOperationContext = {
      clientRequestId,
      action: "delete_session",
      fingerprint: `delete_session:${base?.documentId ?? "none"}:${base?.documentVersion ?? 0}`,
      expectedStateRevision,
      documentId: base?.documentId ?? null,
      baseDocumentVersion: base?.documentVersion ?? null,
      capturedWorking: cloneWorkingDraft(doc.value.working),
      capturedHandoffText: handoffText,
      reason: "结束会话 DELETE 响应丢失",
    };

    try {
      await deps.api.deleteSession({
        clientRequestId,
        expectedStateRevision,
        documentId: base?.documentId ?? null,
        baseDocumentVersion: base?.documentVersion ?? null,
      });
    } catch (error) {
      if (capturedEpoch !== txEpoch) return false;
      if (isExplicitRejectionError(error)) {
        await handleExplicitRejection(error, capturedEpoch);
        if (capturedEpoch === txEpoch) {
          txState.value = "idle";
        }
        return false;
      }
      const reconciled = await runFiniteReconcile(ctx, capturedEpoch);
      if (reconciled && doc.value.baseline === null) {
        options.onEnded?.(handoffText);
        return true;
      }
      return false;
    }

    if (capturedEpoch !== txEpoch) return false;
    const prevDocId = base?.documentId ?? null;
    if (prevDocId) {
      deps.persistence.clearSnapshot(prevDocId);
    }
    deps.runtime.resetSessionRuntime();
    // 事务所有者同步完成最终发布、递增 epoch 并释放，不依赖通用 finally
    txEpoch += 1;
    clearStreamingSegmentOverlay();
    doc.value = createEmptyDocState();
    selection.value = { kind: "global" };
    editingUid.value = null;
    pausedSubmission.value = null;
    pendingOp.value = null;
    lastHydrationKey = null;
    txState.value = "idle";
    options.onEnded?.(handoffText);
    return true;
  }

  // ---------- 工程切换排他边界（2.5.1 - 2.5.4） ----------

  async function switchProject<T>(
    executor: (meta: {
      clientRequestId: string;
      expectedStateRevision: number;
      expectedProjectId: string | null;
      expectedWorkspaceId: string | null;
    }) => Promise<T>,
  ): Promise<{ ok: boolean; result: T | null }> {
    if (txState.value !== "idle") {
      return { ok: false, result: null };
    }
    const capturedEpoch = ++txEpoch;
    txState.value = "project_switching";
    lastError.value = null;
    cancelAutoPlayTimer();
    cancelEdgeAutoSyncTimer();
    cancelDraftSaveTimer();
    stopEditingSegment();
    flushAllPendingHistory();
    deps.playback.pause();

    const base = doc.value.baseline;
    const clientRequestId = genRequestId();
    const expectedStateRevision = lastStateRevision.value;
    const expectedProjectId = base?.projectId ?? null;
    const expectedWorkspaceId = base?.workspaceId ?? null;
    const ctx: PendingRemoteOperationContext = {
      clientRequestId,
      action: "project_switch",
      fingerprint: `project_switch:${clientRequestId}`,
      expectedStateRevision,
      documentId: base?.documentId ?? null,
      baseDocumentVersion: base?.documentVersion ?? null,
      capturedWorking: cloneWorkingDraft(doc.value.working),
      reason: "工程切换响应丢失",
    };

    try {
      const result = await executor({
        clientRequestId,
        expectedStateRevision,
        expectedProjectId,
        expectedWorkspaceId,
      });
      if (capturedEpoch !== txEpoch) return { ok: false, result: null };
      // 成功切换后在事务内完成新工程水合，不等待 Host watcher
      const fresh = await deps.api.getEditorState();
      if (capturedEpoch !== txEpoch) return { ok: false, result: null };
      txEpoch += 1;
      applyEditorStateToDoc(fresh, { restoreLocalDraft: true });
      pendingOp.value = null;
      txState.value = "idle";
      return { ok: true, result };
    } catch (error) {
      if (capturedEpoch !== txEpoch) return { ok: false, result: null };
      if (isExplicitRejectionError(error)) {
        lastError.value = error instanceof Error ? error.message : String(error);
        txState.value = "idle";
        return { ok: false, result: null };
      }
      await runFiniteReconcile(ctx, capturedEpoch);
      return { ok: false, result: null };
    }
  }

  // ---------- 草稿导出/恢复与 Host 生命周期 ----------

  function exportDraftDiff(): WorkspaceDraftDiff | null {
    const base = doc.value.baseline;
    if (!base) return null;
    return exportWorkspaceDraftDiff(base, doc.value.working, derivedDiff.value);
  }

  function restoreDraftDiff(draftDiff: WorkspaceDraftDiff): boolean {
    const base = doc.value.baseline;
    if (!base || txState.value !== "idle" || pausedSubmission.value !== null) return false;
    const restored = applyWorkspaceDraftDiff(base, draftDiff);
    if (!restored) return false;
    doc.value = clearLocalHistory({ ...doc.value, working: restored });
    localMutationSeq += 1;
    selection.value = { kind: "global" };
    editingUid.value = null;
    isCompositionEditing.value = false;
    return true;
  }

  function mountHost() {
    hostMounted = true;
  }

  function unmountHost() {
    if (!hostMounted) return;
    hostMounted = false;
    cancelAutoPlayTimer();
    cancelEdgeAutoSyncTimer();
    flushAllPendingHistory();
    deps.playback.pause();
    // Host 卸载同步落盘，不取消已受理后台作业
    flushDraftSync();
  }

  function reset() {
    txEpoch += 1;
    voiceEpoch += 1;
    cancelAutoPlayTimer();
    cancelEdgeAutoSyncTimer();
    cancelDraftSaveTimer();
    typingBeforeWorking = null;
    sliderBeforeWorking = null;
    if (typingTimer !== null) {
      clearTimeout(typingTimer);
      typingTimer = null;
    }
    clearStreamingSegmentOverlay();
    doc.value = createEmptyDocState();
    localMutationSeq += 1;
    selection.value = { kind: "global" };
    txState.value = "idle";
    editingUid.value = null;
    isCompositionEditing.value = false;
    pausedSubmission.value = null;
    pendingOp.value = null;
    lastError.value = null;
    lastHydrationKey = null;
    pendingApplyAfterEdgeSync = false;
  }

  return {
    // 只读投影
    doc,
    baseline,
    working,
    segments,
    edges,
    projectDefaults,
    derivedDiff,
    selection,
    layoutMode,
    editingUid,
    isCompositionEditing,
    isEditingText,
    autoPlayEnabled,
    txState,
    isBusy,
    lastStateRevision,
    lastError,
    streamingRenderingUid,
    streamingCompletedByUid,
    activePausedCheckpoint,
    pausedSubmission,
    pendingOp,
    hasPendingTextChanges,
    orderDirty,
    hasPendingParamChanges,
    hasPendingEdgeChanges,
    hasPendingDefaultChanges,
    hasPendingChanges,
    pendingRenderCount,
    draftSignature,
    canUndoLocal,
    canRedoLocal,
    canUndo,
    canRedo,
    canWriteLocal,
    canStartRemoteTx,

    // 选区与播放
    selectSegment,
    toggleSelectSegment,
    rangeSelectSegment,
    selectAllSegments,
    selectEdge,
    clearSelection,
    setAutoPlayEnabled,
    startEditingSegment,
    stopEditingSegment,
    setCompositionEditing,
    switchLayoutMode,
    cancelAutoPlayTimer,

    // 本地编辑
    updateSegmentText,
    updateMultipleSegmentsText,
    insertSegmentAfter,
    deleteSegments,
    splitSegmentAt,
    mergeWithNextSegment,
    reorderSegments,
    beginSliderGesture,
    commitSliderGesture,
    patchSegmentsConfig,
    patchProjectDefaults,
    applyDefaultsToAllSegments,
    patchEdge,
    bumpVoiceEpoch,
    getVoiceEpoch,
    reconcileWorkingPresetsWithCatalog,
    flushAllPendingHistory,

    // 历史与远程动作
    undo,
    redo,
    submitApplyChanges,
    randomDraw,
    resumeCheckpoint,
    abandonPausedCheckpoint,
    reconcileNow,

    // 生命周期与持久化
    hydrateFromSession,
    applyEditorStateToDoc,
    finalizeEndSession,
    switchProject,
    flushDraftSync,
    exportDraftDiff,
    restoreDraftDiff,
    mountHost,
    unmountHost,
    reset,
  };
}

let singletonEditor: ReturnType<typeof createWorkspaceEditor> | null = null;

export function useWorkspaceEditor() {
  if (!singletonEditor) {
    const editSession = useEditSession();
    const runtime = useRuntimeState();
    const playback = usePlayback();
    const persistence = useWorkspaceDraftPersistence();
    const { readOnly } = useProjectCapability();

    singletonEditor = createWorkspaceEditor({
      api: {
        getEditorState,
        applyChanges,
        rerenderSegment,
        undoEditSession,
        redoEditSession,
        resumeRenderJob,
        materializeCheckpoint,
        deleteSession,
        getEditorOperationReceipt,
        resolveEditorOperation,
        getRenderJob,
      },
      runtime: {
        trackJob: (job, options) => runtime.trackJob(job, options),
        waitForJobTerminal: (jobId) => runtime.waitForJobTerminal(jobId),
        clearPausedCheckpointState: () => runtime.clearPausedCheckpointState(),
        resetSessionRuntime: () => runtime.resetSessionRuntime(),
        installRecoverableCheckpoint: (cp) => runtime.installRecoverableCheckpoint(cp),
        onRenderJobEvent: (listener) => runtime.onRenderJobEvent(listener),
      },
      playback: {
        pause: () => playback.pause(),
        seekToSegment: (segmentId: string) => playback.seekToSegment(segmentId),
        play: () => playback.play(),
      },
      persistence: {
        saveSnapshot: (snap) => persistence.saveSnapshot(snap as unknown as WorkspaceDraftSnapshot),
        readCompatibleSnapshot: (input) =>
          persistence.readCompatibleSnapshot(input) as unknown as WorkspaceDraftSnapshot | null,
        clearSnapshot: (documentId) => persistence.clearSnapshot(documentId),
      },
      isReadOnly: () => readOnly.value,
      onReadOnlyLocked: () => {
        degradeActiveProjectToReadOnly();
      },
      onSessionStateSynced: (state) => {
        // 同步到 useEditSession 与 useTimeline，确保播放器、波形与导出始终消费最新 timeline/segments
        editSession.syncFromEditorState(state);
      },
    });
  }
  return singletonEditor;
}

export function _resetWorkspaceEditorSingletonForTest() {
  singletonEditor?.reset();
  singletonEditor = null;
}
