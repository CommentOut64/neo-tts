export type RenderJobStatus =
  | 'queued' | 'preparing' | 'rendering' | 'composing' | 'committing'
  | 'pause_requested' | 'paused'
  | 'cancel_requested' | 'cancelled_partial'
  | 'completed' | 'failed'

export interface RenderJobCommitMetadata {
  committed_document_version?: number | null
  committed_timeline_manifest_id?: string | null
  committed_playable_sample_span?: [number, number] | null
  changed_block_asset_ids?: string[]
}

export interface RuntimeErrorPayload {
  schema_version?: number
  code: string
  domain?: string
  phase: string | null
  checkpoint: string | null
  severity?: string
  message: string
  retryable: boolean
  action: string
  request_id?: string | null
  job_id?: string | null
  segment_id?: string | null
  edge_id?: string | null
  http_status?: number | null
  details?: Record<string, string>
}

export type RenderJobPhase =
  | 'queued'
  | 'loading_model'
  | 'preparing_reference'
  | 'rendering'
  | 'rendering_segments'
  | 'composing_audio'
  | 'committing'
  | 'completed'
  | 'paused'
  | 'cancelled'
  | 'failed'

export type RenderJobCurrentStage =
  | 'model'
  | 'reference'
  | 'text_frontend'
  | 'inference'
  | 'compose'
  | 'commit'

export type RenderJobStageStatus =
  | 'pending'
  | 'running'
  | 'completed'
  | 'skipped'
  | 'failed'

export interface RenderJobStageState {
  state: RenderJobStageStatus
  completed: number
  total: number
  progress: number
  current_id?: string | null
  current_checkpoint?: string | null
  message?: string
  cache_state?: string | null
}

export interface RenderJobStages {
  model: RenderJobStageState
  reference: RenderJobStageState
  text_frontend: RenderJobStageState
  inference: RenderJobStageState
  compose: RenderJobStageState
  commit: RenderJobStageState
}

export type RenderJobProgressMode = 'indeterminate' | 'determinate'

export interface EditHistorySummary {
  can_undo: boolean
  can_redo: boolean
  undo_label?: string | null
  redo_label?: string | null
  cursor?: number | null
  depth: number
}

export interface RenderJobSummary extends RenderJobCommitMetadata {
  job_id: string
  status: RenderJobStatus
  phase?: RenderJobPhase
  current_stage?: RenderJobCurrentStage
  stages?: RenderJobStages
  progress_seq?: number
  progress_mode?: RenderJobProgressMode
  progress: number
  message: string
  completed_segments?: number
  total_segments?: number
  document_segment_count?: number
  current_segment_id?: string | null
  current_segment_order_key?: number | null
  current_checkpoint?: string | null
  error_code?: string | null
  runtime_error?: RuntimeErrorPayload | null
}

export interface RenderJob extends RenderJobSummary {
  document_id: string
  cancel_requested?: boolean
  pause_requested?: boolean
  current_segment_index?: number | null
  total_segment_count?: number | null
  current_block_index?: number | null
  total_block_count?: number | null
  result_document_version?: number | null
  checkpoint_id?: string | null
  resume_token?: string | null
  updated_at?: string
}

export interface EditSessionSnapshot {
  session_status: 'empty' | 'initializing' | 'ready' | 'failed'
  document_id: string | null
  document_version: number | null
  source_text?: string | null
  total_segment_count: number
  total_edge_count?: number
  active_job: RenderJobSummary | null
  history?: EditHistorySummary
  preset_resolution_map?: Record<string, Record<string, unknown>>
  default_render_profile_id?: string | null
  default_voice_binding_id?: string | null
  segments: EditableSegment[]
  edges?: EditableEdge[]
}

export interface EditableSegment {
  segment_id: string
  document_id: string
  order_key: number
  previous_segment_id: string | null
  next_segment_id: string | null
  segment_kind: 'speech'
  text?: string
  stem?: string
  text_language: string
  terminal_raw?: string
  terminal_closer_suffix?: string
  terminal_source?: 'original' | 'synthetic'
  detected_language?: ResolvedLanguage | null
  inference_exclusion_reason?: InferenceExclusionReason | null
  render_version: number
  render_asset_id: string | null
  group_id: string | null
  render_profile_id: string | null
  voice_binding_id: string | null
  render_status: 'pending' | 'rendering' | 'ready' | 'paused' | 'failed'
  segment_revision: number
  effective_duration_samples: number | null
  inference_override: Record<string, unknown>
  risk_flags: string[]
  assembled_audio_span: [number, number] | null
}

