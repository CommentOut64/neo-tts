import type { CatalogTreeItem, ModelPreset } from "@/api/modelCatalog";
import { pickDefaultPreset, resolvePresetsForModel } from "@/features/modelPresetTree";
import type {
  ApplyChangesRequest,
  ApplyEdgePatch,
  ApplySegmentOp,
  CheckpointWorkingSnapshotProjection,
  EditableSegment,
  EditHistorySummary,
  EditorStateResponse,
  RenderProfile,
  RenderProfilePatch,
  VoiceBinding,
  VoiceBindingPatch,
} from "@/types/editSession";
import {
  DEFAULT_PAUSE_DURATION_SECONDS,
  LAYER1_MAX_HISTORY_DEPTH,
  type CommittedBaseline,
  type CommittedEdgeBaseline,
  type CommittedSegmentBaseline,
  type DerivedEditorDiff,
  type LocalMutationResult,
  type SegmentAudioState,
  type SegmentSyncState,
  type SelectionState,
  type WorkingDraft,
  type WorkingEdge,
  type WorkingProjectDefaults,
  type WorkingSegment,
  type WorkspaceDocState,
  type WorkspaceDraftDiff,
} from "@/types/workspaceEditor";
import {
  buildSegmentDisplayText,
  splitSegmentTerminalCapsule,
} from "@/utils/segmentTextDisplay";

let uidCounter = 0;

export function createSegmentUid(prefix = "local-seg"): string {
  uidCounter += 1;
  return `${prefix}-${Date.now().toString(36)}-${uidCounter}`;
}

export function edgePairKey(leftUid: string, rightUid: string): string {
  return `${leftUid}::${rightUid}`;
}

export function createEmptyBackendHistory(): EditHistorySummary {
  return {
    can_undo: false,
    can_redo: false,
    undo_label: null,
    redo_label: null,
    cursor: null,
    depth: 0,
  };
}

export function createEmptyProjectDefaults(
  defaultPauseDurationSeconds = DEFAULT_PAUSE_DURATION_SECONDS,
): WorkingProjectDefaults {
  return {
    renderProfilePatch: {},
    voiceBindingPatch: {},
    applyDefaultToAll: false,
    defaultPauseDurationSeconds,
  };
}

export function createEmptyWorkingDraft(
  defaultPauseDurationSeconds = DEFAULT_PAUSE_DURATION_SECONDS,
): WorkingDraft {
  return {
    segments: [],
    edges: [],
    projectDefaults: createEmptyProjectDefaults(defaultPauseDurationSeconds),
  };
}

export function createEmptyDocState(): WorkspaceDocState {
  return {
    baseline: null,
    working: createEmptyWorkingDraft(),
    undoStack: [],
    redoStack: [],
  };
}

export function cloneWorkingDraft(working: WorkingDraft): WorkingDraft {
  return {
    segments: working.segments.map((seg) => ({
      ...seg,
      bindingOverride: seg.bindingOverride ? { ...seg.bindingOverride } : null,
      renderProfileOverride: seg.renderProfileOverride
        ? {
            ...seg.renderProfileOverride,
            reference_override: seg.renderProfileOverride.reference_override
              ? { ...seg.renderProfileOverride.reference_override }
              : seg.renderProfileOverride.reference_override,
            extra_overrides: seg.renderProfileOverride.extra_overrides
              ? { ...seg.renderProfileOverride.extra_overrides }
              : seg.renderProfileOverride.extra_overrides,
          }
        : null,
    })),
    edges: working.edges.map((edge) => ({ ...edge })),
    projectDefaults: {
      renderProfilePatch: { ...working.projectDefaults.renderProfilePatch },
      voiceBindingPatch: { ...working.projectDefaults.voiceBindingPatch },
      applyDefaultToAll: working.projectDefaults.applyDefaultToAll,
      defaultPauseDurationSeconds: working.projectDefaults.defaultPauseDurationSeconds,
    },
  };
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

function normalizeNullablePatch<T extends object>(patch: T | null | undefined): T | null {
  if (!patch) {
    return null;
  }
  const cleaned: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(patch as Record<string, unknown>)) {
    if (value !== undefined) {
      cleaned[key] = value;
    }
  }
  return Object.keys(cleaned).length > 0 ? (cleaned as T) : null;
}

