import type {
  AppError,
  ErrorAction,
  ErrorDomain,
  ErrorSeverity,
} from "@/types/errors";
import { resolveErrorCopy } from "@/utils/errorCatalog";

const DOMAIN_VALUES = new Set<ErrorDomain>([
  "runtime",
  "project",
  "catalog",
  "edit_session",
  "export",
  "system",
  "validation",
  "http",
  "network",
  "client",
]);

const ACTION_VALUES = new Set<ErrorAction>([
  "retry",
  "retry_cpu",
  "use_auto",
  "select_model",
  "select_reference",
  "refresh_reference",
  "install_resource",
  "open_logs",
  "save_as",
  "save_as_or_resolve_model",
  "wait_or_cancel_job",
  "refresh_state",
  "choose_path",
  "choose_name",
  "choose_directory",
  "save_first",
  "fix_request",
  "repair_project",
  "retry_or_check_disk",
  "retry_or_discard_draft",
  "refresh_recent",
  "update_audio",
  "restart_app",
  "copy_diagnostics",
  "dismiss",
  "view_logs",
]);

const RUNTIME_CODES = new Set([
  "RESOURCE_MISSING",
  "RESOURCE_INVALID",
  "RESOURCE_VERSION_UNSUPPORTED",
  "MODEL_NOT_FOUND",
  "MODEL_INCOMPATIBLE",
  "MODEL_LOAD_FAILED",
  "MODEL_HASH_MISMATCH",
  "CHECKPOINT_KEY_MISSING",
  "CHECKPOINT_SHAPE_MISMATCH",
  "CHECKPOINT_CORRUPTED",
  "DEVICE_UNAVAILABLE",
  "DEVICE_TRANSFER_FAILED",
  "CUDA_OOM",
  "ORT_PROVIDER_FAILED",
  "REFERENCE_INVALID",
  "REFERENCE_DECODE_FAILED",
  "REFERENCE_FEATURE_FAILED",
  "REFERENCE_STALE",
  "TEXT_EMPTY",
  "LANGUAGE_RESOURCE_MISSING",
  "MIXED_LANGUAGE_REQUIRES_AUTO",
  "TEXT_FRONTEND_FAILED",
  "SEMANTIC_FAILED",
  "SEMANTIC_INPUT_INVALID",
  "SEMANTIC_OUTPUT_INVALID",
  "ACOUSTIC_FAILED",
  "ACOUSTIC_OUTPUT_INVALID",
  "NAN_OR_INF_OUTPUT",
  "BOUNDARY_CONTEXT_INCOMPATIBLE",
  "BOUNDARY_CONTEXT_MISSING",
  "BOUNDARY_RENDER_FAILED",
  "EMPTY_AUDIO",
  "INVALID_SAMPLE_RATE",
  "CANCELLED",
  "RUNTIME_CLOSED",
  "LEASE_EXPIRED",
  "STALE_REQUEST",
  "UNEXPECTED_RUNTIME_ERROR",
]);

export interface ErrorContext {
  operation?: string;
  projectId?: string | null;
  documentVersion?: number | null;
}

function asString(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0 ? value : null;
}

function asBoolean(value: unknown, fallback = false): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function inferDomain(code: string, explicit?: unknown): ErrorDomain {
  if (typeof explicit === "string" && DOMAIN_VALUES.has(explicit as ErrorDomain)) {
    return explicit as ErrorDomain;
  }
  if (code.startsWith("HTTP_")) return "http";
  if (code === "VALIDATION_FAILED") return "validation";
  if (code.startsWith("NETWORK_") || code.startsWith("SSE_")) return "network";
  if (code.startsWith("CLIENT_") || code === "INVALID_RESPONSE") return "client";
  if (code.startsWith("EXPORT_")) return "export";
  if (
    code.startsWith("NEO_") ||
    code.startsWith("PROJECT_") ||
    code.startsWith("LIBRARY_") ||
    code.startsWith("RECENT_") ||
    code === "READ_ONLY_DEGRADED" ||
    code === "ACTIVE_JOB_CONFLICT" ||
    code === "DRAFT_FLUSH_FAILED" ||
    code === "WORKSPACE_CREATE_FAILED" ||
    code === "STALE_CAPTURE"
  ) {
    return "project";
  }
  if (RUNTIME_CODES.has(code)) return "runtime";
  if (
    code.startsWith("MODEL_") ||
    code.startsWith("PRESET_")
  ) {
    return "catalog";
  }
  if (
    code.startsWith("STATE_") ||
    code.startsWith("DOCUMENT_") ||
    code.startsWith("CHECKPOINT_") ||
    code.startsWith("REQUEST_ID_") ||
    code.startsWith("SESSION_") ||
    code.startsWith("JOB_") ||
    code.startsWith("ASSET_") ||
    code === "INVALID_RANGE" ||
    code === "ACTIVE_RENDER_JOB_CONFLICT"
  ) {
    return "edit_session";
  }
  return "system";
}