export interface SegmentTextPatch {
  stem?: string | null
  terminal_raw?: string | null
  terminal_closer_suffix?: string | null
  terminal_source?: 'original' | 'synthetic' | null
}

export interface CreateSegmentBody {
  after_segment_id: string | null
  raw_text: string
  text_language?: string
  inference_override?: Record<string, unknown>
}

export interface SplitSegmentBody {
  segment_id: string
  left_text: string
  right_text: string
  text_language?: string | null
}

export interface MergeSegmentsBody {
  left_segment_id: string
  right_segment_id: string
}

export interface EditableEdge {
  edge_id: string
  document_id: string
  left_segment_id: string
  right_segment_id: string
  pause_duration_seconds: number
  boundary_strategy: string
  boundary_strategy_locked?: boolean
  effective_boundary_strategy: string | null
  pause_sample_count: number | null
  boundary_sample_count: number | null
  edge_status: 'pending' | 'rendering' | 'ready' | 'failed'
  edge_version: number
}

export interface SegmentGroup {
  group_id: string
  name: string
  segment_ids: string[]
  render_profile_id: string | null
  voice_binding_id: string | null
  created_by: 'append' | 'batch_patch' | 'manual'
}

export interface RenderProfile {
  render_profile_id: string
  scope: 'session' | 'group' | 'segment'
  name: string
  speed: number
  top_k: number
  top_p: number
  temperature: number
  noise_scale: number
  reference_overrides_by_binding: Record<string, ReferenceBindingOverride>
  reference_audio_path: string | null
  reference_text: string | null
  reference_language: string | null
  extra_overrides: Record<string, unknown>
}

export interface ReferenceBindingOverride {
  session_reference_asset_id?: string | null
  reference_identity?: string | null
  reference_audio_fingerprint?: string | null
  reference_audio_path: string | null
  reference_text: string | null
  reference_text_fingerprint?: string | null
  reference_language: string | null
}

export interface ReferenceBindingOverridePatch {
  binding_key: string
  operation: 'upsert' | 'clear'
  session_reference_asset_id?: string | null
  reference_identity?: string | null
  reference_audio_fingerprint?: string | null
  reference_audio_path?: string | null
  reference_text?: string | null
  reference_text_fingerprint?: string | null
  reference_language?: string | null
}

export interface VoiceBinding {
  voice_binding_id: string
  scope: 'session' | 'group' | 'segment'
  voice_id: string
  model_key: string
  sovits_path: string | null
  gpt_path: string | null
  speaker_meta: Record<string, unknown>
  model_id?: string | null
  model_revision?: string
  preset_id?: string | null
  preset_revision?: string
}

export interface SegmentListResponse {
  document_id: string
  document_version: number
  items: EditableSegment[]
  next_cursor: number | null
}

export interface EdgeListResponse {
  document_id: string
  document_version: number
  items: EditableEdge[]
  next_cursor: number | null
}

export interface GroupListResponse {
  document_id: string
  document_version: number
  items: SegmentGroup[]
}

export interface RenderProfileListResponse {
  document_id: string
  document_version: number
  items: RenderProfile[]
}

export interface VoiceBindingListResponse {
  document_id: string
  document_version: number
  items: VoiceBinding[]
}

export interface InitializeRequest {
  raw_text: string
  text_language?: string
  voice_id: string
  model_id?: string
  model_revision?: string
  preset_id?: string | null
  preset_revision?: string
  reference_source?: 'preset' | 'custom'
  reference_audio_path?: string
  reference_text?: string
  reference_language?: string
  speed?: number
  temperature?: number
  top_k?: number
  top_p?: number
  pause_duration_seconds?: number
  noise_scale?: number
  split_soft_max_chars?: number
  split_hard_max_chars?: number
  split_merge_short_within_line?: boolean
  segment_boundary_mode?: 'raw_strong_punctuation' | 'zh_period'
}

export type ResolvedLanguage = 'zh' | 'ja' | 'en' | 'mixed' | 'unknown'
export type InferenceExclusionReason =
  | 'none'
  | 'other_language_segment'
  | 'unsupported_language'
  | 'language_unresolved'

