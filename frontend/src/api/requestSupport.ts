import type { AppError } from "@/types/errors";
import type { RuntimeErrorPayload } from "@/types/editSession";
import { toAppError } from "@/utils/appError";

export class ApiRequestError extends Error {
  readonly statusCode: number | null;
  readonly appError?: AppError;
  /** Compatibility aliases; new code should read appError. */
  readonly runtimeError?: RuntimeErrorPayload;
  readonly projectError?: {
    code?: unknown;
    phase?: unknown;
    retryable?: unknown;
    action?: unknown;
    request_id?: unknown;
    message?: unknown;
  };

  constructor(message: string, statusCode: number | null = null) {
    super(message);
    this.name = "ApiRequestError";
    this.statusCode = statusCode;
  }
}

interface ApiErrorLike {
  response?: {
    status?: number;
    data?: {
      detail?: unknown;
      error?: unknown;
      runtime_error?: unknown;
    };
  };
  code?: string;
  message?: unknown;
}

function buildHttpFallback(status: number, detail: unknown, error: ApiErrorLike): AppError {
  const message =
    typeof detail === "string" && detail.trim().length > 0
      ? detail
      : typeof error.message === "string" && error.message.trim().length > 0
        ? error.message
        : `HTTP ${status}`;
  return toAppError({
    code: `HTTP_${status}`,
    domain: "http",
    message,
    http_status: status,
    retryable: status === 408 || status === 429 || status >= 500,
    action: status === 404 || status === 409 || status === 423 ? "refresh_state" : "retry",
    severity: status >= 500 ? "error" : "warning",
  });
}

export function toApiRequestError(error: ApiErrorLike): ApiRequestError {
  if (typeof error.response?.status === "number") {
    const status = error.response.status;
    const envelope = error.response.data?.error ?? error.response.data?.runtime_error;
    const appError =
      envelope && typeof envelope === "object"
        ? toAppError(envelope)
        : buildHttpFallback(status, error.response.data?.detail, error);
    if (appError.http_status == null) appError.http_status = status;
    const apiError = new ApiRequestError(appError.message, status);
    Object.assign(apiError, {
      appError,
      ...(appError.domain === "runtime" ? { runtimeError: appError } : {}),
      ...(appError.domain === "project" ? { projectError: appError } : {}),
    });
    return apiError;
  }

  if (error.code === "ECONNABORTED") {
    const apiError = new ApiRequestError("请求超时，请检查后端是否正常运行");
    Object.assign(apiError, {
      appError: toAppError({
        code: "NETWORK_TIMEOUT",
        domain: "network",
        message: "请求超时，请检查后端是否正常运行",
        retryable: true,
        action: "retry",
        severity: "warning",
      }),
    });
    return apiError;
  }

  const apiError = new ApiRequestError("网络错误，请检查连接");
  Object.assign(apiError, {
    appError: toAppError({
      code: "NETWORK_OFFLINE",
      domain: "network",
      message: "网络错误，请检查连接",
      retryable: true,
      action: "retry",
      severity: "warning",
    }),
  });
  return apiError;
}

export function extractStatusCode(error: unknown): number | null {
  return error instanceof ApiRequestError ? error.statusCode : null;
}

export function resolveApiUrl(path: string, baseUrl: string): string {
  const normalizedBase = String(baseUrl || "").trim().replace(/\/$/, "");
  return normalizedBase ? `${normalizedBase}${path}` : path;
}