function stableJson(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => stableJson(item)).join(",")}]`;
  }
  const entries = Object.entries(value as Record<string, unknown>)
    .filter(([, v]) => v !== undefined)
    .sort(([a], [b]) => a.localeCompare(b));
  return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${stableJson(v)}`).join(",")}}`;
}

function numbersEqual(a: number | null | undefined, b: number | null | undefined): boolean {
  if (a === b) return true;
  if (typeof a === "number" && typeof b === "number") {
    return Math.abs(a - b) < 1e-6;
  }
  return false;
}

function resolveEffectiveProfileForBaselineSegment(
  baseline: CommittedBaseline,
  segBase: CommittedSegmentBaseline | undefined,
): RenderProfile | null {
  if (segBase?.renderProfileId && baseline.renderProfilesById[segBase.renderProfileId]) {
    return baseline.renderProfilesById[segBase.renderProfileId];
  }
  if (segBase?.groupId) {
    const group = baseline.groupsById[segBase.groupId];
    if (group?.render_profile_id && baseline.renderProfilesById[group.render_profile_id]) {
      return baseline.renderProfilesById[group.render_profile_id];
    }
  }
  if (baseline.defaultRenderProfileId && baseline.renderProfilesById[baseline.defaultRenderProfileId]) {
    return baseline.renderProfilesById[baseline.defaultRenderProfileId];
  }
  return null;
}

function resolveEffectiveBindingForBaselineSegment(
  baseline: CommittedBaseline,
  segBase: CommittedSegmentBaseline | undefined,
): VoiceBinding | null {
  if (segBase?.voiceBindingId && baseline.voiceBindingsById[segBase.voiceBindingId]) {
    return baseline.voiceBindingsById[segBase.voiceBindingId];
  }
  if (segBase?.groupId) {
    const group = baseline.groupsById[segBase.groupId];
    if (group?.voice_binding_id && baseline.voiceBindingsById[group.voice_binding_id]) {
      return baseline.voiceBindingsById[group.voice_binding_id];
    }
  }
  if (baseline.defaultVoiceBindingId && baseline.voiceBindingsById[baseline.defaultVoiceBindingId]) {
    return baseline.voiceBindingsById[baseline.defaultVoiceBindingId];
  }
  return null;
}

function hasSegmentOwnProfileOverride(
  baseline: CommittedBaseline,
  segBase: Pick<CommittedSegmentBaseline, "renderProfileId">,
): boolean {
  if (!segBase.renderProfileId) return false;
  const profile = baseline.renderProfilesById[segBase.renderProfileId];
  return profile?.scope === "segment";
}

function hasSegmentOwnBindingOverride(
  baseline: CommittedBaseline,
  segBase: Pick<CommittedSegmentBaseline, "voiceBindingId">,
): boolean {
  if (!segBase.voiceBindingId) return false;
  const binding = baseline.voiceBindingsById[segBase.voiceBindingId];
  return binding?.scope === "segment";
}

function pruneProfilePatchAgainstEffective(
  patch: RenderProfilePatch | null | undefined,
  effective: RenderProfile | null,
): RenderProfilePatch | null {
  if (!patch) return null;
  const next: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(patch)) {
    if (value === undefined) continue;
    if (effective) {
      const baseVal = (effective as unknown as Record<string, unknown>)[key];
      if (typeof value === "number" && typeof baseVal === "number" && numbersEqual(value, baseVal)) {
        continue;
      }
      if (stableJson(value) === stableJson(baseVal)) {
        continue;
      }
    }
    next[key] = value;
  }
  return Object.keys(next).length > 0 ? (next as RenderProfilePatch) : null;
}

const CATALOG_IDENTITY_FIELDS = [
  "model_id",
  "model_revision",
  "preset_id",
  "preset_revision",
] as const;

function pruneBindingPatchAgainstEffective(
  patch: VoiceBindingPatch | null | undefined,
  effective: VoiceBinding | null,
): VoiceBindingPatch | null {
  if (!patch) return null;
  const next: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(patch)) {
    if (value === undefined) continue;
    if (effective) {
      const baseVal = (effective as unknown as Record<string, unknown>)[key];
      if (stableJson(value) === stableJson(baseVal)) {
        continue;
      }
    }
    next[key] = value;
  }
  if (Object.keys(next).length === 0) {
    return null;
  }
  // 后端 VoiceBindingIdentityResolver 要求 catalog 身份字段成对原子提交；
  // 同模型切预设时不能只保留变更的 preset_* 而剪掉未变的 model_id/model_revision。
  const hasCatalogDiff = CATALOG_IDENTITY_FIELDS.some((field) => field in next);
  if (hasCatalogDiff) {
    const patchRec = patch as Record<string, unknown>;
    const effRec = effective as unknown as Record<string, unknown> | null;
    for (const field of CATALOG_IDENTITY_FIELDS) {
      if (next[field] !== undefined) continue;
      const candidate = patchRec[field] !== undefined ? patchRec[field] : effRec?.[field];
      if (typeof candidate === "string" && candidate.length > 0) {
        next[field] = candidate;
      }
    }
  }
  return next as VoiceBindingPatch;
}

export function resolveUid(working: WorkingDraft, idOrUid: string | null | undefined): string | null {
  if (!idOrUid) return null;
  const direct = working.segments.find((s) => s.uid === idOrUid);
  if (direct) return direct.uid;
  const byServer = working.segments.find((s) => s.serverId === idOrUid);
  return byServer ? byServer.uid : null;
}

export function resolveEdgeKey(working: WorkingDraft, edgeIdOrKey: string | null | undefined): string | null {
  if (!edgeIdOrKey) return null;
  for (const edge of working.edges) {
    const key = edgePairKey(edge.leftUid, edge.rightUid);
    if (key === edgeIdOrKey || (edge.edgeId && edge.edgeId === edgeIdOrKey)) {
      return key;
    }
  }
  return null;
}

/**
 * 从单次一致读取结果构建不可变 baseline 与初始 working。
 * 同文档按 serverId 保留原 uid（支持回执 id_mapping 保留新插入段 uid）；新文档重新建立 uid。
 */
export function hydrateFromEditorState(
  state: EditorStateResponse,
  previousDoc?: WorkspaceDocState | null,
  idMapping?: Record<string, string> | null,
): WorkspaceDocState {
  if (state.session_status !== "ready" || !state.document_id || state.document_version === null) {
    return createEmptyDocState();
  }

  const sameDocument = previousDoc?.baseline?.documentId === state.document_id;
  const uidByServerId = new Map<string, string>();
  if (sameDocument && previousDoc) {
    for (const seg of previousDoc.working.segments) {
      if (seg.serverId) {
        uidByServerId.set(seg.serverId, seg.uid);
      }
    }
  }
  if (idMapping) {
    for (const [localUid, serverId] of Object.entries(idMapping)) {
      if (serverId && localUid) {
        uidByServerId.set(serverId, localUid);
      }
    }
  }

  const orderedRawSegments = [...state.segments].sort((a, b) => a.order_key - b.order_key);
  const segmentsByServerId: Record<string, CommittedSegmentBaseline> = {};
  const orderedServerIds: string[] = [];

  for (const seg of orderedRawSegments) {
    const text = buildSegmentDisplayText(seg);
    orderedServerIds.push(seg.segment_id);
    segmentsByServerId[seg.segment_id] = {
      serverId: seg.segment_id,
      orderKey: seg.order_key,
      text,
      textLanguage: seg.text_language || "auto",
      detectedLanguage: seg.detected_language ?? null,
      inferenceExclusionReason: seg.inference_exclusion_reason ?? null,
      audioState: mapRenderStatusToAudioState(seg),
      renderAssetId: seg.render_asset_id ?? null,
      renderVersion: seg.render_version ?? 0,
      segmentRevision: seg.segment_revision ?? 0,
      effectiveDurationSamples: seg.effective_duration_samples ?? null,
      groupId: seg.group_id ?? null,
      renderProfileId: seg.render_profile_id ?? null,
      voiceBindingId: seg.voice_binding_id ?? null,
      frozenSnapshotStatus: "none",
      raw: seg,
    };
  }

  const edgesByPairKey: Record<string, CommittedEdgeBaseline> = {};
  for (const edge of state.edges) {
    const key = edgePairKey(edge.left_segment_id, edge.right_segment_id);
    edgesByPairKey[key] = {
      edgeId: edge.edge_id,
      leftServerId: edge.left_segment_id,
      rightServerId: edge.right_segment_id,
      pauseDurationSeconds: edge.pause_duration_seconds,
      boundaryStrategy: edge.boundary_strategy,
      boundaryStrategyLocked: Boolean(edge.boundary_strategy_locked),
      effectiveBoundaryStrategy: edge.effective_boundary_strategy ?? null,
      edgeStatus: edge.edge_status,
      raw: edge,
    };
  }

  const groupsById: Record<string, (typeof state.groups)[number]> = {};
  for (const g of state.groups) groupsById[g.group_id] = g;
  const renderProfilesById: Record<string, RenderProfile> = {};
  for (const p of state.render_profiles) renderProfilesById[p.render_profile_id] = p;
  const voiceBindingsById: Record<string, VoiceBinding> = {};
  for (const b of state.voice_bindings) voiceBindingsById[b.voice_binding_id] = b;

  const defaultPause =
    state.edges.length > 0 ? state.edges[0].pause_duration_seconds : DEFAULT_PAUSE_DURATION_SECONDS;

  const baseline: CommittedBaseline = {
    stateRevision: state.state_revision,
    projectId: state.project_id,
    workspaceId: state.workspace_id,
    documentId: state.document_id,
    documentVersion: state.document_version,
    headSnapshotId: state.head_snapshot_id,
    sourceText: state.snapshot.source_text ?? null,
    defaultRenderProfileId: state.snapshot.default_render_profile_id ?? null,
    defaultVoiceBindingId: state.snapshot.default_voice_binding_id ?? null,
    defaultPauseDurationSeconds: defaultPause,
    orderedServerIds,
    segmentsByServerId,
    edgesByPairKey,
    groupsById,
    renderProfilesById,
    voiceBindingsById,
    backendHistory: state.history ?? createEmptyBackendHistory(),
    presetResolutionMap: state.snapshot.preset_resolution_map ?? {},
    playbackCoverage: state.playback_coverage,
  };

  const workingSegments: WorkingSegment[] = orderedServerIds.map((serverId) => {
    const base = segmentsByServerId[serverId];
    const uid = uidByServerId.get(serverId) ?? serverId;
    return {
      uid,
      serverId,
      text: base.text,
      textLanguage: base.textLanguage,
      detectedLanguage: base.detectedLanguage,
      inferenceExclusionReason: base.inferenceExclusionReason,
      audioState: base.audioState,
      renderAssetId: base.renderAssetId,
      renderVersion: base.renderVersion,
      segmentRevision: base.segmentRevision,
      effectiveDurationSamples: base.effectiveDurationSamples,
      groupId: base.groupId,
      renderProfileId: base.renderProfileId,
      voiceBindingId: base.voiceBindingId,
      bindingOverride: null,
      renderProfileOverride: null,
      clearBindingOverride: false,
      clearRenderProfileOverride: false,
      frozenSnapshotStatus: base.frozenSnapshotStatus,
      lastError: null,
    };
  });

  const workingEdges = rebuildEdgesForSegments(workingSegments, [], baseline, defaultPause);

  return {
    baseline,
    working: {
      segments: workingSegments,
      edges: workingEdges,
      projectDefaults: createEmptyProjectDefaults(defaultPause),
    },
    undoStack: [],
    redoStack: [],
  };
}

/**
 * 从 checkpoint 完整工作快照构建暂停态只读展示（保留精确 id_mapping 的 uid，不猜配文本/位置）。
 */
export function buildPausedWorkingDraft(
  projection: CheckpointWorkingSnapshotProjection,
  completedSegmentIds: string[],
  previousWorking?: WorkingDraft | null,
  idMapping?: Record<string, string> | null,
): WorkingDraft {
  const completedSet = new Set(completedSegmentIds);
  const uidByServerId = new Map<string, string>();
  if (previousWorking) {
    for (const seg of previousWorking.segments) {
      if (seg.serverId) uidByServerId.set(seg.serverId, seg.uid);
    }
  }
  if (idMapping) {
    for (const [localUid, serverId] of Object.entries(idMapping)) {
      if (localUid && serverId) uidByServerId.set(serverId, localUid);
    }
  }

  const ordered = [...projection.segments].sort((a, b) => a.order_key - b.order_key);
  const segments: WorkingSegment[] = ordered.map((seg) => {
    const uid = uidByServerId.get(seg.segment_id) ?? seg.segment_id;
    const isCompleted = completedSet.has(seg.segment_id);
    return {
      uid,
      serverId: seg.segment_id,
      text: buildSegmentDisplayText(seg),
      textLanguage: seg.text_language || "auto",
      detectedLanguage: seg.detected_language ?? null,
      inferenceExclusionReason: seg.inference_exclusion_reason ?? null,
      audioState: isCompleted ? "ready" : "pending",
      renderAssetId: isCompleted ? seg.render_asset_id ?? null : null,
      renderVersion: seg.render_version ?? 0,
      segmentRevision: seg.segment_revision ?? 0,
      effectiveDurationSamples: isCompleted ? seg.effective_duration_samples ?? null : null,
      groupId: seg.group_id ?? null,
      renderProfileId: seg.render_profile_id ?? null,
      voiceBindingId: seg.voice_binding_id ?? null,
      bindingOverride: null,
      renderProfileOverride: null,
      clearBindingOverride: false,
      clearRenderProfileOverride: false,
      frozenSnapshotStatus: "none",
      lastError: null,
    };
  });

  const serverToUid = new Map(segments.map((s) => [s.serverId!, s.uid]));
  const edges: WorkingEdge[] = [];
  const edgeByServerPair = new Map(
    projection.edges.map((e) => [edgePairKey(e.left_segment_id, e.right_segment_id), e]),
  );
  for (let i = 0; i < segments.length - 1; i += 1) {
    const left = segments[i];
    const right = segments[i + 1];
    const rawEdge = edgeByServerPair.get(edgePairKey(left.serverId!, right.serverId!));
    edges.push({
      edgeId: rawEdge?.edge_id ?? null,
      leftUid: serverToUid.get(left.serverId!) ?? left.uid,
      rightUid: serverToUid.get(right.serverId!) ?? right.uid,
      pauseDurationSeconds: rawEdge?.pause_duration_seconds ?? DEFAULT_PAUSE_DURATION_SECONDS,
      boundaryStrategy: rawEdge?.boundary_strategy ?? "crossfade",
      boundaryStrategyLocked: rawEdge?.boundary_strategy_locked ?? false,
      effectiveBoundaryStrategy: rawEdge?.effective_boundary_strategy ?? null,
      edgeStatus:
        completedSet.has(left.serverId!) && completedSet.has(right.serverId!)
          ? rawEdge?.edge_status ?? "ready"
          : "pending",
    });
  }

  return {
    segments,
    edges,
    projectDefaults: createEmptyProjectDefaults(
      edges[0]?.pauseDurationSeconds ?? DEFAULT_PAUSE_DURATION_SECONDS,
    ),
  };
}

/**
 * 按新段顺序重建邻边：保留仍存在的相邻边属性；新相邻边不带走旧 edgeId。
 */
export function rebuildEdgesForSegments(
  segments: WorkingSegment[],
  existingEdges: WorkingEdge[],
  baseline: CommittedBaseline | null,
  defaultPauseSeconds = DEFAULT_PAUSE_DURATION_SECONDS,
): WorkingEdge[] {
  const existingByPair = new Map<string, WorkingEdge>();
  for (const edge of existingEdges) {
    existingByPair.set(edgePairKey(edge.leftUid, edge.rightUid), edge);
  }

  const nextEdges: WorkingEdge[] = [];
  for (let i = 0; i < segments.length - 1; i += 1) {
    const left = segments[i];
    const right = segments[i + 1];
    const pair = edgePairKey(left.uid, right.uid);
    const existing = existingByPair.get(pair);
    if (existing) {
      nextEdges.push({ ...existing });
      continue;
    }
    const baseEdge =
      left.serverId && right.serverId && baseline
        ? baseline.edgesByPairKey[edgePairKey(left.serverId, right.serverId)]
        : undefined;
    if (baseEdge) {
      nextEdges.push({
        edgeId: baseEdge.edgeId,
        leftUid: left.uid,
        rightUid: right.uid,
        pauseDurationSeconds: baseEdge.pauseDurationSeconds,
        boundaryStrategy: baseEdge.boundaryStrategy,
        boundaryStrategyLocked: baseEdge.boundaryStrategyLocked,
        effectiveBoundaryStrategy: baseEdge.effectiveBoundaryStrategy,
        edgeStatus: baseEdge.edgeStatus,
      });
    } else {
      nextEdges.push({
        edgeId: null,
        leftUid: left.uid,
        rightUid: right.uid,
        pauseDurationSeconds: defaultPauseSeconds,
        boundaryStrategy: "crossfade",
        boundaryStrategyLocked: false,
        effectiveBoundaryStrategy: null,
        edgeStatus: "pending",
      });
    }
  }
  return nextEdges;
}

/**
 * 纯函数派生全部 dirty / 待渲染 / 同步状态 / 签名，不缓存可写 dirty 布尔值。
 */
/**
 * 判断段文本是否仅删除了句末终结标点（其余正文与结尾闭合符与基线完全一致）。
 * 该情况后端重渲染会自动补齐默认句末标点，不应触发“有待生成更改”状态。
 */
export function isTerminalOnlyDeletion(currentText: string, baselineText: string): boolean {
  if (currentText === baselineText) return false;
  const curParts = splitSegmentTerminalCapsule(currentText);
  const baseParts = splitSegmentTerminalCapsule(baselineText);
  return (
    curParts.stem.length > 0 &&
    curParts.terminal === "" &&
    baseParts.terminal.length > 0 &&
    curParts.stem === baseParts.stem &&
    curParts.closerSuffix === baseParts.closerSuffix
  );
}

/**
 * 退出编辑态时自动补全缺失的句末终结标点：
 * 若正文与闭合符仍与基线一致，恢复基线原终结标点；否则按语种补 `.` 或 `。`。
 */
export function completeSegmentTerminalPunctuation(
  seg: Pick<WorkingSegment, "text" | "textLanguage" | "detectedLanguage">,
  base?: Pick<CommittedSegmentBaseline, "text"> | null,
): string {
  const parts = splitSegmentTerminalCapsule(seg.text);
  if (parts.stem.length === 0 || parts.terminal.length > 0) {
    return seg.text;
  }
  if (base) {
    const baseParts = splitSegmentTerminalCapsule(base.text);
    if (
      baseParts.terminal.length > 0 &&
      parts.stem === baseParts.stem &&
      parts.closerSuffix === baseParts.closerSuffix
    ) {
      return `${parts.stem}${baseParts.terminal}${parts.closerSuffix}`;
    }
  }
  const effectiveLang = seg.textLanguage !== "auto" ? seg.textLanguage : seg.detectedLanguage;
  const fallbackTerminal = effectiveLang === "en" ? "." : "。";
  return `${parts.stem}${fallbackTerminal}${parts.closerSuffix}`;
}

export function deriveEditorDiff(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
): DerivedEditorDiff {
  const syncStateByUid: Record<string, SegmentSyncState> = {};
  const dirtySegmentUids = new Set<string>();
  const dirtyEdgeKeys = new Set<string>();
  const edgeDirtyByKey: Record<string, boolean> = {};
  const pendingRenderUids = new Set<string>();

  if (!baseline) {
    return {
      syncStateByUid,
      dirtySegmentUids,
      dirtyEdgeKeys,
      edgeDirtyByKey,
      deletedServerIds: [],
      hasPendingTextChanges: false,
      orderDirty: false,
      hasPendingParamChanges: false,
      hasPendingEdgeChanges: false,
      hasPendingDefaultChanges: false,
      hasPendingChanges: false,
      pendingRenderUids,
      pendingRenderCount: 0,
      draftSignature: "empty",
    };
  }

  const defaultBaseProfile = baseline.defaultRenderProfileId
    ? baseline.renderProfilesById[baseline.defaultRenderProfileId] ?? null
    : null;
  const defaultBaseBinding = baseline.defaultVoiceBindingId
    ? baseline.voiceBindingsById[baseline.defaultVoiceBindingId] ?? null
    : null;

  const effectiveDefaultProfilePatch = pruneProfilePatchAgainstEffective(
    working.projectDefaults.renderProfilePatch,
    defaultBaseProfile,
  );
  const effectiveDefaultBindingPatch = pruneBindingPatchAgainstEffective(
    working.projectDefaults.voiceBindingPatch,
    defaultBaseBinding,
  );
  const defaultPauseChanged = !numbersEqual(
    working.projectDefaults.defaultPauseDurationSeconds,
    baseline.defaultPauseDurationSeconds,
  );
  const hasPendingDefaultChanges = Boolean(
    effectiveDefaultProfilePatch ||
      effectiveDefaultBindingPatch ||
      working.projectDefaults.applyDefaultToAll ||
      defaultPauseChanged,
  );

  const survivingServerIds = new Set<string>();
  let hasTextOrStructureChange = false;
  let hasParamChange = false;

  for (const seg of working.segments) {
    if (!seg.serverId || !baseline.segmentsByServerId[seg.serverId]) {
      syncStateByUid[seg.uid] = "new";
      dirtySegmentUids.add(seg.uid);
      pendingRenderUids.add(seg.uid);
      hasTextOrStructureChange = true;
      continue;
    }

    survivingServerIds.add(seg.serverId);
    const base = baseline.segmentsByServerId[seg.serverId];
    const textChanged =
      seg.textLanguage !== base.textLanguage ||
      (seg.text !== base.text && !isTerminalOnlyDeletion(seg.text, base.text));

    const effProfile = resolveEffectiveProfileForBaselineSegment(baseline, base);
    const effBinding = resolveEffectiveBindingForBaselineSegment(baseline, base);
    const prunedProfilePatch = pruneProfilePatchAgainstEffective(seg.renderProfileOverride, effProfile);
    const prunedBindingPatch = pruneBindingPatchAgainstEffective(seg.bindingOverride, effBinding);
    const clearProfileDirty =
      seg.clearRenderProfileOverride && hasSegmentOwnProfileOverride(baseline, base);
    const clearBindingDirty =
      seg.clearBindingOverride && hasSegmentOwnBindingOverride(baseline, base);

    const segParamChanged = Boolean(
      prunedProfilePatch || prunedBindingPatch || clearProfileDirty || clearBindingDirty,
    );

    if (textChanged) {
      hasTextOrStructureChange = true;
    }
    if (segParamChanged) {
      hasParamChange = true;
    }

    if (textChanged || segParamChanged) {
      syncStateByUid[seg.uid] = "modified";
      dirtySegmentUids.add(seg.uid);
      pendingRenderUids.add(seg.uid);
    } else {
      syncStateByUid[seg.uid] = "synced";
    }

    // 非 ready / 缺资产，或受项目默认参数/绑定变化影响
    const needsRenderByAudio = base.audioState !== "ready" || !base.renderAssetId;
    const affectedByDefaultProfile =
      Boolean(effectiveDefaultProfilePatch) &&
      (working.projectDefaults.applyDefaultToAll || !hasSegmentOwnProfileOverride(baseline, base));
    const affectedByDefaultBinding =
      Boolean(effectiveDefaultBindingPatch) &&
      (working.projectDefaults.applyDefaultToAll || !hasSegmentOwnBindingOverride(baseline, base));

    if (needsRenderByAudio || affectedByDefaultProfile || affectedByDefaultBinding) {
      pendingRenderUids.add(seg.uid);
    }
  }

  const deletedServerIds = baseline.orderedServerIds.filter((id) => !survivingServerIds.has(id));
  if (deletedServerIds.length > 0) {
    hasTextOrStructureChange = true;
  }

  // orderDirty：仅比较存活正式段的相对顺序
  const baselineSurvivingOrder = baseline.orderedServerIds.filter((id) => survivingServerIds.has(id));
  const workingSurvivingOrder = working.segments
    .map((s) => s.serverId)
    .filter((id): id is string => Boolean(id && survivingServerIds.has(id)));
  const orderDirty =
    baselineSurvivingOrder.length === workingSurvivingOrder.length &&
    baselineSurvivingOrder.some((id, idx) => id !== workingSurvivingOrder[idx]);

  const segByUid = new Map(working.segments.map((s) => [s.uid, s]));
  for (const edge of working.edges) {
    const key = edgePairKey(edge.leftUid, edge.rightUid);
    const left = segByUid.get(edge.leftUid);
    const right = segByUid.get(edge.rightUid);
    const baseEdge =
      left?.serverId && right?.serverId
        ? baseline.edgesByPairKey[edgePairKey(left.serverId, right.serverId)]
        : undefined;
    const isDirty = baseEdge
      ? !numbersEqual(edge.pauseDurationSeconds, baseEdge.pauseDurationSeconds) ||
        edge.boundaryStrategy !== baseEdge.boundaryStrategy
      : !numbersEqual(edge.pauseDurationSeconds, working.projectDefaults.defaultPauseDurationSeconds) ||
        edge.boundaryStrategy !== "crossfade";
    edgeDirtyByKey[key] = isDirty;
    if (isDirty) {
      dirtyEdgeKeys.add(key);
    }
  }

  const hasPendingEdgeChanges = dirtyEdgeKeys.size > 0;
  const hasPendingChanges =
    hasTextOrStructureChange ||
    orderDirty ||
    hasParamChange ||
    hasPendingEdgeChanges ||
    hasPendingDefaultChanges;

  const draftSignature = stableJson({
    doc: baseline.documentId,
    ver: baseline.documentVersion,
    segs: working.segments.map((s) => [
      s.uid,
      s.serverId,
      s.text,
      s.textLanguage,
      s.bindingOverride,
      s.renderProfileOverride,
      s.clearBindingOverride,
      s.clearRenderProfileOverride,
    ]),
    edges: working.edges.map((e) => [
      e.leftUid,
      e.rightUid,
      Math.round(e.pauseDurationSeconds * 1000) / 1000,
      e.boundaryStrategy,
    ]),
    defaults: working.projectDefaults,
  });

  return {
    syncStateByUid,
    dirtySegmentUids,
    dirtyEdgeKeys,
    edgeDirtyByKey,
    deletedServerIds,
    hasPendingTextChanges: hasTextOrStructureChange,
    orderDirty,
    hasPendingParamChanges: hasParamChange,
    hasPendingEdgeChanges,
    hasPendingDefaultChanges,
    hasPendingChanges,
    pendingRenderUids,
    pendingRenderCount: pendingRenderUids.size,
    draftSignature,
  };
}

/**
 * 停顿自动提交 5 条准入检查（2.6 节）。
 */
export function findEligibleAutoSyncEdge(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  diff: DerivedEditorDiff,
): { edge: WorkingEdge; baseEdge: CommittedEdgeBaseline; edgeKey: string } | null {
  if (!baseline) return null;
  // 1. 唯一单脏边
  if (diff.dirtyEdgeKeys.size !== 1) return null;
  // 4. 无任何非边差值
  if (
    diff.hasPendingTextChanges ||
    diff.orderDirty ||
    diff.hasPendingParamChanges ||
    diff.hasPendingDefaultChanges
  ) {
    return null;
  }
  // 5. baseline 所有段 ready 且有资产
  for (const serverId of baseline.orderedServerIds) {
    const seg = baseline.segmentsByServerId[serverId];
    if (!seg || seg.audioState !== "ready" || !seg.renderAssetId) {
      return null;
    }
  }
  const [onlyKey] = Array.from(diff.dirtyEdgeKeys);
  const edge = working.edges.find((e) => edgePairKey(e.leftUid, e.rightUid) === onlyKey);
  if (!edge) return null;

  const segByUid = new Map(working.segments.map((s) => [s.uid, s]));
  const left = segByUid.get(edge.leftUid);
  const right = segByUid.get(edge.rightUid);
  // 3. 两端为正式 ID 且该相邻对存在于 baseline
  if (!left?.serverId || !right?.serverId) return null;
  const baseEdge = baseline.edgesByPairKey[edgePairKey(left.serverId, right.serverId)];
  if (!baseEdge) return null;
  // 2. 确有有效差值
  if (
    numbersEqual(edge.pauseDurationSeconds, baseEdge.pauseDurationSeconds) &&
    edge.boundaryStrategy === baseEdge.boundaryStrategy
  ) {
    return null;
  }
  return { edge, baseEdge, edgeKey: onlyKey };
}

export function sanitizeSelection(working: WorkingDraft, selection: SelectionState): SelectionState {
  if (selection.kind === "global") return selection;
  if (selection.kind === "edge") {
    const exists = working.edges.some((e) => edgePairKey(e.leftUid, e.rightUid) === selection.edgeKey);
    return exists ? selection : { kind: "global" };
  }
  const validUidSet = new Set(working.segments.map((s) => s.uid));
  const validUids = selection.uids.filter((uid) => validUidSet.has(uid));
  if (validUids.length === 0) {
    return { kind: "global" };
  }
  const primaryUid = validUidSet.has(selection.primaryUid)
    ? selection.primaryUid
    : validUids[validUids.length - 1];
  return { kind: "segments", uids: validUids, primaryUid };
}

// ---------- 局部编辑纯函数 ----------

export function updateSegmentText(
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  uid: string,
  nextText: string,
): LocalMutationResult {
  const index = working.segments.findIndex((s) => s.uid === uid);
  if (index === -1 || working.segments[index].text === nextText) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const next = cloneWorkingDraft(working);
  next.segments[index].text = nextText;
  return {
    nextWorking: next,
    nextSelection: selection,
    nextEditingUid: editingUid,
    historyLabel: "编辑段文本",
    changed: true,
  };
}

export function updateMultipleSegmentsText(
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  updates: Array<{ uid: string; text: string }>,
  historyLabel = "编辑组合文本",
): LocalMutationResult {
  if (updates.length === 0) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const byUid = new Map<string, string>();
  for (const item of updates) {
    byUid.set(item.uid, item.text);
  }
  let changed = false;
  for (const seg of working.segments) {
    const nextText = byUid.get(seg.uid);
    if (nextText !== undefined && nextText !== seg.text) {
      changed = true;
      break;
    }
  }
  if (!changed) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const next = cloneWorkingDraft(working);
  for (const seg of next.segments) {
    const nextText = byUid.get(seg.uid);
    if (nextText !== undefined) {
      seg.text = nextText;
    }
  }
  return {
    nextWorking: next,
    nextSelection: selection,
    nextEditingUid: editingUid,
    historyLabel,
    changed: true,
  };
}

export function insertSegmentAfter(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  _selection: SelectionState,
  afterUid: string | null,
  text = "",
  textLanguage?: string,
): LocalMutationResult & { createdUid: string } {
  const next = cloneWorkingDraft(working);
  const anchorIndex = afterUid ? next.segments.findIndex((s) => s.uid === afterUid) : -1;
  const insertAt = anchorIndex === -1 ? (afterUid === null ? 0 : next.segments.length) : anchorIndex + 1;
  const templateSeg = anchorIndex >= 0 ? next.segments[anchorIndex] : next.segments[0];
  const createdUid = createSegmentUid();
  const newSeg: WorkingSegment = {
    uid: createdUid,
    serverId: null,
    text,
    textLanguage: textLanguage ?? templateSeg?.textLanguage ?? "auto",
    detectedLanguage: null,
    inferenceExclusionReason: null,
    audioState: "pending",
    renderAssetId: null,
    renderVersion: 0,
    segmentRevision: 0,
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
  next.segments.splice(insertAt, 0, newSeg);
  next.edges = rebuildEdgesForSegments(
    next.segments,
    next.edges,
    baseline,
    next.projectDefaults.defaultPauseDurationSeconds,
  );
  return {
    createdUid,
    nextWorking: next,
    nextSelection: { kind: "segments", uids: [createdUid], primaryUid: createdUid },
    nextEditingUid: createdUid,
    historyLabel: "新增分段",
    changed: true,
  };
}

export function deleteSegments(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  targetUids: string[],
): LocalMutationResult {
  const targetSet = new Set(targetUids);
  if (targetSet.size === 0) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const remaining = working.segments.filter((s) => !targetSet.has(s.uid));
  // 至少保留一段
  if (remaining.length === 0 || remaining.length === working.segments.length) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const firstDeletedIdx = working.segments.findIndex((s) => targetSet.has(s.uid));
  const next = cloneWorkingDraft(working);
  next.segments = next.segments.filter((s) => !targetSet.has(s.uid));
  next.edges = rebuildEdgesForSegments(
    next.segments,
    next.edges,
    baseline,
    next.projectDefaults.defaultPauseDurationSeconds,
  );
  const fallbackIdx = Math.min(Math.max(0, firstDeletedIdx), next.segments.length - 1);
  const fallbackUid = next.segments[fallbackIdx].uid;
  const nextSelection: SelectionState = {
    kind: "segments",
    uids: [fallbackUid],
    primaryUid: fallbackUid,
  };
  const nextEditingUid = editingUid && targetSet.has(editingUid) ? null : editingUid;
  return {
    nextWorking: next,
    nextSelection,
    nextEditingUid,
    historyLabel: targetSet.size > 1 ? `删除 ${targetSet.size} 个分段` : "删除分段",
    changed: true,
  };
}

export function splitSegmentAt(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  selection: SelectionState,
  uid: string,
  splitOffset: number,
): LocalMutationResult & { createdUid: string | null } {
  const index = working.segments.findIndex((s) => s.uid === uid);
  if (index === -1) {
    return { createdUid: null, nextWorking: working, nextSelection: selection, nextEditingUid: null, historyLabel: "", changed: false };
  }
  const seg = working.segments[index];
  if (splitOffset <= 0 || splitOffset >= seg.text.length) {
    return { createdUid: null, nextWorking: working, nextSelection: selection, nextEditingUid: null, historyLabel: "", changed: false };
  }
  const leftText = seg.text.slice(0, splitOffset);
  const rightText = seg.text.slice(splitOffset);
  const next = cloneWorkingDraft(working);
  next.segments[index].text = leftText;
  const createdUid = createSegmentUid();
  const rightSeg: WorkingSegment = {
    ...next.segments[index],
    uid: createdUid,
    serverId: null,
    text: rightText,
    audioState: "pending",
    renderAssetId: null,
    renderVersion: 0,
    segmentRevision: 0,
    effectiveDurationSamples: null,
    bindingOverride: next.segments[index].bindingOverride
      ? { ...next.segments[index].bindingOverride }
      : null,
    renderProfileOverride: next.segments[index].renderProfileOverride
      ? { ...next.segments[index].renderProfileOverride }
      : null,
  };
  next.segments.splice(index + 1, 0, rightSeg);
  next.edges = rebuildEdgesForSegments(
    next.segments,
    next.edges,
    baseline,
    next.projectDefaults.defaultPauseDurationSeconds,
  );
  return {
    createdUid,
    nextWorking: next,
    nextSelection: { kind: "segments", uids: [createdUid], primaryUid: createdUid },
    nextEditingUid: createdUid,
    historyLabel: "拆分分段",
    changed: true,
  };
}

export function mergeWithNextSegment(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  selection: SelectionState,
  uid: string,
): LocalMutationResult {
  const index = working.segments.findIndex((s) => s.uid === uid);
  if (index === -1 || index >= working.segments.length - 1) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: null, historyLabel: "", changed: false };
  }
  const next = cloneWorkingDraft(working);
  const left = next.segments[index];
  const right = next.segments[index + 1];
  left.text = `${left.text}${right.text}`;
  next.segments.splice(index + 1, 1);
  next.edges = rebuildEdgesForSegments(
    next.segments,
    next.edges,
    baseline,
    next.projectDefaults.defaultPauseDurationSeconds,
  );
  return {
    nextWorking: next,
    nextSelection: { kind: "segments", uids: [left.uid], primaryUid: left.uid },
    nextEditingUid: left.uid,
    historyLabel: "合并分段",
    changed: true,
  };
}

export function reorderSegments(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  orderedUids: string[],
): LocalMutationResult {
  if (orderedUids.length !== working.segments.length) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const byUid = new Map(working.segments.map((s) => [s.uid, s]));
  const reordered: WorkingSegment[] = [];
  for (const uid of orderedUids) {
    const seg = byUid.get(uid);
    if (!seg) {
      return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
    }
    reordered.push(seg);
  }
  const unchanged = reordered.every((seg, idx) => seg.uid === working.segments[idx].uid);
  if (unchanged) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const next = cloneWorkingDraft(working);
  next.segments = reordered.map((s) => next.segments.find((c) => c.uid === s.uid)!);
  next.edges = rebuildEdgesForSegments(
    next.segments,
    next.edges,
    baseline,
    next.projectDefaults.defaultPauseDurationSeconds,
  );
  return {
    nextWorking: next,
    nextSelection: sanitizeSelection(next, selection),
    nextEditingUid: editingUid,
    historyLabel: "重排分段顺序",
    changed: true,
  };
}

export interface SegmentConfigPatchInput {
  renderProfilePatch?: RenderProfilePatch | null;
  voiceBindingPatch?: VoiceBindingPatch | null;
  textLanguage?: string;
  clearRenderProfileOverride?: boolean;
  clearBindingOverride?: boolean;
}

export function patchSegmentsConfig(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  targetUids: string[],
  patch: SegmentConfigPatchInput,
  historyLabel = "调整段参数",
): LocalMutationResult {
  const targetSet = new Set(targetUids);
  if (targetSet.size === 0) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const next = cloneWorkingDraft(working);
  let changed = false;

  for (const seg of next.segments) {
    if (!targetSet.has(seg.uid)) continue;
    const segBase = seg.serverId && baseline ? baseline.segmentsByServerId[seg.serverId] : undefined;
    const effProfile = baseline ? resolveEffectiveProfileForBaselineSegment(baseline, segBase) : null;
    const effBinding = baseline ? resolveEffectiveBindingForBaselineSegment(baseline, segBase) : null;

    if (patch.textLanguage !== undefined && seg.textLanguage !== patch.textLanguage) {
      seg.textLanguage = patch.textLanguage;
      changed = true;
    }

    if (patch.clearRenderProfileOverride) {
      if (seg.renderProfileOverride !== null || !seg.clearRenderProfileOverride) {
        seg.renderProfileOverride = null;
        seg.clearRenderProfileOverride = true;
        changed = true;
      }
    } else if (patch.renderProfilePatch) {
      const merged: RenderProfilePatch = {
        ...(seg.renderProfileOverride ?? {}),
        ...patch.renderProfilePatch,
      };
      const pruned = pruneProfilePatchAgainstEffective(merged, effProfile);
      if (stableJson(pruned) !== stableJson(seg.renderProfileOverride) || seg.clearRenderProfileOverride) {
        seg.renderProfileOverride = pruned;
        seg.clearRenderProfileOverride = false;
        changed = true;
      }
    }

    if (patch.clearBindingOverride) {
      if (seg.bindingOverride !== null || !seg.clearBindingOverride) {
        seg.bindingOverride = null;
        seg.clearBindingOverride = true;
        changed = true;
      }
    } else if (patch.voiceBindingPatch) {
      const merged: VoiceBindingPatch = {
        ...(seg.bindingOverride ?? {}),
        ...patch.voiceBindingPatch,
      };
      const pruned = pruneBindingPatchAgainstEffective(merged, effBinding);
      if (stableJson(pruned) !== stableJson(seg.bindingOverride) || seg.clearBindingOverride) {
        seg.bindingOverride = pruned;
        seg.clearBindingOverride = false;
        changed = true;
      }
    }
  }

  return {
    nextWorking: changed ? next : working,
    nextSelection: selection,
    nextEditingUid: editingUid,
    historyLabel,
    changed,
  };
}

export function patchProjectDefaults(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  patch: {
    renderProfilePatch?: RenderProfilePatch;
    voiceBindingPatch?: VoiceBindingPatch;
    applyDefaultToAll?: boolean;
    defaultPauseDurationSeconds?: number;
  },
  historyLabel = "调整全局默认参数",
): LocalMutationResult {
  const next = cloneWorkingDraft(working);
  const defaultBaseProfile =
    baseline?.defaultRenderProfileId ? baseline.renderProfilesById[baseline.defaultRenderProfileId] ?? null : null;
  const defaultBaseBinding =
    baseline?.defaultVoiceBindingId ? baseline.voiceBindingsById[baseline.defaultVoiceBindingId] ?? null : null;

  let changed = false;
  if (patch.renderProfilePatch) {
    const merged = { ...next.projectDefaults.renderProfilePatch, ...patch.renderProfilePatch };
    const pruned = pruneProfilePatchAgainstEffective(merged, defaultBaseProfile) ?? {};
    if (stableJson(pruned) !== stableJson(next.projectDefaults.renderProfilePatch)) {
      next.projectDefaults.renderProfilePatch = pruned;
      changed = true;
    }
  }
  if (patch.voiceBindingPatch) {
    const merged = { ...next.projectDefaults.voiceBindingPatch, ...patch.voiceBindingPatch };
    const pruned = pruneBindingPatchAgainstEffective(merged, defaultBaseBinding) ?? {};
    if (stableJson(pruned) !== stableJson(next.projectDefaults.voiceBindingPatch)) {
      next.projectDefaults.voiceBindingPatch = pruned;
      changed = true;
    }
  }
  if (patch.applyDefaultToAll !== undefined && next.projectDefaults.applyDefaultToAll !== patch.applyDefaultToAll) {
    next.projectDefaults.applyDefaultToAll = patch.applyDefaultToAll;
    changed = true;
  }
  if (
    patch.defaultPauseDurationSeconds !== undefined &&
    !numbersEqual(next.projectDefaults.defaultPauseDurationSeconds, patch.defaultPauseDurationSeconds)
  ) {
    next.projectDefaults.defaultPauseDurationSeconds = patch.defaultPauseDurationSeconds;
    changed = true;
  }

  return {
    nextWorking: changed ? next : working,
    nextSelection: selection,
    nextEditingUid: editingUid,
    historyLabel,
    changed,
  };
}

export function countCustomizedSegments(
  working: WorkingDraft,
  baseline: CommittedBaseline | null = null,
): number {
  let count = 0;
  for (const seg of working.segments) {
    const base =
      seg.serverId && baseline ? baseline.segmentsByServerId[seg.serverId] ?? seg : seg;
    const hasLocalBinding = Boolean(
      seg.bindingOverride && Object.keys(seg.bindingOverride).length > 0,
    );
    const hasLocalProfile = Boolean(
      seg.renderProfileOverride && Object.keys(seg.renderProfileOverride).length > 0,
    );
    const hasCommittedBinding = Boolean(
      baseline && !seg.clearBindingOverride && hasSegmentOwnBindingOverride(baseline, base),
    );
    const hasCommittedProfile = Boolean(
      baseline && !seg.clearRenderProfileOverride && hasSegmentOwnProfileOverride(baseline, base),
    );
    if (hasLocalBinding || hasLocalProfile || hasCommittedBinding || hasCommittedProfile) {
      count += 1;
    }
  }
  return count;
}

export function applyDefaultsToAllSegments(
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  historyLabel = "将项目默认配置应用到全部段",
): LocalMutationResult {
  const next = cloneWorkingDraft(working);
  let changed = false;

  if (!next.projectDefaults.applyDefaultToAll) {
    next.projectDefaults.applyDefaultToAll = true;
    changed = true;
  }

  for (const seg of next.segments) {
    if (seg.bindingOverride !== null || !seg.clearBindingOverride) {
      seg.bindingOverride = null;
      seg.clearBindingOverride = true;
      changed = true;
    }
    if (seg.renderProfileOverride !== null || !seg.clearRenderProfileOverride) {
      seg.renderProfileOverride = null;
      seg.clearRenderProfileOverride = true;
      changed = true;
    }
  }

  return {
    nextWorking: changed ? next : working,
    nextSelection: selection,
    nextEditingUid: editingUid,
    historyLabel,
    changed,
  };
}

export function patchEdge(
  working: WorkingDraft,
  selection: SelectionState,
  editingUid: string | null,
  edgeKey: string,
  patch: { pauseDurationSeconds?: number; boundaryStrategy?: string },
  historyLabel = "调整段间停顿",
): LocalMutationResult {
  const idx = working.edges.findIndex((e) => edgePairKey(e.leftUid, e.rightUid) === edgeKey);
  if (idx === -1) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const current = working.edges[idx];
  const nextPause =
    patch.pauseDurationSeconds !== undefined ? patch.pauseDurationSeconds : current.pauseDurationSeconds;
  const nextStrategy =
    patch.boundaryStrategy !== undefined ? patch.boundaryStrategy : current.boundaryStrategy;
  if (numbersEqual(nextPause, current.pauseDurationSeconds) && nextStrategy === current.boundaryStrategy) {
    return { nextWorking: working, nextSelection: selection, nextEditingUid: editingUid, historyLabel: "", changed: false };
  }
  const next = cloneWorkingDraft(working);
  next.edges[idx].pauseDurationSeconds = nextPause;
  next.edges[idx].boundaryStrategy = nextStrategy;
  return {
    nextWorking: next,
    nextSelection: selection,
    nextEditingUid: editingUid,
    historyLabel,
    changed: true,
  };
}

// ---------- Layer 1 本地历史纯函数 ----------

export function pushHistoryCheckpoint(
  doc: WorkspaceDocState,
  beforeWorking: WorkingDraft,
  nextWorking: WorkingDraft,
  label: string,
): WorkspaceDocState {
  const nextUndo = [...doc.undoStack, { label, working: cloneWorkingDraft(beforeWorking) }];
  if (nextUndo.length > LAYER1_MAX_HISTORY_DEPTH) {
    nextUndo.splice(0, nextUndo.length - LAYER1_MAX_HISTORY_DEPTH);
  }
  return {
    ...doc,
    working: nextWorking,
    undoStack: nextUndo,
    redoStack: [],
  };
}

export function undoLocalHistory(doc: WorkspaceDocState): WorkspaceDocState | null {
  if (doc.undoStack.length === 0) return null;
  const entry = doc.undoStack[doc.undoStack.length - 1];
  return {
    ...doc,
    working: cloneWorkingDraft(entry.working),
    undoStack: doc.undoStack.slice(0, -1),
    redoStack: [...doc.redoStack, { label: entry.label, working: cloneWorkingDraft(doc.working) }],
  };
}

export function redoLocalHistory(doc: WorkspaceDocState): WorkspaceDocState | null {
  if (doc.redoStack.length === 0) return null;
  const entry = doc.redoStack[doc.redoStack.length - 1];
  return {
    ...doc,
    working: cloneWorkingDraft(entry.working),
    undoStack: [...doc.undoStack, { label: entry.label, working: cloneWorkingDraft(doc.working) }],
    redoStack: doc.redoStack.slice(0, -1),
  };
}

export function clearLocalHistory(doc: WorkspaceDocState): WorkspaceDocState {
  if (doc.undoStack.length === 0 && doc.redoStack.length === 0) return doc;
  return { ...doc, undoStack: [], redoStack: [] };
}

// ---------- 请求构造 ----------

export function buildApplyChangesRequest(
  baseline: CommittedBaseline,
  working: WorkingDraft,
  diff: DerivedEditorDiff,
  options: {
    triggerRender?: boolean;
    targetSegmentIds?: string[] | null;
    historyLabel?: string | null;
  } = {},
): ApplyChangesRequest {
  const segmentOps: ApplySegmentOp[] = [];

  for (const deletedId of diff.deletedServerIds) {
    segmentOps.push({ op: "delete", segment_id: deletedId });
  }

  for (let i = 0; i < working.segments.length; i += 1) {
    const seg = working.segments[i];
    const syncState = diff.syncStateByUid[seg.uid];
    if (syncState === "new") {
      const prevSeg = i > 0 ? working.segments[i - 1] : null;
      const afterId = prevSeg ? prevSeg.serverId ?? prevSeg.uid : null;
      segmentOps.push({
        op: "insert",
        local_id: seg.uid,
        after_id: afterId,
        text: seg.text,
        text_language: seg.textLanguage,
        binding: normalizeNullablePatch(seg.bindingOverride),
        render_profile: normalizeNullablePatch(seg.renderProfileOverride),
      });
    } else if (syncState === "modified" && seg.serverId) {
      const base = baseline.segmentsByServerId[seg.serverId];
      const effBinding = resolveEffectiveBindingForBaselineSegment(baseline, base);
      const bindingToSend = seg.bindingOverride
        ? pruneBindingPatchAgainstEffective(seg.bindingOverride, effBinding)
        : null;
      segmentOps.push({
        op: "update",
        segment_id: seg.serverId,
        ...(seg.text !== base?.text ? { text: seg.text } : {}),
        ...(seg.textLanguage !== base?.textLanguage ? { text_language: seg.textLanguage } : {}),
        ...(bindingToSend ? { binding: bindingToSend } : {}),
        ...(seg.renderProfileOverride ? { render_profile: seg.renderProfileOverride } : {}),
        ...(seg.clearBindingOverride ? { clear_binding_override: true } : {}),
        ...(seg.clearRenderProfileOverride ? { clear_render_profile_override: true } : {}),
      });
    }
  }

  const orderedIds =
    diff.orderDirty || working.segments.some((s) => !s.serverId)
      ? working.segments.map((s) => s.serverId ?? s.uid)
      : null;

  const segByUid = new Map(working.segments.map((s) => [s.uid, s]));
  const edgePatches: ApplyEdgePatch[] = [];
  for (const edge of working.edges) {
    const key = edgePairKey(edge.leftUid, edge.rightUid);
    if (!diff.edgeDirtyByKey[key]) continue;
    const left = segByUid.get(edge.leftUid);
    const right = segByUid.get(edge.rightUid);
    if (!left || !right) continue;
    edgePatches.push({
      left_id: left.serverId ?? left.uid,
      right_id: right.serverId ?? right.uid,
      pause_duration_seconds: edge.pauseDurationSeconds,
      boundary_strategy: edge.boundaryStrategy,
    });
  }

  const defaultBaseBinding = baseline.defaultVoiceBindingId
    ? baseline.voiceBindingsById[baseline.defaultVoiceBindingId] ?? null
    : null;
  const effectiveDefaultBinding = pruneBindingPatchAgainstEffective(
    working.projectDefaults.voiceBindingPatch,
    defaultBaseBinding,
  );
  const hasDefaultProfile = Object.keys(working.projectDefaults.renderProfilePatch).length > 0;
  const hasDefaultBinding = Boolean(effectiveDefaultBinding && Object.keys(effectiveDefaultBinding).length > 0);
  const defaultConfigPatch =
    hasDefaultProfile || hasDefaultBinding
      ? {
          ...(hasDefaultProfile ? { render_profile: working.projectDefaults.renderProfilePatch } : {}),
          ...(hasDefaultBinding && effectiveDefaultBinding ? { voice_binding: effectiveDefaultBinding } : {}),
        }
      : null;

  return {
    document_id: baseline.documentId,
    base_document_version: baseline.documentVersion,
    default_config_patch: defaultConfigPatch,
    apply_default_to_all: working.projectDefaults.applyDefaultToAll,
    segment_ops: segmentOps,
    ordered_ids: orderedIds,
    edge_patches: edgePatches,
    trigger_render: options.triggerRender ?? true,
    target_segment_ids: options.targetSegmentIds ?? null,
    history_label: options.historyLabel ?? null,
  };
}

// ---------- v4 / v2 草稿往返转换 ----------

export function exportWorkspaceDraftDiff(
  baseline: CommittedBaseline,
  working: WorkingDraft,
  diff: DerivedEditorDiff,
): WorkspaceDraftDiff {
  return {
    baseDocumentVersion: baseline.documentVersion,
    deletedServerIds: [...diff.deletedServerIds],
    segments: working.segments.map((seg) => ({
      localId: seg.uid,
      serverId: seg.serverId,
      text: seg.text,
      textLanguage: seg.textLanguage,
      syncState: diff.syncStateByUid[seg.uid] ?? "synced",
      bindingOverride: seg.bindingOverride ? { ...seg.bindingOverride } : null,
      renderProfileOverride: seg.renderProfileOverride ? { ...seg.renderProfileOverride } : null,
      clearBindingOverride: seg.clearBindingOverride,
      clearRenderProfileOverride: seg.clearRenderProfileOverride,
    })),
    edgePatches: working.edges
      .filter((edge) => diff.edgeDirtyByKey[edgePairKey(edge.leftUid, edge.rightUid)])
      .map((edge) => ({
        leftLocalId: edge.leftUid,
        rightLocalId: edge.rightUid,
        pauseDurationSeconds: edge.pauseDurationSeconds,
        boundaryStrategy: edge.boundaryStrategy,
      })),
    projectDefaults: {
      renderProfilePatch: { ...working.projectDefaults.renderProfilePatch },
      voiceBindingPatch: { ...working.projectDefaults.voiceBindingPatch },
      applyDefaultToAll: working.projectDefaults.applyDefaultToAll,
      dirty: diff.hasPendingDefaultChanges,
      defaultPauseDurationSeconds: working.projectDefaults.defaultPauseDurationSeconds,
    },
  };
}

export function applyWorkspaceDraftDiff(
  baseline: CommittedBaseline,
  draftDiff: WorkspaceDraftDiff,
): WorkingDraft | null {
  if (draftDiff.baseDocumentVersion !== baseline.documentVersion) {
    return null;
  }
  if (!Array.isArray(draftDiff.segments) || draftDiff.segments.length === 0) {
    return null;
  }

  const segments: WorkingSegment[] = [];
  for (const item of draftDiff.segments) {
    if (item.serverId) {
      const base = baseline.segmentsByServerId[item.serverId];
      if (!base) {
        return null;
      }
      segments.push({
        uid: item.localId || item.serverId,
        serverId: item.serverId,
        text: item.text,
        textLanguage: item.textLanguage || base.textLanguage,
        detectedLanguage: base.detectedLanguage,
        inferenceExclusionReason: base.inferenceExclusionReason,
        audioState: base.audioState,
        renderAssetId: base.renderAssetId,
        renderVersion: base.renderVersion,
        segmentRevision: base.segmentRevision,
        effectiveDurationSamples: base.effectiveDurationSamples,
        groupId: base.groupId,
        renderProfileId: base.renderProfileId,
        voiceBindingId: base.voiceBindingId,
        bindingOverride: normalizeNullablePatch(item.bindingOverride),
        renderProfileOverride: normalizeNullablePatch(item.renderProfileOverride),
        clearBindingOverride: Boolean(item.clearBindingOverride),
        clearRenderProfileOverride: Boolean(item.clearRenderProfileOverride),
        frozenSnapshotStatus: base.frozenSnapshotStatus,
        lastError: null,
      });
    } else {
      segments.push({
        uid: item.localId || createSegmentUid(),
        serverId: null,
        text: item.text,
        textLanguage: item.textLanguage || "auto",
        detectedLanguage: null,
        inferenceExclusionReason: null,
        audioState: "pending",
        renderAssetId: null,
        renderVersion: 0,
        segmentRevision: 0,
        effectiveDurationSamples: null,
        groupId: null,
        renderProfileId: null,
        voiceBindingId: null,
        bindingOverride: normalizeNullablePatch(item.bindingOverride),
        renderProfileOverride: normalizeNullablePatch(item.renderProfileOverride),
        clearBindingOverride: Boolean(item.clearBindingOverride),
        clearRenderProfileOverride: Boolean(item.clearRenderProfileOverride),
        frozenSnapshotStatus: "none",
        lastError: null,
      });
    }
  }

  const defaultPause =
    typeof draftDiff.projectDefaults?.defaultPauseDurationSeconds === "number"
      ? draftDiff.projectDefaults.defaultPauseDurationSeconds
      : baseline.defaultPauseDurationSeconds;

  const edges = rebuildEdgesForSegments(segments, [], baseline, defaultPause);
  const edgePatchByPair = new Map(
    (draftDiff.edgePatches ?? []).map((p) => [edgePairKey(p.leftLocalId, p.rightLocalId), p]),
  );
  for (const edge of edges) {
    const patch = edgePatchByPair.get(edgePairKey(edge.leftUid, edge.rightUid));
    if (patch) {
      edge.pauseDurationSeconds = patch.pauseDurationSeconds;
      edge.boundaryStrategy = patch.boundaryStrategy;
    }
  }

  return {
    segments,
    edges,
    projectDefaults: {
      renderProfilePatch: { ...(draftDiff.projectDefaults?.renderProfilePatch ?? {}) },
      voiceBindingPatch: { ...(draftDiff.projectDefaults?.voiceBindingPatch ?? {}) },
      applyDefaultToAll: Boolean(draftDiff.projectDefaults?.applyDefaultToAll),
      defaultPauseDurationSeconds: defaultPause,
    },
  };
}

/**
 * 兼容旧工程 Envelope：缺少 segmentDiff 时将合法 parameterPatch / stagedOrder 一次性归一到 working。
 */
export function normalizeLegacyEnvelopeToWorking(
  baseline: CommittedBaseline,
  currentWorking: WorkingDraft,
  parameterPatch: Record<string, unknown>,
  stagedOrder: string[] | null,
): WorkingDraft {
  let next = cloneWorkingDraft(currentWorking);
  if (stagedOrder && stagedOrder.length === next.segments.length) {
    const uidByServer = new Map(next.segments.map((s) => [s.serverId, s.uid]));
    const mappedUids = stagedOrder
      .map((id) => uidByServer.get(id) ?? id)
      .filter((uid) => next.segments.some((s) => s.uid === uid));
    if (mappedUids.length === next.segments.length) {
      const res = reorderSegments(baseline, next, { kind: "global" }, null, mappedUids);
      next = res.nextWorking;
    }
  }
  const renderProfilePatch: RenderProfilePatch = {};
  for (const key of ["speed", "top_k", "top_p", "temperature", "noise_scale"] as const) {
    const val = parameterPatch[key];
    if (typeof val === "number" && Number.isFinite(val)) {
      renderProfilePatch[key] = val;
    }
  }
  if (Object.keys(renderProfilePatch).length > 0) {
    const res = patchProjectDefaults(baseline, next, { kind: "global" }, null, {
      renderProfilePatch,
    });
    next = res.nextWorking;
  }
  return next;
}

function toCatalogBindingPatch(modelId: string, modelRevision: string, preset: ModelPreset): VoiceBindingPatch {
  return {
    model_id: modelId,
    model_revision: modelRevision,
    preset_id: preset.preset_id,
    preset_revision: preset.preset_revision,
    voice_id: modelId,
    model_key: modelId,
  };
}

/**
 * 将本地 working 草稿与最新模型预设目录树对账：
 * 1. 清理尚未推理（未提交）却指向已删除预设的 projectDefaults / bindingOverride；
 * 2. 若某段处于 pending/新建态且其有效预设已失效，回退到同模型可用预设；
 * 3. 已就绪且未改动的旧预设段保持原状，不强行污染。
 */
export function reconcileWorkingPresetsWithCatalog(
  baseline: CommittedBaseline | null,
  working: WorkingDraft,
  catalogTree: CatalogTreeItem[],
): { nextWorking: WorkingDraft; changed: boolean } {
  if (!baseline || catalogTree.length === 0) {
    return { nextWorking: working, changed: false };
  }

  const modelNodeById = new Map<string, CatalogTreeItem>();
  for (const item of catalogTree) {
    modelNodeById.set(item.model.model_id, item);
  }

  const isCatalogModel = (modelId: string | null | undefined): modelId is string =>
    Boolean(modelId && modelId !== "gpt-sovits-v2" && modelNodeById.has(modelId));

  const hasPreset = (modelId: string, presetId: string | null | undefined): boolean => {
    if (!presetId || !isCatalogModel(modelId)) return false;
    return resolvePresetsForModel(catalogTree, modelId).some((p) => p.preset_id === presetId);
  };

  const resolveFallbackPatch = (modelId: string): VoiceBindingPatch | null => {
    const node = modelNodeById.get(modelId);
    if (!node) return null;
    const fallback = pickDefaultPreset(modelId, node.presets);
    if (!fallback) return null;
    return toCatalogBindingPatch(modelId, node.model.model_revision, fallback);
  };

  const next = cloneWorkingDraft(working);
  let changed = false;

  const baseDefaultBinding = baseline.defaultVoiceBindingId
    ? baseline.voiceBindingsById[baseline.defaultVoiceBindingId] ?? null
    : null;

  // 1. 清理 projectDefaults.voiceBindingPatch 中指向已删预设的未提交补丁
  const defaultPatch = next.projectDefaults.voiceBindingPatch;
  if (typeof defaultPatch.preset_id === "string" && defaultPatch.preset_id.length > 0) {
    const targetModelId =
      (typeof defaultPatch.model_id === "string" && defaultPatch.model_id) ||
      baseDefaultBinding?.model_id ||
      baseDefaultBinding?.model_key ||
      "";
    if (isCatalogModel(targetModelId) && !hasPreset(targetModelId, defaultPatch.preset_id)) {
      const baseDefaultPresetId = baseDefaultBinding?.preset_id ?? null;
      const baseDefaultModelId = baseDefaultBinding?.model_id ?? baseDefaultBinding?.model_key ?? "";
      if (isCatalogModel(baseDefaultModelId) && hasPreset(baseDefaultModelId, baseDefaultPresetId)) {
        next.projectDefaults.voiceBindingPatch = {};
      } else {
        next.projectDefaults.voiceBindingPatch = resolveFallbackPatch(targetModelId) ?? {};
      }
      changed = true;
    }
  }

  const effectiveDefaultPatch = pruneBindingPatchAgainstEffective(
    next.projectDefaults.voiceBindingPatch,
    baseDefaultBinding,
  );
  const effectiveDefaultModelId =
    (typeof effectiveDefaultPatch?.model_id === "string" && effectiveDefaultPatch.model_id) ||
    baseDefaultBinding?.model_id ||
    baseDefaultBinding?.model_key ||
    "";
  const effectiveDefaultPresetId =
    (typeof effectiveDefaultPatch?.preset_id === "string" && effectiveDefaultPatch.preset_id) ||
    baseDefaultBinding?.preset_id ||
    "";

  // 2. 清理或修复段级未提交绑定与待推理段
  for (const seg of next.segments) {
    const segBase = seg.serverId ? baseline.segmentsByServerId[seg.serverId] : undefined;
    const effBaseBinding = resolveEffectiveBindingForBaselineSegment(baseline, segBase);

    if (seg.bindingOverride && typeof seg.bindingOverride.preset_id === "string" && seg.bindingOverride.preset_id.length > 0) {
      const overrideModelId =
        (typeof seg.bindingOverride.model_id === "string" && seg.bindingOverride.model_id) ||
        effBaseBinding?.model_id ||
        effBaseBinding?.model_key ||
        "";
      if (isCatalogModel(overrideModelId) && !hasPreset(overrideModelId, seg.bindingOverride.preset_id)) {
        const baseModelId = effBaseBinding?.model_id ?? effBaseBinding?.model_key ?? "";
        const basePresetId = effBaseBinding?.preset_id ?? "";
        if (isCatalogModel(baseModelId) && hasPreset(baseModelId, basePresetId)) {
          seg.bindingOverride = null;
        } else if (seg.audioState === "ready" && seg.renderAssetId && !seg.clearBindingOverride) {
          seg.bindingOverride = null;
        } else {
          seg.bindingOverride = resolveFallbackPatch(overrideModelId);
        }
        changed = true;
      }
    }

    // 必须参与重推理的段（新建/pending/缺音频/待生成）不能残留指向已删预设的继承绑定
    const needsRender = !seg.serverId || seg.audioState !== "ready" || !seg.renderAssetId;
    if (!needsRender) continue;

    const hasExplicitOverride = Boolean(seg.bindingOverride && Object.keys(seg.bindingOverride).length > 0);
    if (hasExplicitOverride) continue;

    const inheritedModelId =
      next.projectDefaults.applyDefaultToAll || !segBase || !hasSegmentOwnBindingOverride(baseline, segBase)
        ? effectiveDefaultModelId
        : (effBaseBinding?.model_id ?? effBaseBinding?.model_key ?? "");
    const inheritedPresetId =
      next.projectDefaults.applyDefaultToAll || !segBase || !hasSegmentOwnBindingOverride(baseline, segBase)
        ? effectiveDefaultPresetId
        : (effBaseBinding?.preset_id ?? "");

    if (isCatalogModel(inheritedModelId) && inheritedPresetId && !hasPreset(inheritedModelId, inheritedPresetId)) {
      const fallback = resolveFallbackPatch(inheritedModelId);
      if (fallback) {
        seg.bindingOverride = fallback;
        seg.clearBindingOverride = false;
        changed = true;
      }
    }
  }

  return {
    nextWorking: changed ? next : working,
    changed,
  };
}