export interface StandardizationPreviewRequest {
  raw_text: string
  text_language: 'auto' | 'zh' | 'ja' | 'en'
  request_id?: string
  segment_limit?: number
  cursor?: number | null
  include_language_analysis?: boolean
}

export interface StandardizationPreviewSegment {
  order_key: number
  text: string
  detected_language: ResolvedLanguage | null
  inference_exclusion_reason: InferenceExclusionReason | null
  warnings: string[]
}

export interface StandardizationPreviewResponse {
  analysis_stage: 'light' | 'complete'
  document_char_count: number
  total_segments: number
  next_cursor: number | null
  resolved_document_language: ResolvedLanguage | null
  language_detection_source: 'explicit' | 'auto' | null
  warnings: string[]
  segments: StandardizationPreviewSegment[]
}

export interface ReferenceAudioUploadResponse {
  reference_asset_id: string
  reference_scope: 'session_override'
  reference_identity: string
  reference_audio_fingerprint: string
  reference_text_fingerprint: string
  reference_audio_path: string
  filename: string
}

export interface ConfigurationCommitResponse {
  document_id: string
  document_version: number
  head_snapshot_id: string
}

export interface RenderProfilePatch {
  name?: string | null
  speed?: number | null
  top_k?: number | null
  top_p?: number | null
  temperature?: number | null
  noise_scale?: number | null
  reference_override?: ReferenceBindingOverridePatch | null
  reference_audio_path?: string | null
  reference_text?: string | null
  reference_language?: string | null
  extra_overrides?: Record<string, unknown> | null
}

export interface VoiceBindingPatch {
  model_id?: string | null
  model_revision?: string | null
  preset_id?: string | null
  preset_revision?: string | null
  voice_id?: string | null
  model_key?: string | null
  sovits_path?: string | null
  gpt_path?: string | null
  speaker_meta?: Record<string, unknown> | null
}

export interface SegmentBatchRenderProfilePatchBody {
  segment_ids: string[]
  patch: RenderProfilePatch
}

export interface SegmentBatchVoiceBindingPatchBody {
  segment_ids: string[]
  patch: VoiceBindingPatch
}

export interface EdgeUpdateBody {
  pause_duration_seconds?: number | null
  boundary_strategy?: string | null
}

export interface ReorderSegmentsBody {
  base_document_version: number
  ordered_segment_ids: string[]
}

export interface RenderJobResponse {
  job_id: string
  document_id: string
  status: RenderJobStatus
  phase?: RenderJobPhase
  current_stage?: RenderJobCurrentStage
  stages?: RenderJobStages
  progress_seq?: number
  progress_mode?: RenderJobProgressMode
  progress: number
  message: string
  completed_segments?: number
  total_segments?: number
  document_segment_count?: number
  current_segment_id?: string | null
  current_segment_order_key?: number | null
  current_checkpoint?: string | null
  error_code?: string | null
  runtime_error?: RuntimeErrorPayload | null
  cancel_requested?: boolean
  pause_requested?: boolean
  current_segment_index?: number | null
  total_segment_count?: number | null
  current_block_index?: number | null
  total_block_count?: number | null
  result_document_version?: number | null
  committed_document_version?: number | null
  committed_timeline_manifest_id?: string | null
  committed_playable_sample_span?: [number, number] | null
  changed_block_asset_ids?: string[]
  checkpoint_id?: string | null
  resume_token?: string | null
  updated_at?: string
}

export interface ApplyDefaultConfigPatch {
  render_profile?: RenderProfilePatch | null
  voice_binding?: VoiceBindingPatch | null
}

export interface ApplySegmentOp {
  op: 'insert' | 'update' | 'delete'
  local_id?: string | null
  after_id?: string | null
  segment_id?: string | null
  text?: string | null
  text_language?: string | null
  binding?: VoiceBindingPatch | null
  render_profile?: RenderProfilePatch | null
  clear_binding_override?: boolean
  clear_render_profile_override?: boolean
}

export interface ApplyEdgePatch {
  left_id: string
  right_id: string
  pause_duration_seconds?: number | null
  boundary_strategy?: string | null
}

export interface ApplyChangesRequest {
  document_id?: string | null
  base_document_version: number
  default_config_patch?: ApplyDefaultConfigPatch | null
  apply_default_to_all?: boolean
  segment_ops?: ApplySegmentOp[]
  ordered_ids?: string[] | null
  edge_patches?: ApplyEdgePatch[]
  trigger_render?: boolean
  target_segment_ids?: string[] | null
  history_label?: string | null
}