function inferSeverity(code: string, explicit?: unknown, retryable = false): ErrorSeverity {
  if (explicit === "info" || explicit === "warning" || explicit === "error" || explicit === "fatal") {
    return explicit;
  }
  if (code === "CANCELLED") return "info";
  if (retryable) return "warning";
  if (code === "READ_ONLY_DEGRADED" || code === "NEO_CORRUPT") return "fatal";
  return "error";
}

function inferAction(code: string, explicit?: unknown): ErrorAction {
  if (typeof explicit === "string" && ACTION_VALUES.has(explicit as ErrorAction)) {
    return explicit as ErrorAction;
  }
  if (explicit === "inspect_logs") return "view_logs";
  if (code === "VALIDATION_FAILED") return "fix_request";
  if (code.startsWith("HTTP_404")) return "refresh_state";
  if (code.startsWith("HTTP_409") || code.startsWith("HTTP_423")) return "refresh_state";
  if (code.startsWith("HTTP_5")) return "retry";
  return "view_logs";
}

const SEVERITY_VALUES = new Set<ErrorSeverity>(["info", "warning", "error", "fatal"]);

function isStringOrNull(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function isNumberOrNull(value: unknown): value is number | null {
  return value === null || (typeof value === "number" && Number.isFinite(value));
}

function isStringRecord(value: unknown): value is Record<string, string> {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  return Object.values(value).every((item) => typeof item === "string");
}

function isAppError(value: unknown): value is AppError {
  if (!value || typeof value !== "object") return false;
  const record = value as Record<string, unknown>;
  return (
    typeof record.schema_version === "number" &&
    Number.isFinite(record.schema_version) &&
    typeof record.code === "string" &&
    typeof record.domain === "string" &&
    DOMAIN_VALUES.has(record.domain as ErrorDomain) &&
    isStringOrNull(record.phase) &&
    isStringOrNull(record.checkpoint) &&
    typeof record.severity === "string" &&
    SEVERITY_VALUES.has(record.severity as ErrorSeverity) &&
    typeof record.retryable === "boolean" &&
    typeof record.action === "string" &&
    ACTION_VALUES.has(record.action as ErrorAction) &&
    typeof record.message === "string" &&
    isStringOrNull(record.request_id) &&
    isStringOrNull(record.job_id) &&
    isStringOrNull(record.segment_id) &&
    isStringOrNull(record.edge_id) &&
    isNumberOrNull(record.http_status) &&
    isStringRecord(record.details)
  );
}

function fromEnvelope(value: Record<string, unknown>, fallbackMessage?: string): AppError {
  const code = asString(value.code) ?? "CLIENT_UNEXPECTED_ERROR";
  const retryable = asBoolean(value.retryable);
  const explicitDomain = value.domain;
  let domain = inferDomain(code, explicitDomain);
  // A runtime envelope is authoritative even when its code is shared with the
  // catalog (for example MODEL_NOT_FOUND).
  if (explicitDomain === "runtime") domain = "runtime";
  const severity = inferSeverity(code, value.severity, retryable);
  const message =
    asString(value.message) ??
    asString(value.detail) ??
    fallbackMessage ??
    "操作失败。";
  return {
    schema_version:
      typeof value.schema_version === "number" ? value.schema_version : 1,
    code,
    domain,
    phase: asString(value.phase),
    checkpoint: asString(value.checkpoint),
    severity,
    retryable,
    action: inferAction(code, value.action),
    message,
    request_id: asString(value.request_id),
    job_id: asString(value.job_id),
    segment_id: asString(value.segment_id),
    edge_id: asString(value.edge_id),
    http_status:
      typeof value.http_status === "number"
        ? value.http_status
        : null,
    details:
      value.details && typeof value.details === "object"
        ? Object.fromEntries(
            Object.entries(value.details as Record<string, unknown>).map(
              ([key, item]) => [key, String(item)],
            ),
          )
        : {},
  };
}

function findEnvelope(value: unknown, depth = 0): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || depth > 4) return null;
  const record = value as Record<string, unknown>;
  for (const key of ["appError", "error", "runtime_error", "runtimeError", "projectError"]) {
    const candidate = record[key];
    if (candidate && typeof candidate === "object") {
      const nested = candidate as Record<string, unknown>;
      if (typeof nested.code === "string" && nested.code.length > 0) {
        return nested;
      }
      const deeper = findEnvelope(candidate, depth + 1);
      if (deeper) return deeper;
    }
  }
  for (const key of ["response", "data", "detail"]) {
    const nested = findEnvelope(record[key], depth + 1);
    if (nested) return nested;
  }
  return null;
}

