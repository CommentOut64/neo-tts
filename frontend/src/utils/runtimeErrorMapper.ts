import type { RuntimeErrorPayload } from "@/types/editSession";
import { ApiRequestError } from "@/api/requestSupport";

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

const ACTION_SUGGESTIONS: Record<string, string> = {
  retry_cpu: "建议切换至 CPU 推理，或释放显存后重试。",
  use_auto: "建议将文本语言切换为「自动（auto）」以支持中英日混排。",
  install_resource: "请检查预训练模型与多语言前端资源是否完整。",
  select_model: "请重新选择受支持的 GPT-SoVITS 模型（v1/v2/v2Pro/v2ProPlus）。",
  select_reference: "请重新选择有效的参考音频（WAV/MP3/FLAC）并确认文件未损坏。",
  refresh_reference: "模型或配置已变更，请重新准备参考特征后再试。",
  refresh_request: "请求状态已过期，请刷新页面或重新发起操作。",
  retry: "请稍后重试。",
  inspect_logs: "请查看本地异常日志以定位详细原因。",
};

const CODE_TITLES: Record<string, string> = {
  RESOURCE_MISSING: "缺少推理必需资源",
  RESOURCE_INVALID: "推理资源文件损坏或格式无效",
  RESOURCE_VERSION_UNSUPPORTED: "推理资源版本不受支持",
  MODEL_NOT_FOUND: "未找到指定的模型文件",
  MODEL_INCOMPATIBLE: "当前模型架构不受支持",
  MODEL_LOAD_FAILED: "模型加载失败",
  MODEL_HASH_MISMATCH: "模型文件校验不一致",
  CHECKPOINT_KEY_MISSING: "模型权重缺少必需参数键",
  CHECKPOINT_SHAPE_MISMATCH: "模型权重形状与架构不匹配",
  CHECKPOINT_CORRUPTED: "模型权重文件损坏，无法反序列化",
  DEVICE_UNAVAILABLE: "所选计算设备不可用",
  DEVICE_TRANSFER_FAILED: "模型在设备间迁移失败",
  CUDA_OOM: "GPU 显存不足",
  ORT_PROVIDER_FAILED: "推理后端初始化失败",
  REFERENCE_INVALID: "参考音频或参考文本无效",
  REFERENCE_DECODE_FAILED: "参考音频解码失败",
  REFERENCE_FEATURE_FAILED: "参考音频特征提取失败",
  REFERENCE_STALE: "参考音频特征已过期",
  TEXT_EMPTY: "输入文本为空",
  LANGUAGE_RESOURCE_MISSING: "缺少多语言或中文注音资源（如 G2PW/fast_langdetect）",
  MIXED_LANGUAGE_REQUIRES_AUTO: "当前为严格英文模式，无法处理混排文本",
  TEXT_FRONTEND_FAILED: "文本标准化或注音前端处理失败",
  SEMANTIC_FAILED: "语音语义序列生成失败",
  SEMANTIC_INPUT_INVALID: "语义生成输入参数无效",
  SEMANTIC_OUTPUT_INVALID: "语义生成输出异常",
  ACOUSTIC_FAILED: "声学波形解码失败",
  ACOUSTIC_OUTPUT_INVALID: "声学解码输出异常",
  NAN_OR_INF_OUTPUT: "音频输出包含无效数值（NaN/Inf）",
  BOUNDARY_CONTEXT_INCOMPATIBLE: "相邻分段模型或采样率不兼容，无法潜空间拼接",
  BOUNDARY_CONTEXT_MISSING: "缺少边界过渡所需的上下文特征",
  BOUNDARY_RENDER_FAILED: "分段边界渲染失败",
  EMPTY_AUDIO: "推理未生成有效音频",
  INVALID_SAMPLE_RATE: "音频采样率无效",
  CANCELLED: "推理已取消",
  RUNTIME_CLOSED: "推理运行时已关闭",
  LEASE_EXPIRED: "模型租约已失效",
  STALE_REQUEST: "推理请求已过期",
  UNEXPECTED_RUNTIME_ERROR: "推理过程中发生未预期异常",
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
  if (input && typeof input === "object") {
    const obj = input as Record<string, unknown>;
    if (isRuntimeErrorPayload(obj.runtimeError)) {
      return obj.runtimeError;
    }
    if (isRuntimeErrorPayload(obj.runtime_error)) {
      return obj.runtime_error;
    }
    if (isRuntimeErrorPayload(obj.error)) {
      return obj.error;
    }
  }
  return null;
}

export function formatRuntimeError(input: unknown): FormattedRuntimeError {
  const payload = extractRuntimeErrorPayload(input);
  if (!payload) {
    const fallbackMessage =
      input instanceof Error && input.message.trim().length > 0
        ? input.message.trim()
        : typeof input === "string" && input.trim().length > 0
          ? input.trim()
          : "操作失败，请检查网络连接或后端日志。";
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

  const title = CODE_TITLES[payload.code] ?? payload.message ?? `推理失败 (${payload.code})`;
  const phaseName = PHASE_LABELS[payload.phase] ?? payload.phase;
  const stageLabel = payload.checkpoint ? `${phaseName} / ${payload.checkpoint}` : phaseName;

  const locationParts: string[] = [];
  if (payload.segment_id) {
    locationParts.push(`分段 ${payload.segment_id}`);
  }
  if (payload.edge_id) {
    locationParts.push(`边界 ${payload.edge_id}`);
  }
  const locationLabel = locationParts.length > 0 ? locationParts.join(" · ") : null;

  const suggestion =
    (payload.action && ACTION_SUGGESTIONS[payload.action]) ||
    ACTION_SUGGESTIONS.inspect_logs;

  const traceId = payload.request_id || payload.job_id || null;

  const summaryParts = [`${title}（阶段：${stageLabel}）`];
  if (locationLabel) {
    summaryParts.push(`位置：${locationLabel}`);
  }
  summaryParts.push(suggestion);
  if (traceId) {
    summaryParts.push(`追踪号：${traceId}`);
  }

  return {
    code: payload.code,
    title,
    stageLabel,
    locationLabel,
    suggestion,
    traceId,
    summary: summaryParts.join("；"),
    retryable: Boolean(payload.retryable),
  };
}