export interface ApplyChangesResponse {
  document_version: number
  id_mapping: Record<string, string>
  job: RenderJobResponse | null
  snapshot: EditSessionSnapshot | null
  history: EditHistorySummary
}

export interface RenderJobAcceptedResponse {
  job: RenderJobResponse
}

export interface CheckpointState {
  checkpoint_id: string
  document_id: string
  job_id: string
  document_version: number
  head_snapshot_id: string
  timeline_manifest_id: string
  working_snapshot_id: string
  next_segment_cursor: number
  completed_segment_ids: string[]
  remaining_segment_ids: string[]
  status: 'paused' | 'cancelled_partial' | 'resumable'
  resume_token: string | null
  updated_at: string
}

export interface TimelineBlockEntry {
  block_asset_id: string;
  segment_ids: string[];
  start_sample: number;
  end_sample: number;
  audio_sample_count: number;
  audio_url: string;
}

export interface TimelineSegmentEntry {
  segment_id: string;
  order_key: number;
  start_sample: number;
  end_sample: number;
  render_status: string;
  group_id: string | null;
  render_profile_id: string | null;
  voice_binding_id: string | null;
}

export interface TimelineEdgeEntry {
  edge_id: string;
  left_segment_id: string;
  right_segment_id: string;
  pause_duration_seconds: number;
  boundary_strategy: string;
  effective_boundary_strategy: string;
  boundary_start_sample: number;
  boundary_end_sample: number;
  pause_start_sample: number;
  pause_end_sample: number;
}

export interface TimelineMarkerEntry {
  marker_id: string;
  marker_type:
    | "segment_start"
    | "segment_end"
    | "edge_gap_start"
    | "edge_gap_end"
    | "block_start"
    | "block_end";
  sample: number;
  related_id: string;
}

export interface TimelineManifest {
  timeline_manifest_id: string;
  document_id: string;
  document_version: number;
  timeline_version: number;
  sample_rate: number;
  playable_sample_span: [number, number];
  block_entries: TimelineBlockEntry[];
  segment_entries: TimelineSegmentEntry[];
  edge_entries: TimelineEdgeEntry[];
  markers: TimelineMarkerEntry[];
  created_at?: string;
}

export type PlaybackCursorKind =
  | "before_start"
  | "segment"
  | "boundary"
  | "pause"
  | "ended";

export interface PlaybackCursor {
  sample: number;
  kind: PlaybackCursorKind;
  segmentId: string | null;
  edgeId: string | null;
  leftSegmentId: string | null;
  rightSegmentId: string | null;
  spanStartSample: number;
  spanEndSample: number;
  progressInSpan: number;
}

export type RenderJobEventType =
  | 'job_state_changed'
  | 'segments_initialized'
  | 'segment_completed'
  | 'block_completed'
  | 'timeline_committed'
  | 'job_paused'
  | 'job_resumed'
  | 'job_cancelled_partial'
  | 'runtime_error'
  | 'job_failed'

export interface RenderJobCommittedPayload {
  committed_document_version: number
  committed_timeline_manifest_id: string
  committed_playable_sample_span: [number, number] | null
  changed_block_asset_ids: string[]
}

export interface SegmentsInitializedPayload {
  document_id: string
  document_version: number
  segments: Array<{
    segment_id: string
    order_key: number
    stem?: string
    display_text?: string
    text_language?: string
    terminal_raw?: string
    terminal_closer_suffix?: string
    terminal_source?: 'original' | 'synthetic'
    detected_language?: ResolvedLanguage | null
    inference_exclusion_reason?: InferenceExclusionReason | null
    render_status: string
  }>
}

export interface SegmentCompletedPayload {
  segment_id: string
  order_key: number
  render_asset_id: string
  render_status: string
  effective_duration_samples: number | null
}

export interface ProgressiveSegment {
  segmentId: string
  orderKey: number
  rawText: string
  displayText: string
  renderStatus: 'pending' | 'completed'
  renderAssetId: string | null
}

export interface ExportAudioRequest {
  kind: "segments" | "composition";
  overwrite_policy?: "fail" | "replace" | "new_folder";
}