function inferHttpStatus(input: unknown): number | null {
  if (!input || typeof input !== "object") return null;
  const record = input as {
    statusCode?: unknown;
    status?: unknown;
    response?: { status?: unknown };
    appError?: { http_status?: unknown };
  };
  if (typeof record.appError?.http_status === "number") return record.appError.http_status;
  if (typeof record.statusCode === "number") return record.statusCode;
  if (typeof record.response?.status === "number") return record.response.status;
  if (typeof record.status === "number") return record.status;
  return null;
}

function inferFallbackCode(input: unknown, message: string): string {
  if (!input || typeof input !== "object") return "CLIENT_UNEXPECTED_ERROR";
  const record = input as { code?: unknown; appError?: { code?: unknown } };
  const code = asString(record.appError?.code) ?? asString(record.code);
  if (code === "ECONNABORTED") return "NETWORK_TIMEOUT";
  if (code === "ERR_NETWORK" || /network|网络/i.test(message)) return "NETWORK_OFFLINE";
  return "CLIENT_UNEXPECTED_ERROR";
}

export function toAppError(input: unknown, context: ErrorContext = {}): AppError {
  void context;
  if (isAppError(input)) {
    return input;
  }

  const envelope = findEnvelope(input);
  if (envelope) {
    const message =
      asString((input as { message?: unknown })?.message) ??
      asString((input as { appError?: { message?: unknown } })?.appError?.message);
    const normalized = fromEnvelope(envelope, message ?? undefined);
    if (normalized.http_status == null) {
      normalized.http_status = inferHttpStatus(input);
    }
    return normalized;
  }

  if (
    input &&
    typeof input === "object" &&
    typeof (input as { code?: unknown }).code === "string" &&
    typeof (input as { message?: unknown }).message === "string"
  ) {
    return fromEnvelope(input as Record<string, unknown>);
  }

  const message =
    input instanceof Error && input.message.trim().length > 0
      ? input.message.trim()
      : typeof input === "string" && input.trim().length > 0
        ? input.trim()
        : "操作失败，请稍后重试。";
  const code = inferFallbackCode(input, message);
  const domain = inferDomain(code);
  const retryable = code === "NETWORK_TIMEOUT" || code === "NETWORK_OFFLINE";
  return {
    schema_version: 1,
    code,
    domain,
    phase: null,
    checkpoint: null,
    severity: inferSeverity(code, undefined, retryable),
    retryable,
    action: inferAction(code),
    message,
    request_id: null,
    job_id: null,
    segment_id: null,
    edge_id: null,
    http_status: inferHttpStatus(input),
    details: {},
  };
}

export interface FormattedAppError {
  error: AppError;
  title: string;
  summary: string;
  suggestion: string;
  traceId: string | null;
  locationLabel: string | null;
  stageLabel: string | null;
}

export function formatAppError(
  input: unknown,
  context: ErrorContext = {},
): FormattedAppError {
  const error = toAppError(input, context);
  const copy = resolveErrorCopy(error);
  const locationParts: string[] = [];
  if (error.segment_id) locationParts.push(`分段 ${error.segment_id}`);
  if (error.edge_id) locationParts.push(`边界 ${error.edge_id}`);
  const locationLabel = locationParts.length ? locationParts.join(" · ") : null;
  const stageLabel = error.checkpoint
    ? `${error.phase ?? "未知阶段"} / ${error.checkpoint}`
    : error.phase;
  const traceId = error.request_id || error.job_id || null;
  return {
    error,
    title: copy.title,
    summary: copy.summary,
    suggestion: copy.suggestion,
    traceId,
    locationLabel,
    stageLabel,
  };
}

export function formatAppErrorSummary(input: unknown, context: ErrorContext = {}): string {
  const formatted = formatAppError(input, context);
  const parts = [`${formatted.title}`, formatted.suggestion];
  if (formatted.traceId) parts.push(`追踪号：${formatted.traceId}`);
  return parts.join("；");
}

export function buildDiagnosticText(
  input: unknown,
  context: ErrorContext = {},
): string {
  const formatted = formatAppError(input, context);
  const error = formatted.error;
  return [
    "Neo TTS 诊断",
    `时间：${new Date().toISOString()}`,
    `操作：${context.operation ?? "未提供"}`,
    `错误：${error.domain}:${error.code}`,
    `级别：${error.severity}`,
    `阶段：${error.phase ?? "无"} / ${error.checkpoint ?? "无"}`,
    `HTTP：${error.http_status ?? "无"}`,
    `request_id：${error.request_id ?? "无"}`,
    `job_id：${error.job_id ?? "无"}`,
    `segment_id：${error.segment_id ?? "无"}`,
    `edge_id：${error.edge_id ?? "无"}`,
    `message：${error.message}`,
    `建议：${formatted.suggestion}`,
  ].join("\n");
}
