import { computed, ref, shallowRef } from "vue";
import type {
  ApplyChangesRequest,
  ApplyChangesResponse,
  ApplyEdgePatch,
  ApplySegmentOp,
  EditableEdge,
  EditableSegment,
  EditHistorySummary,
  EditSessionSnapshot,
  InferenceExclusionReason,
  RenderProfilePatch,
  ResolvedLanguage,
  VoiceBindingPatch,
} from "@/types/editSession";
import { buildSegmentDisplayText } from "@/utils/segmentTextDisplay";

export const LAYER1_MAX_HISTORY_DEPTH = 50;
export const TYPING_HISTORY_DEBOUNCE_MS = 500;
const DEFAULT_PAUSE_SECONDS = 0.3;

export type SegmentSyncState = "synced" | "new" | "modified" | "deleted";
export type SegmentAudioState = "ready" | "pending" | "rendering" | "failed";

export interface SegmentStoreItem {
  localId: string;
  serverId: string | null;
  orderKey: number;
  text: string;
  originalText: string;
  textLanguage: string;
  detectedLanguage: ResolvedLanguage | null;
  inferenceExclusionReason: InferenceExclusionReason | null;
  syncState: SegmentSyncState;
  audioState: SegmentAudioState;
  renderAssetId: string | null;
  renderVersion: number;
  segmentRevision: number;
  effectiveDurationSamples: number | null;
  groupId: string | null;
  renderProfileId: string | null;
  voiceBindingId: string | null;
  bindingOverride: VoiceBindingPatch | null;
  renderProfileOverride: RenderProfilePatch | null;
  clearBindingOverride: boolean;
  clearRenderProfileOverride: boolean;
  frozenSnapshotStatus: string;
  lastError: string | null;
}

export interface EdgeStoreItem {
  edgeId: string | null;
  leftLocalId: string;
  rightLocalId: string;
  pauseDurationSeconds: number;
  originalPauseDurationSeconds: number;
  boundaryStrategy: string;
  originalBoundaryStrategy: string;
  boundaryStrategyLocked: boolean;
  effectiveBoundaryStrategy: string | null;
  edgeStatus: "pending" | "rendering" | "ready" | "failed";
  dirty: boolean;
}

export interface ProjectDefaultsState {
  renderProfilePatch: RenderProfilePatch;
  voiceBindingPatch: VoiceBindingPatch;
  applyDefaultToAll: boolean;
  dirty: boolean;
  defaultPauseDurationSeconds: number;
}

export interface SegmentStoreDraftDiff {
  baseDocumentVersion: number;
  deletedServerIds: string[];
  segments: Array<{
    localId: string;
    serverId: string | null;
    text: string;
    textLanguage: string;
    syncState: SegmentSyncState;
    bindingOverride: VoiceBindingPatch | null;
    renderProfileOverride: RenderProfilePatch | null;
    clearBindingOverride: boolean;
    clearRenderProfileOverride: boolean;
  }>;
  edgePatches: Array<{
    leftLocalId: string;
    rightLocalId: string;
    pauseDurationSeconds: number;
    boundaryStrategy: string;
  }>;
  projectDefaults: ProjectDefaultsState;
}

interface StoreSerializableState {
  segments: SegmentStoreItem[];
  edges: EdgeStoreItem[];
  deletedServerIds: string[];
  projectDefaults: ProjectDefaultsState;
}

interface HistoryEntry {
  label: string;
  beforeState: StoreSerializableState;
}

interface RedoEntry {
  label: string;
  afterState: StoreSerializableState;
}

interface PendingTypingEntry {
  localId: string;
  label: string;
  beforeState: StoreSerializableState;
  timerId: ReturnType<typeof setTimeout> | null;
}

let localIdCounter = 0;
function createLocalId(): string {
  localIdCounter += 1;
  return `local-seg-${Date.now().toString(36)}-${localIdCounter}`;
}

function cloneJson<T>(value: T): T {
  return JSON.parse(JSON.stringify(value)) as T;
}

function mapRenderStatusToAudioState(segment: EditableSegment): SegmentAudioState {
  if (segment.render_status === "rendering") {
    return "rendering";
  }
  if (segment.render_status === "failed") {
    return "failed";
  }
  if (segment.render_status === "ready" && segment.render_asset_id) {
    return "ready";
  }
  return "pending";
}

function createEmptyBackendHistory(): EditHistorySummary {
  return {
    can_undo: false,
    can_redo: false,
    undo_label: null,
    redo_label: null,
    cursor: null,
    depth: 0,
  };
}

function createDefaultProjectDefaults(): ProjectDefaultsState {
  return {
    renderProfilePatch: {},
    voiceBindingPatch: {},
    applyDefaultToAll: false,
    dirty: false,
    defaultPauseDurationSeconds: DEFAULT_PAUSE_SECONDS,
  };
}

function hasObjectValues(record: Record<string, unknown> | null | undefined): boolean {
  if (!record) {
    return false;
  }
  return Object.values(record).some((value) => value !== undefined && value !== null);
}