export interface ExportSubtitleRequest {
  enabled?: boolean;
  format?: "srt";
  offset_seconds?: number;
  strip_trailing_punctuation?: boolean;
}

export interface ExportRequestBody {
  document_version: number;
  target_dir: string;
  audio: ExportAudioRequest;
  subtitle?: ExportSubtitleRequest;
}

export interface ExportSubtitleManifest {
  format: "srt";
  offset_seconds: number;
  strip_trailing_punctuation: boolean;
}

export interface ExportOutputManifest {
  export_kind: "segments" | "composition";
  target_dir: string;
  files: string[];
  audio_files: string[];
  subtitle_files: string[];
  segment_files: string[];
  composition_file: string | null;
  composition_manifest_id: string | null;
  subtitle_manifest: ExportSubtitleManifest | null;
  manifest_file: string;
  exported_at: string;
}

export interface ExportJobResponse {
  export_job_id: string;
  document_id: string;
  document_version: number;
  timeline_manifest_id: string;
  export_kind: "segments" | "composition";
  subtitle?: ExportSubtitleRequest;
  status: "queued" | "exporting" | "completed" | "failed";
  target_dir: string;
  overwrite_policy: "fail" | "replace" | "new_folder";
  progress: number;
  message: string;
  output_manifest: ExportOutputManifest | null;
  staging_dir: string | null;
  runtime_error?: RuntimeErrorPayload | null;
  updated_at: string;
}

export interface ExportJobAcceptedResponse {
  job: ExportJobResponse;
}

export type PlaybackCoverage = "none" | "partial" | "complete";

export interface CheckpointWorkingSnapshotProjection {
  snapshot_id: string;
  document_id: string;
  document_version: number;
  default_render_profile_id: string | null;
  default_voice_binding_id: string | null;
  segments: EditableSegment[];
  edges: EditableEdge[];
  groups: SegmentGroup[];
  render_profiles: RenderProfile[];
  voice_bindings: VoiceBinding[];
  preset_resolution_map: Record<string, Record<string, unknown>>;
}

export interface EditorStateResponse {
  state_revision: number;
  project_id: string | null;
  workspace_id: string | null;
  session_status: "empty" | "initializing" | "ready" | "failed";
  document_id: string | null;
  document_version: number | null;
  head_snapshot_id: string | null;
  snapshot: EditSessionSnapshot;
  segments: EditableSegment[];
  edges: EditableEdge[];
  groups: SegmentGroup[];
  render_profiles: RenderProfile[];
  voice_bindings: VoiceBinding[];
  timeline: TimelineManifest | null;
  history: EditHistorySummary;
  active_job: RenderJobResponse | null;
  checkpoint: CheckpointState | null;
  checkpoint_working_snapshot: CheckpointWorkingSnapshotProjection | null;
  playback_coverage: PlaybackCoverage;
}

export interface MaterializeCheckpointRequest {
  document_id: string;
  base_document_version: number;
  working_snapshot_id: string;
}

export interface MaterializeCheckpointResponse {
  document_id: string;
  document_version: number;
  head_snapshot_id: string;
  timeline_manifest_id: string | null;
  playback_coverage: PlaybackCoverage;
  ready_segment_count: number;
  pending_segment_count: number;
  history: EditHistorySummary;
}

export interface FencedOperationMeta {
  clientRequestId: string;
  expectedStateRevision: number;
  documentId?: string | null;
  baseDocumentVersion?: number | null;
}

export interface EditorOperationReceipt {
  client_request_id: string;
  action: string;
  fingerprint: string;
  expected_state_revision: number | null;
  expected_document_id: string | null;
  expected_document_version: number | null;
  expected_project_id: string | null;
  expected_workspace_id: string | null;
  status: "registered" | "accepted" | "finished";
  outcome: string | null;
  job_id: string | null;
  id_mapping: Record<string, string>;
  result_state_revision: number | null;
  result_project_id: string | null;
  result_workspace_id: string | null;
  result_document_id: string | null;
  result_document_version: number | null;
  result_snapshot_id: string | null;
  result_checkpoint_id: string | null;
  committed: boolean;
  install_token: string | null;
  response_payload: Record<string, unknown> | null;
  error_code: string | null;
  error_detail: string | null;
  created_at: string;
  updated_at: string;
}

export interface ResolveOperationRequest {
  action: string;
  fingerprint: string;
  expected_state_revision?: number | null;
}

