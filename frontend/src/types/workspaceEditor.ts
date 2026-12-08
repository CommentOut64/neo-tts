import type {
  CheckpointState,
  CheckpointWorkingSnapshotProjection,
  EditableEdge,
  EditableSegment,
  EditHistorySummary,
  EditorOperationReceipt,
  InferenceExclusionReason,
  PlaybackCoverage,
  RenderProfile,
  RenderProfilePatch,
  ResolvedLanguage,
  SegmentGroup,
  VoiceBinding,
  VoiceBindingPatch,
} from "./editSession";

export const LAYER1_MAX_HISTORY_DEPTH = 50;
export const TYPING_HISTORY_DEBOUNCE_MS = 500;
export const AUTOPLAY_SELECT_DELAY_MS = 200;
export const DRAFT_SAVE_DEBOUNCE_MS = 200;
export const EDGE_AUTOSYNC_DEBOUNCE_MS = 300;
export const DEFAULT_PAUSE_DURATION_SECONDS = 0.3;

export type SegmentSyncState = "synced" | "new" | "modified" | "deleted";
export type SegmentAudioState = "ready" | "pending" | "rendering" | "failed";
export type EditorLayoutMode = "list" | "composition";

export interface CommittedSegmentBaseline {
  serverId: string;
  orderKey: number;
  text: string;
  textLanguage: string;
  detectedLanguage: ResolvedLanguage | null;
  inferenceExclusionReason: InferenceExclusionReason | null;
  audioState: SegmentAudioState;
  renderAssetId: string | null;
  renderVersion: number;
  segmentRevision: number;
  effectiveDurationSamples: number | null;
  groupId: string | null;
  renderProfileId: string | null;
  voiceBindingId: string | null;
  frozenSnapshotStatus: string;
  raw: EditableSegment;
}

export interface CommittedEdgeBaseline {
  edgeId: string;
  leftServerId: string;
  rightServerId: string;
  pauseDurationSeconds: number;
  boundaryStrategy: string;
  boundaryStrategyLocked: boolean;
  effectiveBoundaryStrategy: string | null;
  edgeStatus: "pending" | "rendering" | "ready" | "failed";
  raw: EditableEdge;
}

export interface CommittedBaseline {
  stateRevision: number;
  projectId: string | null;
  workspaceId: string | null;
  documentId: string;
  documentVersion: number;
  headSnapshotId: string | null;
  sourceText: string | null;
  defaultRenderProfileId: string | null;
  defaultVoiceBindingId: string | null;
  defaultPauseDurationSeconds: number;
  orderedServerIds: string[];
  segmentsByServerId: Record<string, CommittedSegmentBaseline>;
  edgesByPairKey: Record<string, CommittedEdgeBaseline>;
  groupsById: Record<string, SegmentGroup>;
  renderProfilesById: Record<string, RenderProfile>;
  voiceBindingsById: Record<string, VoiceBinding>;
  backendHistory: EditHistorySummary;
  presetResolutionMap: Record<string, Record<string, unknown>>;
  playbackCoverage: PlaybackCoverage;
}

export interface WorkingSegment {
  uid: string;
  serverId: string | null;
  text: string;
  textLanguage: string;
  detectedLanguage: ResolvedLanguage | null;
  inferenceExclusionReason: InferenceExclusionReason | null;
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

export interface WorkingEdge {
  edgeId: string | null;
  leftUid: string;
  rightUid: string;
  pauseDurationSeconds: number;
  boundaryStrategy: string;
  boundaryStrategyLocked: boolean;
  effectiveBoundaryStrategy: string | null;
  edgeStatus: "pending" | "rendering" | "ready" | "failed";
}

export interface WorkingProjectDefaults {
  renderProfilePatch: RenderProfilePatch;
  voiceBindingPatch: VoiceBindingPatch;
  applyDefaultToAll: boolean;
  defaultPauseDurationSeconds: number;
}

export interface WorkingDraft {
  segments: WorkingSegment[];
  edges: WorkingEdge[];
  projectDefaults: WorkingProjectDefaults;
}

export interface LocalHistoryEntry {
  label: string;
  working: WorkingDraft;
}

export interface WorkspaceDocState {
  baseline: CommittedBaseline | null;
  working: WorkingDraft;
  undoStack: LocalHistoryEntry[];
  redoStack: LocalHistoryEntry[];
}

export type SelectionState =
  | { kind: "global" }
  | { kind: "segments"; uids: string[]; primaryUid: string }
  | { kind: "edge"; edgeKey: string };

export type EditorTxState =
  | "idle"
  | "applying"
  | "edge_syncing"
  | "history_stepping"
  | "random_drawing"
  | "ending_session"
  | "project_switching"
  | "reconciling"
  | "reconcile_needed";

export interface PausedSubmission {
  checkpoint: CheckpointState;
  workingSnapshot: CheckpointWorkingSnapshotProjection;
  idMapping: Record<string, string>;
}

export interface PendingRemoteOperationContext {
  clientRequestId: string;
  action: string;
  fingerprint: string;
  expectedStateRevision: number;
  documentId: string | null;
  baseDocumentVersion: number | null;
  capturedWorking: WorkingDraft | null;
  capturedHandoffText?: string | null;
  capturedEndChoice?: string | null;
  jobId?: string | null;
  idMapping?: Record<string, string>;
  reason: string;
  lastReceipt?: EditorOperationReceipt | null;
}

export interface DerivedEditorDiff {
  syncStateByUid: Record<string, SegmentSyncState>;
  dirtySegmentUids: Set<string>;
  dirtyEdgeKeys: Set<string>;
  edgeDirtyByKey: Record<string, boolean>;
  deletedServerIds: string[];
  hasPendingTextChanges: boolean;
  orderDirty: boolean;
  hasPendingParamChanges: boolean;
  hasPendingEdgeChanges: boolean;
  hasPendingDefaultChanges: boolean;
  hasPendingChanges: boolean;
  pendingRenderUids: Set<string>;
  pendingRenderCount: number;
  draftSignature: string;
}

export interface LocalMutationResult {
  nextWorking: WorkingDraft;
  nextSelection: SelectionState;
  nextEditingUid: string | null;
  historyLabel: string;
  changed: boolean;
}

/**
 * 持久化草稿 DTO：保持与既有 localStorage v4 / 工程 Envelope v2 100% 相同的 JSON 字段形状。
 * 旧 DTO 中的 dirty / syncState 仅用于兼容编解码，读入后一律按基线重算。
 */
export interface WorkspaceDraftProjectDefaultsDto {
  renderProfilePatch: RenderProfilePatch;
  voiceBindingPatch: VoiceBindingPatch;
  applyDefaultToAll: boolean;
  dirty: boolean;
  defaultPauseDurationSeconds: number;
}

export interface WorkspaceDraftDiff {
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
  projectDefaults: WorkspaceDraftProjectDefaultsDto;
}