export function createSegmentStore() {
  const documentId = ref<string | null>(null);
  const baseDocumentVersion = ref<number>(1);
  const segments = ref<SegmentStoreItem[]>([]);
  const edges = ref<EdgeStoreItem[]>([]);
  const deletedServerIds = ref<string[]>([]);
  const baselineOrder = ref<string[]>([]);
  const projectDefaults = ref<ProjectDefaultsState>(createDefaultProjectDefaults());
  const backendHistory = ref<EditHistorySummary>(createEmptyBackendHistory());
  const presetResolutionMap = ref<Record<string, Record<string, unknown>>>({});

  const undoStack = shallowRef<HistoryEntry[]>([]);
  const redoStack = shallowRef<RedoEntry[]>([]);
  let pendingTyping: PendingTypingEntry | null = null;
  let activeSliderBeforeState: { label: string; beforeState: StoreSerializableState } | null = null;
  const localVersionTick = ref(0);

  function bumpTick() {
    localVersionTick.value += 1;
  }

  function snapshotSerializableState(): StoreSerializableState {
    return cloneJson({
      segments: segments.value,
      edges: edges.value,
      deletedServerIds: deletedServerIds.value,
      projectDefaults: projectDefaults.value,
    });
  }

  function applySerializableState(state: StoreSerializableState) {
    const cloned = cloneJson(state);
    segments.value = cloned.segments;
    edges.value = cloned.edges;
    deletedServerIds.value = cloned.deletedServerIds;
    projectDefaults.value = cloned.projectDefaults;
    normalizeOrderKeys();
    bumpTick();
  }

  function normalizeOrderKeys() {
    segments.value.forEach((seg, index) => {
      seg.orderKey = index;
    });
  }

  function rebuildNeighborEdges(
    options: {
      orderedPairOverride?: Array<{
        leftLocalId: string;
        rightLocalId: string;
        pauseDurationSeconds?: number;
        boundaryStrategy?: string;
        dirty?: boolean;
      }>;
    } = {},
  ) {
    const existingByPair = new Map<string, EdgeStoreItem>();
    for (const edge of edges.value) {
      existingByPair.set(`${edge.leftLocalId}\0${edge.rightLocalId}`, edge);
    }
    const overrideByPair = new Map<
      string,
      {
        pauseDurationSeconds?: number;
        boundaryStrategy?: string;
        dirty?: boolean;
      }
    >();
    for (const item of options.orderedPairOverride ?? []) {
      overrideByPair.set(`${item.leftLocalId}\0${item.rightLocalId}`, item);
    }

    const nextEdges: EdgeStoreItem[] = [];
    for (let i = 0; i < segments.value.length - 1; i += 1) {
      const left = segments.value[i];
      const right = segments.value[i + 1];
      const pairKey = `${left.localId}\0${right.localId}`;
      const prev = existingByPair.get(pairKey);
      const override = overrideByPair.get(pairKey);
      const pause =
        override?.pauseDurationSeconds ??
        prev?.pauseDurationSeconds ??
        projectDefaults.value.defaultPauseDurationSeconds;
      const strategy =
        override?.boundaryStrategy ??
        prev?.boundaryStrategy ??
        "latent_overlap_then_equal_power_crossfade";

      nextEdges.push({
        edgeId: prev?.edgeId ?? null,
        leftLocalId: left.localId,
        rightLocalId: right.localId,
        pauseDurationSeconds: pause,
        originalPauseDurationSeconds: prev?.originalPauseDurationSeconds ?? pause,
        boundaryStrategy: strategy,
        originalBoundaryStrategy: prev?.originalBoundaryStrategy ?? strategy,
        boundaryStrategyLocked: prev?.boundaryStrategyLocked ?? false,
        effectiveBoundaryStrategy: prev?.effectiveBoundaryStrategy ?? strategy,
        edgeStatus: prev?.edgeStatus ?? "pending",
        dirty:
          override?.dirty ??
          prev?.dirty ??
          (prev === undefined && (pause !== projectDefaults.value.defaultPauseDurationSeconds)),
      });
    }
    edges.value = nextEdges;
  }

  function clearPendingTypingTimerOnly() {
    if (pendingTyping?.timerId) {
      clearTimeout(pendingTyping.timerId);
      pendingTyping.timerId = null;
    }
  }

  function pushUndoEntry(label: string, beforeState: StoreSerializableState) {
    const next = [...undoStack.value, { label, beforeState }];
    if (next.length > LAYER1_MAX_HISTORY_DEPTH) {
      next.splice(0, next.length - LAYER1_MAX_HISTORY_DEPTH);
    }
    undoStack.value = next;
    redoStack.value = [];
  }

  function flushTypingHistory() {
    if (!pendingTyping) {
      return;
    }
    clearPendingTypingTimerOnly();
    const { label, beforeState } = pendingTyping;
    pendingTyping = null;
    pushUndoEntry(label, beforeState);
    bumpTick();
  }

  function beginCheckpoint(label: string, commitHistory = true) {
    if (!commitHistory) {
      return;
    }
    flushTypingHistory();
    activeSliderBeforeState = null;
    pushUndoEntry(label, snapshotSerializableState());
  }

  function clearHistoryStacks() {
    clearPendingTypingTimerOnly();
    pendingTyping = null;
    activeSliderBeforeState = null;
    undoStack.value = [];
    redoStack.value = [];
    bumpTick();
  }

  function findSegmentIndex(localId: string): number {
    return segments.value.findIndex((item) => item.localId === localId || item.serverId === localId);
  }

  function markSegmentModified(seg: SegmentStoreItem) {
    if (seg.syncState === "synced") {
      seg.syncState = "modified";
    }
    if (seg.audioState !== "rendering") {
      seg.audioState = "pending";
    }
  }

  function resolveFrozenStatus(segment: EditableSegment): string {
    const map = presetResolutionMap.value;
    const info = segment.voice_binding_id ? map[segment.voice_binding_id] : undefined;
    if (info && typeof info.status === "string") {
      return info.status;
    }
    return "none";
  }

  function hydrateFromSession(
    snapshot: EditSessionSnapshot,
    incomingSegments: EditableSegment[],
    incomingEdges: EditableEdge[],
    options: { defaultPauseDurationSeconds?: number; preserveLocalIds?: boolean } = {},
  ) {
    const isSameDocument =
      options.preserveLocalIds !== false &&
      snapshot.document_id !== null &&
      snapshot.document_id === documentId.value;

    const existingLocalIdByServerId = new Map<string, string>();
    if (isSameDocument) {
      for (const seg of segments.value) {
        if (seg.serverId) {
          existingLocalIdByServerId.set(seg.serverId, seg.localId);
        }
      }
    }

    documentId.value = snapshot.document_id;
    baseDocumentVersion.value = snapshot.document_version ?? 1;
    presetResolutionMap.value = { ...(snapshot.preset_resolution_map ?? {}) };
    backendHistory.value = snapshot.history
      ? cloneJson(snapshot.history)
      : createEmptyBackendHistory();

    const sortedSegments = [...incomingSegments].sort((a, b) => a.order_key - b.order_key);
    const localIdByServerId = new Map<string, string>();

    const nextSegments: SegmentStoreItem[] = sortedSegments.map((seg, idx) => {
      const localId = existingLocalIdByServerId.get(seg.segment_id) ?? seg.segment_id;
      localIdByServerId.set(seg.segment_id, localId);
      const displayText = buildSegmentDisplayText(seg);
      return {
        localId,
        serverId: seg.segment_id,
        orderKey: idx,
        text: displayText,
        originalText: displayText,
        textLanguage: seg.text_language || "auto",
        detectedLanguage: seg.detected_language ?? null,
        inferenceExclusionReason: seg.inference_exclusion_reason ?? null,
        syncState: "synced",
        audioState: mapRenderStatusToAudioState(seg),
        renderAssetId: seg.render_asset_id ?? null,
        renderVersion: seg.render_version ?? 0,
        segmentRevision: seg.segment_revision ?? 1,
        effectiveDurationSamples: seg.effective_duration_samples ?? null,
        groupId: seg.group_id ?? null,
        renderProfileId: seg.render_profile_id ?? null,
        voiceBindingId: seg.voice_binding_id ?? null,
        bindingOverride: null,
        renderProfileOverride: null,
        clearBindingOverride: false,
        clearRenderProfileOverride: false,
        frozenSnapshotStatus: resolveFrozenStatus(seg),
        lastError: null,
      };
    });

    const edgeByPair = new Map<string, EditableEdge>();
    for (const edge of incomingEdges) {
      const leftLocalId = localIdByServerId.get(edge.left_segment_id) ?? edge.left_segment_id;
      const rightLocalId = localIdByServerId.get(edge.right_segment_id) ?? edge.right_segment_id;
      edgeByPair.set(`${leftLocalId}\0${rightLocalId}`, edge);
    }

    const nextEdges: EdgeStoreItem[] = [];
    for (let i = 0; i < nextSegments.length - 1; i += 1) {
      const left = nextSegments[i];
      const right = nextSegments[i + 1];
      const rawEdge = edgeByPair.get(`${left.localId}\0${right.localId}`);
      const pause =
        rawEdge?.pause_duration_seconds ??
        options.defaultPauseDurationSeconds ??
        DEFAULT_PAUSE_SECONDS;
      const strategy =
        rawEdge?.boundary_strategy ?? "latent_overlap_then_equal_power_crossfade";
      nextEdges.push({
        edgeId: rawEdge?.edge_id ?? null,
        leftLocalId: left.localId,
        rightLocalId: right.localId,
        pauseDurationSeconds: pause,
        originalPauseDurationSeconds: pause,
        boundaryStrategy: strategy,
        originalBoundaryStrategy: strategy,
        boundaryStrategyLocked: Boolean(rawEdge?.boundary_strategy_locked),
        effectiveBoundaryStrategy: rawEdge?.effective_boundary_strategy ?? strategy,
        edgeStatus: rawEdge?.edge_status ?? "ready",
        dirty: false,
      });
    }

    segments.value = nextSegments;
    edges.value = nextEdges;
    deletedServerIds.value = [];
    baselineOrder.value = nextSegments.map((seg) => seg.serverId ?? seg.localId);
    projectDefaults.value = {
      ...createDefaultProjectDefaults(),
      defaultPauseDurationSeconds:
        options.defaultPauseDurationSeconds ?? DEFAULT_PAUSE_SECONDS,
    };
    clearHistoryStacks();
  }

  function reset() {
    documentId.value = null;
    baseDocumentVersion.value = 1;
    segments.value = [];
    edges.value = [];
    deletedServerIds.value = [];
    baselineOrder.value = [];
    projectDefaults.value = createDefaultProjectDefaults();
    backendHistory.value = createEmptyBackendHistory();
    presetResolutionMap.value = {};
    clearHistoryStacks();
  }

  function updateSegmentText(
    localId: string,
    nextText: string,
    options: { debounceMs?: number; textLanguage?: string } = {},
  ): boolean {
    const idx = findSegmentIndex(localId);
    if (idx < 0) {
      return false;
    }
    const target = segments.value[idx];
    if (target.text === nextText && (!options.textLanguage || options.textLanguage === target.textLanguage)) {
      return false;
    }

    const debounceMs = options.debounceMs ?? TYPING_HISTORY_DEBOUNCE_MS;
    if (debounceMs <= 0) {
      beginCheckpoint("修改文本", true);
    } else {
      if (pendingTyping && pendingTyping.localId !== target.localId) {
        flushTypingHistory();
      }
      if (!pendingTyping) {
        pendingTyping = {
          localId: target.localId,
          label: "修改文本",
          beforeState: snapshotSerializableState(),
          timerId: null,
        };
      }
      clearPendingTypingTimerOnly();
      pendingTyping.timerId = setTimeout(() => {
        flushTypingHistory();
      }, debounceMs);
    }

    target.text = nextText;
    if (options.textLanguage) {
      target.textLanguage = options.textLanguage;
    }
    markSegmentModified(target);
    bumpTick();
    return true;
  }

  function insertSegment(
    afterLocalId: string | null,
    initialText = "",
    options: { textLanguage?: string; label?: string } = {},
  ): SegmentStoreItem {
    beginCheckpoint(options.label ?? "插入新段");
    const newId = createLocalId();
    const newItem: SegmentStoreItem = {
      localId: newId,
      serverId: null,
      orderKey: 0,
      text: initialText,
      originalText: "",
      textLanguage: options.textLanguage ?? "auto",
      detectedLanguage: null,
      inferenceExclusionReason: null,
      syncState: "new",
      audioState: "pending",
      renderAssetId: null,
      renderVersion: 0,
      segmentRevision: 1,
      effectiveDurationSamples: null,
      groupId: null,
      renderProfileId: null,
      voiceBindingId: null,
      bindingOverride: null,
      renderProfileOverride: null,
      clearBindingOverride: false,
      clearRenderProfileOverride: false,
      frozenSnapshotStatus: "none",
      lastError: null,
    };

    if (afterLocalId === null) {
      segments.value = [newItem, ...segments.value];
    } else {
      const idx = findSegmentIndex(afterLocalId);
      const insertAt = idx >= 0 ? idx + 1 : segments.value.length;
      const next = [...segments.value];
      next.splice(insertAt, 0, newItem);
      segments.value = next;
    }
    normalizeOrderKeys();
    rebuildNeighborEdges();
    bumpTick();
    return newItem;
  }

  function appendSegment(initialText = "", options: { textLanguage?: string } = {}): SegmentStoreItem {
    const last = segments.value[segments.value.length - 1];
    return insertSegment(last ? last.localId : null, initialText, {
      ...options,
      label: "添加新段",
    });
  }

  function splitSegment(localId: string, caretOffset: number): { left: SegmentStoreItem; right: SegmentStoreItem } | null {
    const idx = findSegmentIndex(localId);
    if (idx < 0) {
      return null;
    }
    const current = segments.value[idx];
    const safeOffset = Math.max(0, Math.min(caretOffset, current.text.length));
    const leftText = current.text.slice(0, safeOffset).trimEnd();
    const rightText = current.text.slice(safeOffset).trimStart();
    if (!leftText || !rightText) {
      return null;
    }

    const prevEdgeAfter = edges.value.find((e) => e.leftLocalId === current.localId);
    beginCheckpoint("拆分段落");

    const updatedLeft = segments.value[idx];
    updatedLeft.text = leftText;
    markSegmentModified(updatedLeft);

    const rightId = createLocalId();
    const rightItem: SegmentStoreItem = {
      localId: rightId,
      serverId: null,
      orderKey: idx + 1,
      text: rightText,
      originalText: "",
      textLanguage: updatedLeft.textLanguage,
      detectedLanguage: updatedLeft.detectedLanguage,
      inferenceExclusionReason: null,
      syncState: "new",
      audioState: "pending",
      renderAssetId: null,
      renderVersion: 0,
      segmentRevision: 1,
      effectiveDurationSamples: null,
      groupId: updatedLeft.groupId,
      renderProfileId: updatedLeft.renderProfileId,
      voiceBindingId: updatedLeft.voiceBindingId,
      bindingOverride: updatedLeft.bindingOverride ? cloneJson(updatedLeft.bindingOverride) : null,
      renderProfileOverride: updatedLeft.renderProfileOverride ? cloneJson(updatedLeft.renderProfileOverride) : null,
      clearBindingOverride: false,
      clearRenderProfileOverride: false,
      frozenSnapshotStatus: "none",
      lastError: null,
    };

    const next = [...segments.value];
    next.splice(idx + 1, 0, rightItem);
    segments.value = next;
    normalizeOrderKeys();

    const orderedPairOverride = prevEdgeAfter
      ? [
          {
            leftLocalId: rightItem.localId,
            rightLocalId: prevEdgeAfter.rightLocalId,
            pauseDurationSeconds: prevEdgeAfter.pauseDurationSeconds,
            boundaryStrategy: prevEdgeAfter.boundaryStrategy,
            dirty: prevEdgeAfter.dirty,
          },
        ]
      : [];
    rebuildNeighborEdges({ orderedPairOverride });
    bumpTick();
    return { left: updatedLeft, right: rightItem };
  }

  function mergeWithNext(localId: string): SegmentStoreItem | null {
    const idx = findSegmentIndex(localId);
    if (idx < 0 || idx >= segments.value.length - 1) {
      return null;
    }
    const right = segments.value[idx + 1];
    const trailingEdge = edges.value.find((e) => e.leftLocalId === right.localId);

    beginCheckpoint("合并段落");

    const liveLeft = segments.value[idx];
    const liveRight = segments.value[idx + 1];
    liveLeft.text = `${liveLeft.text}${liveRight.text}`;
    markSegmentModified(liveLeft);

    if (liveRight.serverId && !deletedServerIds.value.includes(liveRight.serverId)) {
      deletedServerIds.value = [...deletedServerIds.value, liveRight.serverId];
    }

    const next = [...segments.value];
    next.splice(idx + 1, 1);
    segments.value = next;
    normalizeOrderKeys();

    const orderedPairOverride = trailingEdge
      ? [
          {
            leftLocalId: liveLeft.localId,
            rightLocalId: trailingEdge.rightLocalId,
            pauseDurationSeconds: trailingEdge.pauseDurationSeconds,
            boundaryStrategy: trailingEdge.boundaryStrategy,
            dirty: trailingEdge.dirty,
          },
        ]
      : [];
    rebuildNeighborEdges({ orderedPairOverride });
    bumpTick();
    return liveLeft;
  }

  function mergeWithPrev(localId: string): SegmentStoreItem | null {
    const idx = findSegmentIndex(localId);
    if (idx <= 0) {
      return null;
    }
    return mergeWithNext(segments.value[idx - 1].localId);
  }

  function deleteSegment(localId: string): boolean {
    const idx = findSegmentIndex(localId);
    if (idx < 0) {
      return false;
    }
    if (segments.value.length <= 1) {
      return false;
    }
    beginCheckpoint("删除段落");
    const target = segments.value[idx];
    if (target.serverId && !deletedServerIds.value.includes(target.serverId)) {
      deletedServerIds.value = [...deletedServerIds.value, target.serverId];
    }
    const next = [...segments.value];
    next.splice(idx, 1);
    segments.value = next;
    normalizeOrderKeys();
    rebuildNeighborEdges();
    bumpTick();
    return true;
  }

  function reorderSegments(orderedLocalIds: string[]): boolean {
    if (orderedLocalIds.length !== segments.value.length) {
      return false;
    }
    const byId = new Map(segments.value.map((seg) => [seg.localId, seg] as const));
    if (orderedLocalIds.some((id) => !byId.has(id)) || new Set(orderedLocalIds).size !== segments.value.length) {
      return false;
    }
    const currentOrder = segments.value.map((seg) => seg.localId);
    if (currentOrder.every((id, index) => id === orderedLocalIds[index])) {
      return false;
    }

    beginCheckpoint("调整段顺序");
    segments.value = orderedLocalIds.map((id) => byId.get(id)!);
    normalizeOrderKeys();
    rebuildNeighborEdges();
    bumpTick();
    return true;
  }

  function setSegmentRenderProfileOverride(
    localId: string,
    patch: RenderProfilePatch,
    options: { commitHistory?: boolean; label?: string } = {},
  ): boolean {
    const idx = findSegmentIndex(localId);
    if (idx < 0) {
      return false;
    }
    const commitHistory = options.commitHistory ?? true;
    if (!commitHistory && !activeSliderBeforeState) {
      flushTypingHistory();
      activeSliderBeforeState = {
        label: options.label ?? "调整段参数",
        beforeState: snapshotSerializableState(),
      };
    } else if (commitHistory && activeSliderBeforeState) {
      pushUndoEntry(activeSliderBeforeState.label, activeSliderBeforeState.beforeState);
      activeSliderBeforeState = null;
    } else if (commitHistory) {
      beginCheckpoint(options.label ?? "修改段参数", true);
    }

    const seg = segments.value[idx];
    seg.clearRenderProfileOverride = false;
    seg.renderProfileOverride = {
      ...(seg.renderProfileOverride ?? {}),
      ...cloneJson(patch),
    };
    markSegmentModified(seg);
    bumpTick();
    return true;
  }

  function setSegmentBindingOverride(
    localId: string,
    patch: VoiceBindingPatch,
    options: { label?: string } = {},
  ): boolean {
    const idx = findSegmentIndex(localId);
    if (idx < 0) {
      return false;
    }
    beginCheckpoint(options.label ?? "切换段音色预设");
    const seg = segments.value[idx];
    seg.clearBindingOverride = false;
    seg.bindingOverride = {
      ...(seg.bindingOverride ?? {}),
      ...cloneJson(patch),
    };
    markSegmentModified(seg);
    bumpTick();
    return true;
  }

  function clearSegmentOverrides(
    localId: string,
    which: "renderProfile" | "binding" | "both",
  ): boolean {
    const idx = findSegmentIndex(localId);
    if (idx < 0) {
      return false;
    }
    beginCheckpoint("清除段级覆盖");
    const seg = segments.value[idx];
    if (which === "renderProfile" || which === "both") {
      seg.renderProfileOverride = null;
      seg.clearRenderProfileOverride = true;
    }
    if (which === "binding" || which === "both") {
      seg.bindingOverride = null;
      seg.clearBindingOverride = true;
    }
    markSegmentModified(seg);
    bumpTick();
    return true;
  }

  function setProjectDefaults(
    patch: { renderProfile?: RenderProfilePatch; voiceBinding?: VoiceBindingPatch },
    options: { commitHistory?: boolean; label?: string } = {},
  ): boolean {
    const commitHistory = options.commitHistory ?? true;
    if (!commitHistory && !activeSliderBeforeState) {
      flushTypingHistory();
      activeSliderBeforeState = {
        label: options.label ?? "修改默认参数",
        beforeState: snapshotSerializableState(),
      };
    } else if (commitHistory && activeSliderBeforeState) {
      pushUndoEntry(activeSliderBeforeState.label, activeSliderBeforeState.beforeState);
      activeSliderBeforeState = null;
    } else if (commitHistory) {
      beginCheckpoint(options.label ?? "修改项目默认配置", true);
    }

    if (patch.renderProfile) {
      projectDefaults.value.renderProfilePatch = {
        ...projectDefaults.value.renderProfilePatch,
        ...cloneJson(patch.renderProfile),
      };
      projectDefaults.value.dirty = true;
    }
    if (patch.voiceBinding) {
      projectDefaults.value.voiceBindingPatch = {
        ...projectDefaults.value.voiceBindingPatch,
        ...cloneJson(patch.voiceBinding),
      };
      projectDefaults.value.dirty = true;
    }

    // 继承默认配置的段自动标 pending
    for (const seg of segments.value) {
      const inheritsProfile = patch.renderProfile && !seg.renderProfileId && !seg.renderProfileOverride;
      const inheritsBinding = patch.voiceBinding && !seg.voiceBindingId && !seg.bindingOverride;
      if (inheritsProfile || inheritsBinding) {
        if (seg.audioState !== "rendering") {
          seg.audioState = "pending";
        }
      }
    }
    bumpTick();
    return true;
  }

  function commitPendingSliderHistory(label?: string) {
    if (!activeSliderBeforeState) {
      return;
    }
    pushUndoEntry(label ?? activeSliderBeforeState.label, activeSliderBeforeState.beforeState);
    activeSliderBeforeState = null;
    bumpTick();
  }

  function applyDefaultsToAll() {
    beginCheckpoint("应用默认配置到全部段");
    projectDefaults.value.applyDefaultToAll = true;
    projectDefaults.value.dirty = true;
    for (const seg of segments.value) {
      seg.renderProfileOverride = null;
      seg.bindingOverride = null;
      seg.clearRenderProfileOverride = true;
      seg.clearBindingOverride = true;
      if (seg.audioState !== "rendering") {
        seg.audioState = "pending";
      }
    }
    bumpTick();
  }

  function setEdgePause(
    leftLocalId: string,
    rightLocalId: string,
    pauseDurationSeconds: number,
    options: { commitHistory?: boolean } = {},
  ): boolean {
    const edge = edges.value.find(
      (item) => item.leftLocalId === leftLocalId && item.rightLocalId === rightLocalId,
    );
    if (!edge) {
      return false;
    }
    if (edge.pauseDurationSeconds === pauseDurationSeconds) {
      return false;
    }
    const commitHistory = options.commitHistory ?? true;
    if (!commitHistory && !activeSliderBeforeState) {
      flushTypingHistory();
      activeSliderBeforeState = {
        label: "调整段间停顿",
        beforeState: snapshotSerializableState(),
      };
    } else if (commitHistory && activeSliderBeforeState) {
      pushUndoEntry(activeSliderBeforeState.label, activeSliderBeforeState.beforeState);
      activeSliderBeforeState = null;
    } else if (commitHistory) {
      beginCheckpoint("调整段间停顿", true);
    }

    const updatedEdge = edges.value.find(
      (item) => item.leftLocalId === leftLocalId && item.rightLocalId === rightLocalId,
    );
    if (!updatedEdge) {
      return false;
    }
    updatedEdge.pauseDurationSeconds = pauseDurationSeconds;
    updatedEdge.dirty = true;
    bumpTick();
    return true;
  }

  function setEdgeBoundaryStrategy(
    leftLocalId: string,
    rightLocalId: string,
    boundaryStrategy: string,
  ): boolean {
    const edge = edges.value.find(
      (item) => item.leftLocalId === leftLocalId && item.rightLocalId === rightLocalId,
    );
    if (!edge || edge.boundaryStrategyLocked || edge.boundaryStrategy === boundaryStrategy) {
      return false;
    }
    beginCheckpoint("切换边界策略");
    const updatedEdge = edges.value.find(
      (item) => item.leftLocalId === leftLocalId && item.rightLocalId === rightLocalId,
    );
    if (!updatedEdge) {
      return false;
    }
    updatedEdge.boundaryStrategy = boundaryStrategy;
    updatedEdge.dirty = true;
    bumpTick();
    return true;
  }

  function undoLocal(): boolean {
    if (pendingTyping) {
      flushTypingHistory();
    } else if (activeSliderBeforeState) {
      commitPendingSliderHistory();
    }
    const stack = undoStack.value;
    if (stack.length === 0) {
      return false;
    }
    const entry = stack[stack.length - 1];
    const currentSnapshot = snapshotSerializableState();
    undoStack.value = stack.slice(0, -1);
    redoStack.value = [...redoStack.value, { label: entry.label, afterState: currentSnapshot }];
    applySerializableState(entry.beforeState);
    return true;
  }

  function redoLocal(): boolean {
    const stack = redoStack.value;
    if (stack.length === 0) {
      return false;
    }
    const entry = stack[stack.length - 1];
    const currentSnapshot = snapshotSerializableState();
    redoStack.value = stack.slice(0, -1);
    undoStack.value = [...undoStack.value, { label: entry.label, beforeState: currentSnapshot }];
    applySerializableState(entry.afterState);
    return true;
  }

  const orderDirty = computed(() => {
    void localVersionTick.value;
    const current = segments.value.map((seg) => seg.serverId ?? seg.localId);
    if (current.length !== baselineOrder.value.length) {
      return true;
    }
    return current.some((id, index) => id !== baselineOrder.value[index]);
  });

  const hasPendingChanges = computed(() => {
    void localVersionTick.value;
    if (deletedServerIds.value.length > 0 || projectDefaults.value.dirty || orderDirty.value) {
      return true;
    }
    if (segments.value.some((seg) => seg.syncState !== "synced" || seg.audioState !== "ready")) {
      return true;
    }
    return edges.value.some((edge) => edge.dirty);
  });

  const pendingRenderCount = computed(() => {
    void localVersionTick.value;
    return segments.value.filter(
      (seg) => seg.syncState !== "synced" || seg.audioState !== "ready",
    ).length;
  });

  function buildApplyChangesRequest(options: {
    triggerRender?: boolean;
    targetSegmentIds?: string[] | null;
    historyLabel?: string | null;
  } = {}): ApplyChangesRequest {
    flushTypingHistory();
    commitPendingSliderHistory();

    const segmentOps: ApplySegmentOp[] = [];
    for (const delId of deletedServerIds.value) {
      segmentOps.push({ op: "delete", segment_id: delId });
    }

    for (let i = 0; i < segments.value.length; i += 1) {
      const seg = segments.value[i];
      const prev = i > 0 ? segments.value[i - 1] : null;
      if (seg.syncState === "new") {
        segmentOps.push({
          op: "insert",
          local_id: seg.localId,
          after_id: prev ? prev.serverId ?? prev.localId : null,
          text: seg.text,
          text_language: seg.textLanguage,
          ...(seg.bindingOverride ? { binding: cloneJson(seg.bindingOverride) } : {}),
          ...(seg.renderProfileOverride ? { render_profile: cloneJson(seg.renderProfileOverride) } : {}),
        });
      } else if (seg.syncState === "modified" && seg.serverId) {
        segmentOps.push({
          op: "update",
          segment_id: seg.serverId,
          ...(seg.text !== seg.originalText ? { text: seg.text } : {}),
          ...(seg.bindingOverride ? { binding: cloneJson(seg.bindingOverride) } : {}),
          ...(seg.renderProfileOverride ? { render_profile: cloneJson(seg.renderProfileOverride) } : {}),
          ...(seg.clearBindingOverride ? { clear_binding_override: true } : {}),
          ...(seg.clearRenderProfileOverride ? { clear_render_profile_override: true } : {}),
        });
      }
    }

    const orderedIds = orderDirty.value
      ? segments.value.map((seg) => seg.serverId ?? seg.localId)
      : null;

    const edgePatches: ApplyEdgePatch[] = [];
    for (const edge of edges.value) {
      if (!edge.dirty) {
        continue;
      }
      const leftSeg = segments.value.find((s) => s.localId === edge.leftLocalId);
      const rightSeg = segments.value.find((s) => s.localId === edge.rightLocalId);
      if (!leftSeg || !rightSeg) {
        continue;
      }
      edgePatches.push({
        left_id: leftSeg.serverId ?? leftSeg.localId,
        right_id: rightSeg.serverId ?? rightSeg.localId,
        ...(edge.pauseDurationSeconds !== edge.originalPauseDurationSeconds
          ? { pause_duration_seconds: edge.pauseDurationSeconds }
          : {}),
        ...(edge.boundaryStrategy !== edge.originalBoundaryStrategy
          ? { boundary_strategy: edge.boundaryStrategy }
          : {}),
      });
    }

    const defaultConfigPatch =
      projectDefaults.value.dirty &&
      (hasObjectValues(projectDefaults.value.renderProfilePatch as Record<string, unknown>) ||
        hasObjectValues(projectDefaults.value.voiceBindingPatch as Record<string, unknown>))
        ? {
            ...(hasObjectValues(projectDefaults.value.renderProfilePatch as Record<string, unknown>)
              ? { render_profile: cloneJson(projectDefaults.value.renderProfilePatch) }
              : {}),
            ...(hasObjectValues(projectDefaults.value.voiceBindingPatch as Record<string, unknown>)
              ? { voice_binding: cloneJson(projectDefaults.value.voiceBindingPatch) }
              : {}),
          }
        : null;

    return {
      base_document_version: Math.max(1, baseDocumentVersion.value),
      ...(defaultConfigPatch ? { default_config_patch: defaultConfigPatch } : {}),
      apply_default_to_all: projectDefaults.value.applyDefaultToAll,
      segment_ops: segmentOps,
      ...(orderedIds ? { ordered_ids: orderedIds } : {}),
      edge_patches: edgePatches,
      trigger_render: options.triggerRender ?? true,
      ...(options.targetSegmentIds ? { target_segment_ids: [...options.targetSegmentIds] } : {}),
      ...(options.historyLabel ? { history_label: options.historyLabel } : {}),
    };
  }

  function reconcileApplyResult(response: ApplyChangesResponse) {
    const idMapping = response.id_mapping ?? {};
    for (const seg of segments.value) {
      if (seg.serverId === null && idMapping[seg.localId]) {
        seg.serverId = idMapping[seg.localId];
      }
      seg.syncState = "synced";
      seg.originalText = seg.text;
      seg.bindingOverride = null;
      seg.renderProfileOverride = null;
      seg.clearBindingOverride = false;
      seg.clearRenderProfileOverride = false;
    }

    deletedServerIds.value = [];
    baselineOrder.value = segments.value.map((seg) => seg.serverId ?? seg.localId);
    projectDefaults.value = {
      ...createDefaultProjectDefaults(),
      defaultPauseDurationSeconds: projectDefaults.value.defaultPauseDurationSeconds,
    };
    for (const edge of edges.value) {
      edge.dirty = false;
      edge.originalPauseDurationSeconds = edge.pauseDurationSeconds;
      edge.originalBoundaryStrategy = edge.boundaryStrategy;
    }
    baseDocumentVersion.value = response.document_version;
    backendHistory.value = cloneJson(response.history);
    clearHistoryStacks();

    if (response.snapshot) {
      hydrateFromSession(
        response.snapshot,
        response.snapshot.segments,
        response.snapshot.edges ?? [],
        {
          defaultPauseDurationSeconds: projectDefaults.value.defaultPauseDurationSeconds,
          preserveLocalIds: true,
        },
      );
    } else {
      bumpTick();
    }
  }

  function exportDraftDiff(): SegmentStoreDraftDiff {
    flushTypingHistory();
    return {
      baseDocumentVersion: baseDocumentVersion.value,
      deletedServerIds: [...deletedServerIds.value],
      segments: segments.value.map((seg) => ({
        localId: seg.localId,
        serverId: seg.serverId,
        text: seg.text,
        textLanguage: seg.textLanguage,
        syncState: seg.syncState,
        bindingOverride: seg.bindingOverride ? cloneJson(seg.bindingOverride) : null,
        renderProfileOverride: seg.renderProfileOverride ? cloneJson(seg.renderProfileOverride) : null,
        clearBindingOverride: seg.clearBindingOverride,
        clearRenderProfileOverride: seg.clearRenderProfileOverride,
      })),
      edgePatches: edges.value
        .filter((edge) => edge.dirty)
        .map((edge) => ({
          leftLocalId: edge.leftLocalId,
          rightLocalId: edge.rightLocalId,
          pauseDurationSeconds: edge.pauseDurationSeconds,
          boundaryStrategy: edge.boundaryStrategy,
        })),
      projectDefaults: cloneJson(projectDefaults.value),
    };
  }

  function restoreDraftDiff(diff: SegmentStoreDraftDiff | null | undefined) {
    if (!diff) {
      return;
    }
    const existingById = new Map<string, SegmentStoreItem>();
    for (const seg of segments.value) {
      existingById.set(seg.localId, seg);
      if (seg.serverId) {
        existingById.set(seg.serverId, seg);
      }
    }
    const deletedSet = new Set(diff.deletedServerIds);
    deletedServerIds.value = [...deletedSet];

    const restoredSegments: SegmentStoreItem[] = [];
    for (let idx = 0; idx < diff.segments.length; idx += 1) {
      const entry = diff.segments[idx];
      if (entry.serverId && deletedSet.has(entry.serverId)) {
        continue;
      }
      const existing =
        existingById.get(entry.localId) ??
        (entry.serverId ? existingById.get(entry.serverId) : undefined);
      if (existing) {
        restoredSegments.push({
          ...existing,
          localId: entry.localId,
          orderKey: idx,
          text: entry.text,
          textLanguage: entry.textLanguage,
          syncState: entry.syncState,
          audioState: entry.syncState === "synced" ? existing.audioState : "pending",
          bindingOverride: entry.bindingOverride ? cloneJson(entry.bindingOverride) : null,
          renderProfileOverride: entry.renderProfileOverride ? cloneJson(entry.renderProfileOverride) : null,
          clearBindingOverride: entry.clearBindingOverride,
          clearRenderProfileOverride: entry.clearRenderProfileOverride,
        });
      } else {
        restoredSegments.push({
          localId: entry.localId,
          serverId: entry.serverId,
          orderKey: idx,
          text: entry.text,
          originalText: "",
          textLanguage: entry.textLanguage || "auto",
          detectedLanguage: null,
          inferenceExclusionReason: null,
          syncState: "new",
          audioState: "pending",
          renderAssetId: null,
          renderVersion: 0,
          segmentRevision: 1,
          effectiveDurationSamples: null,
          groupId: null,
          renderProfileId: null,
          voiceBindingId: null,
          bindingOverride: entry.bindingOverride ? cloneJson(entry.bindingOverride) : null,
          renderProfileOverride: entry.renderProfileOverride ? cloneJson(entry.renderProfileOverride) : null,
          clearBindingOverride: entry.clearBindingOverride,
          clearRenderProfileOverride: entry.clearRenderProfileOverride,
          frozenSnapshotStatus: "none",
          lastError: null,
        });
      }
    }

    segments.value = restoredSegments;
    projectDefaults.value = cloneJson(diff.projectDefaults);
    rebuildNeighborEdges({
      orderedPairOverride: diff.edgePatches.map((patch) => ({
        ...patch,
        dirty: true,
      })),
    });
    clearHistoryStacks();
  }

  return {
    documentId,
    baseDocumentVersion,
    segments,
    edges,
    deletedServerIds,
    projectDefaults,
    backendHistory,
    presetResolutionMap,

    visibleSegments: computed(() => segments.value),
    hasLocalUndo: computed(() => {
      void localVersionTick.value;
      return undoStack.value.length > 0 || pendingTyping !== null || activeSliderBeforeState !== null;
    }),
    hasLocalRedo: computed(() => {
      void localVersionTick.value;
      return redoStack.value.length > 0;
    }),
    canUndo: computed(() => {
      void localVersionTick.value;
      return (
        undoStack.value.length > 0 ||
        pendingTyping !== null ||
        activeSliderBeforeState !== null ||
        backendHistory.value.can_undo
      );
    }),
    canRedo: computed(() => {
      void localVersionTick.value;
      return redoStack.value.length > 0 || backendHistory.value.can_redo;
    }),
    undoLabel: computed(() => {
      void localVersionTick.value;
      if (pendingTyping) {
        return pendingTyping.label;
      }
      if (activeSliderBeforeState) {
        return activeSliderBeforeState.label;
      }
      const stack = undoStack.value;
      if (stack.length > 0) {
        return stack[stack.length - 1].label;
      }
      return backendHistory.value.can_undo ? backendHistory.value.undo_label ?? "撤回上一已生成版本" : null;
    }),
    redoLabel: computed(() => {
      void localVersionTick.value;
      const stack = redoStack.value;
      if (stack.length > 0) {
        return stack[stack.length - 1].label;
      }
      return backendHistory.value.can_redo ? backendHistory.value.redo_label ?? "重做已生成版本" : null;
    }),
    undoDepth: computed(() => undoStack.value.length),
    redoDepth: computed(() => redoStack.value.length),
    orderDirty,
    hasPendingChanges,
    pendingRenderCount,

    hydrateFromSession,
    reset,
    flushTypingHistory,
    commitPendingSliderHistory,
    clearHistoryStacks,
    updateSegmentText,
    insertSegment,
    appendSegment,
    splitSegment,
    mergeWithNext,
    mergeWithPrev,
    deleteSegment,
    reorderSegments,
    setSegmentRenderProfileOverride,
    setSegmentBindingOverride,
    clearSegmentOverrides,
    setProjectDefaults,
    applyDefaultsToAll,
    setEdgePause,
    setEdgeBoundaryStrategy,
    undoLocal,
    redoLocal,
    buildApplyChangesRequest,
    reconcileApplyResult,
    exportDraftDiff,
    restoreDraftDiff,
  };
}

export type SegmentStoreInstance = ReturnType<typeof createSegmentStore>;

let singletonStore: SegmentStoreInstance | null = null;

export function useSegmentStore(): SegmentStoreInstance {
  if (!singletonStore) {
    singletonStore = createSegmentStore();
  }
  return singletonStore;
}
