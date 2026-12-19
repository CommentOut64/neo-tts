export type ProjectCapability = {
  play: boolean;
  export: boolean;
  edit: boolean;
  render: boolean;
  boundary: boolean;
};

export type ProjectError = {
  schema_version?: number;
  code: string;
  domain?: string;
  phase: string;
  retryable: boolean;
  action: string;
  request_id: string;
  message: string;
  severity?: string;
  checkpoint?: string | null;
  job_id?: string | null;
  segment_id?: string | null;
  edge_id?: string | null;
  http_status?: number | null;
  details?: Record<string, string>;
};

export type ProjectActionResponse = {
  ok: boolean;
  project_id: string | null;
  workspace_id: string | null;
  workspace_path?: string | null;
  target_path?: string | null;
  display_name?: string | null;
  save_revision: number;
  dirty: boolean;
  last_save_stale?: boolean;
  model_resolution_status?: "exact" | "read_only_degraded" | "incompatible" | string;
  model_diagnostics?: Record<string, unknown> | null;
  capability: ProjectCapability;
  project?: Record<string, unknown>;
  error?: ProjectError;
  default_projects_dir?: string | null;
  show_welcome_on_clean_start?: boolean;
};

export type ProjectPayload = Record<string, unknown>;

export interface ProjectRenameRequest {
  name: string;
  expected_target_path: string;
}

export type ProjectCaptureToken = {
  workspace_id: string;
  project_id: string;
  head_revision?: number;
  baseline_revision?: number;
  timeline_revision?: number;
  checkpoint_partial_revision?: number;
  checkpoint_working_revision?: number;
  draft_revision?: number;
  input_revision?: number;
  reference_hashes?: Record<string, string>;
  root_asset_ids?: string[];
  expected_save_revision?: number;
  created_at?: string;
};

export type ProjectItemHealth =
  | "ok"
  | "missing"
  | "unsupported_version"
  | "corrupt"
  | "locked"
  | "invalid";

export type ProjectItemSource = "recent" | "discovered" | "both";

export interface ProjectListItem {
  path: string;
  name: string;
  file_name: string;
  project_id: string | null;
  exists: boolean;
  health: ProjectItemHealth;
  health_message: string | null;
  save_revision: number | null;
  segment_count: number | null;
  text_preview: string | null;
  search_text?: string | null;
  model_id: string | null;
  preset_id: string | null;
  model_resolution_status: string | null;
  file_size_bytes: number | null;
  file_modified_at: string | null;
  last_opened_at: string | null;
  last_action: "open" | "save" | "save_as" | null;
  pinned: boolean;
  is_active: boolean;
  source: ProjectItemSource;
}

export interface RecentProjectsResponse {
  ok: boolean;
  items: ProjectListItem[];
  total: number;
  missing_count: number;
}

export interface RemoveRecentResponse {
  ok: boolean;
  removed_count: number;
}

export interface DeleteProjectFileResponse {
  ok: boolean;
  path: string;
  deleted: boolean;
  recycled: boolean;
  removed_from_recent: boolean;
}

export interface PinRecentResponse {
  ok: boolean;
  path: string;
  pinned: boolean;
}

export interface DiscoverProjectsResponse {
  ok: boolean;
  directories: string[];
  truncated: boolean;
  scanned_at: string;
  items: ProjectListItem[];
}

export interface ProjectLibraryConfig {
  default_projects_dir: string;
  scan_dirs: string[];
  scan_depth: 1 | 2;
  show_welcome_on_clean_start: boolean;
}

export interface ProjectLibraryConfigResponse extends ProjectLibraryConfig {
  ok: boolean;
}

export interface ProjectLibraryConfigUpdateBody {
  default_projects_dir?: string;
  scan_dirs?: string[];
  scan_depth?: 1 | 2;
  show_welcome_on_clean_start?: boolean;
}
