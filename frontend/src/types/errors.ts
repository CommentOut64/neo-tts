export type ErrorDomain =
  | "runtime"
  | "project"
  | "catalog"
  | "edit_session"
  | "export"
  | "system"
  | "validation"
  | "http"
  | "network"
  | "client";

export type ErrorSeverity = "info" | "warning" | "error" | "fatal";

export type ErrorPresentation =
  | "toast"
  | "inline"
  | "dialog"
  | "page"
  | "progress";

export type ErrorAction =
  | "retry"
  | "retry_cpu"
  | "use_auto"
  | "select_model"
  | "select_reference"
  | "refresh_reference"
  | "install_resource"
  | "open_logs"
  | "save_as"
  | "save_as_or_resolve_model"
  | "wait_or_cancel_job"
  | "refresh_state"
  | "choose_path"
  | "choose_name"
  | "choose_directory"
  | "save_first"
  | "fix_request"
  | "repair_project"
  | "retry_or_check_disk"
  | "retry_or_discard_draft"
  | "refresh_recent"
  | "update_audio"
  | "restart_app"
  | "copy_diagnostics"
  | "dismiss"
  | "view_logs";

export interface AppError {
  schema_version: number;
  code: string;
  domain: ErrorDomain;
  phase: string | null;
  checkpoint: string | null;
  severity: ErrorSeverity;
  retryable: boolean;
  action: ErrorAction;
  message: string;
  request_id: string | null;
  job_id: string | null;
  segment_id: string | null;
  edge_id: string | null;
  http_status: number | null;
  details: Record<string, string>;
}

export interface ErrorCopy {
  title: string;
  summary: string;
  suggestion: string;
  presentation: ErrorPresentation;
  actions: ErrorAction[];
}

export interface BackendErrorCode {
  domain: ErrorDomain;
  code: string;
  http_status: number;
  severity: ErrorSeverity;
  retryable: boolean;
  action: ErrorAction;
}
