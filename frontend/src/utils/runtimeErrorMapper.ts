import type { RuntimeErrorPayload } from "@/types/editSession";
import { ApiRequestError } from "@/api/requestSupport";
import { toAppError } from "@/utils/appError";
import { resolveErrorCopy } from "@/utils/errorCatalog";

export interface FormattedRuntimeError {
  code: string;
  title: string;
  stageLabel: string;
  locationLabel: string | null;
  suggestion: string;
  traceId: string | null;
  summary: string;
  retryable: boolean;
}

const PHASE_LABELS: Record<string, string> = {
  resource: "资源加载",
  model: "模型加载",
  device: "设备与显存管理",
  reference: "参考音频处理",
  text_frontend: "文本与多语言前端",
  semantic: "GPT 语义生成",
  acoustic: "SoVITS 声学解码",
  boundary: "边界过渡拼接",
  output: "输出校验",
  lifecycle: "运行时生命周期",
};

export function isRuntimeErrorPayload(value: unknown): value is RuntimeErrorPayload {
  if (!value || typeof value !== "object") {
    return false;
  }
  const obj = value as Record<string, unknown>;
  return typeof obj.code === "string" && obj.code.length > 0 && typeof obj.phase === "string";
}

export function extractRuntimeErrorPayload(input: unknown): RuntimeErrorPayload | null {
  if (isRuntimeErrorPayload(input)) {
    return input;
  }
  if (input instanceof ApiRequestError && isRuntimeErrorPayload(input.runtimeError)) {
    return input.runtimeError;
  }
  const appError = toAppError(input);
  return appError.domain === "runtime" ? (appError as RuntimeErrorPayload) : null;
}

export function formatRuntimeError(input: unknown): FormattedRuntimeError {
  // Preserve the legacy fallback shape for plain client errors. The unified
  // presenter uses CLIENT_UNEXPECTED_ERROR; this transitional mapper keeps
  // existing call sites and tests stable while all actionable paths migrate.
  if (input instanceof Error && !(input instanceof ApiRequestError)) {
    const fallbackMessage = input.message.trim() || "操作失败，请检查网络连接或后端日志。";
    return {
      code: "UNKNOWN_ERROR",
      title: fallbackMessage,
      stageLabel: "未知阶段",
      locationLabel: null,
      suggestion: "请稍后重试，或检查后端服务运行状态。",
      traceId: null,
      summary: fallbackMessage,
      retryable: false,
    };
  }

  const error = toAppError(input);
  const copy = resolveErrorCopy(error);
  const phaseName = error.phase
    ? PHASE_LABELS[error.phase] ?? error.phase
    : "未知阶段";
  const stageLabel = error.checkpoint
    ? `${phaseName} / ${error.checkpoint}`
    : phaseName;

  const locationParts: string[] = [];
  if (error.segment_id) locationParts.push(`分段 ${error.segment_id}`);
  if (error.edge_id) locationParts.push(`边界 ${error.edge_id}`);
  const locationLabel = locationParts.length > 0 ? locationParts.join(" · ") : null;
  const traceId = error.request_id || error.job_id || null;
  const summaryParts = [`${copy.title}（阶段：${stageLabel}）`];
  if (locationLabel) summaryParts.push(`位置：${locationLabel}`);
  summaryParts.push(copy.suggestion);
  if (traceId) summaryParts.push(`追踪号：${traceId}`);

  return {
    code: error.code,
    title: copy.title,
    stageLabel,
    locationLabel,
    suggestion: copy.suggestion,
    traceId,
    summary: summaryParts.join("；"),
    retryable: error.retryable,
  };
}
