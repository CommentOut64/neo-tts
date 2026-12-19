import type {
  CatalogTreeItem,
  ModelCatalogModel,
  ModelPreset,
  PresetPatchPayload,
} from "@/api/modelCatalog";
import {
  pickDefaultPreset,
  presetDisplayName,
  presetReferenceSummary,
  REFERENCE_LANGUAGE_OPTIONS,
} from "@/features/modelPresetTree";

/**
 * 兼容旧「模型管理」页的默认参数：导入模型时创建的默认预设沿用同一组初值，
 * 保证换到新目录 API 后听感与参数面板的初始状态不漂移。
 */
export const IMPORTED_PRESET_DEFAULTS = {
  speed: 1.0,
  top_k: 15,
  top_p: 1.0,
  temperature: 1.0,
  noise_scale: 0.35,
  pause_length: 0.3,
} as const;

export function modelSourceLabel(source: string | null | undefined): string {
  switch (source) {
    case "builtin":
      return "内置";
    case "external":
      return "外部引用";
    case "managed":
      return "托管";
    default:
      return "未知来源";
  }
}
export type ModelSourceTagType = "primary" | "success" | "warning" | "info";

/**
 * 来源标签配色（不要用 info：Element 的 info 是灰色，会把「内置」误读成禁用/不可用）。
 * - 内置：官方随包，用 primary（最可信）
 * - 托管：应用复制的副本，用 success（可移植）
 * - 外部：依赖外部路径，用 warning（有失效风险）
 */
export function modelSourceTagType(
  source: string | null | undefined,
): ModelSourceTagType {
  switch (source) {
    case "builtin":
      return "primary";
    case "managed":
      return "success";
    case "external":
      return "warning";
    default:
      return "info";
  }
}

const REFERENCE_LANGUAGE_LABELS = new Map<string, string>(
  REFERENCE_LANGUAGE_OPTIONS.map((option) => [option.value, option.label]),
);

export function referenceLanguageLabel(value: string | null | undefined): string {
  const key = (value ?? "").trim().toLowerCase();
  if (!key) return "";
  return REFERENCE_LANGUAGE_LABELS.get(key) ?? key;
}

export interface ModelImportFormInput {
  name: string;
  copyWeightsIntoProject: boolean;
  gptFile: File | null;
  sovitsFile: File | null;
  gptPath: string;
  sovitsPath: string;
  referenceAudio: File | null;
  referenceText: string;
  referenceLanguage: string;
}

export interface ModelImportValidation {
  valid: boolean;
  errors: {
    name?: string;
    weights?: string;
    referenceAudio?: string;
    referenceText?: string;
    referenceLanguage?: string;
  };
}

const ILLEGAL_MODEL_ID_CHARS = ["/", "\\"];

/**
 * 只要拿到两个权重文件就走托管导入（复制到用户数据目录），不需要任何绝对路径。
 */
export function usesManagedWeights(
  input: Pick<ModelImportFormInput, "copyWeightsIntoProject" | "gptFile" | "sovitsFile">,
): boolean {
  return input.copyWeightsIntoProject || Boolean(input.gptFile && input.sovitsFile);
}

/**
 * 导入表单校验：模型名 + 权重来源 + 参考三元组。
 * 这里与后端 /v1/models/import* 的硬约束保持一致，避免把 400/409 留到提交后才暴露。
 */
export function validateModelImportForm(
  input: ModelImportFormInput,
): ModelImportValidation {
  const errors: ModelImportValidation["errors"] = {};
  const name = input.name.trim();

  if (!name) {
    errors.name = "模型名称不能为空。";
  } else if (name === "." || name === ".." || ILLEGAL_MODEL_ID_CHARS.some((ch) => name.includes(ch))) {
    errors.name = "模型名称不能包含路径分隔符。";
  }

  if (usesManagedWeights(input)) {
    if (!input.gptFile || !input.sovitsFile) {
      errors.weights = "托管导入需要同时提供 GPT (.ckpt) 与 SoVITS (.pth) 文件（拖入一个后请补齐另一个）。";
    }
  } else if (input.gptFile || input.sovitsFile) {
    errors.weights = "已读取一个权重文件；托管导入需要同时提供 GPT (.ckpt) 与 SoVITS (.pth)，或改用绝对路径。";
  } else if (!input.gptPath || !input.sovitsPath) {
    errors.weights = "外部引用模式需要 GPT (.ckpt) 与 SoVITS (.pth) 的绝对路径；浏览器预览下可直接拖入文件改为托管导入。";
  }

  if (!input.referenceAudio) {
    errors.referenceAudio = "请选择参考音频文件。";
  }
  if (!input.referenceText.trim()) {
    errors.referenceText = "参考文本不能为空。";
  }
  if (!input.referenceLanguage.trim()) {
    errors.referenceLanguage = "参考语言不能为空。";
  }

  return { valid: Object.keys(errors).length === 0, errors };
}

export interface ModelRowSummary {
  presetCount: number;
  defaultPresetName: string;
  languageLabel: string;
  referenceSummary: string;
}

/**
 * 列表行摘要：新目录把参考三元组放在预设上，因此用该模型默认预设回填
 * 旧页「语言 + 参考文本」两列的信息。
 */
export function resolveModelRowSummary(
  item: CatalogTreeItem | null | undefined,
): ModelRowSummary {
  if (!item) {
    return { presetCount: 0, defaultPresetName: "", languageLabel: "", referenceSummary: "" };
  }
  const preset = pickDefaultPreset(item.model.model_id, item.presets);
  return {
    presetCount: item.presets.length,
    defaultPresetName: preset ? presetDisplayName(preset) : "",
    languageLabel: preset ? referenceLanguageLabel(preset.speaker_reference_language) : "",
    referenceSummary: preset ? presetReferenceSummary(preset, 28) : "",
  };
}

export interface PresetEditInput {
  audioFile: File | null;
  referenceText: string;
  referenceLanguage: string;
}

/**
 * 只在字段真的发生变化时才生成 PATCH，避免每次保存都重算 preset_revision。
 */
export function buildPresetUpdatePatch(
  preset: ModelPreset | null | undefined,
  input: PresetEditInput,
): PresetPatchPayload | null {
  if (!preset) return null;
  const patch: PresetPatchPayload = {};
  const nextText = input.referenceText.trim();
  const nextLanguage = input.referenceLanguage.trim();

  if (nextText && nextText !== preset.speaker_reference_text) {
    patch.speaker_reference_text = nextText;
  }
  if (nextLanguage && nextLanguage !== preset.speaker_reference_language) {
    patch.speaker_reference_language = nextLanguage;
  }
  if (input.audioFile) {
    patch.audio_file = input.audioFile;
  }

  return Object.keys(patch).length > 0 ? patch : null;
}

/**
 * 外部引用模型的重定位载荷：只允许 external 来源；缺省路径回填当前 hint，
 * 与当前内容完全一致时不发起 PATCH。
 */
export function buildRelocatePayload(
  model: ModelCatalogModel | null | undefined,
  gptPath: string,
  sovitsPath: string,
): { gpt_path: string; sovits_path: string } | null {
  if (!model || model.source !== "external") return null;
  const nextGpt = (gptPath || model.gpt_path_hint || "").trim();
  const nextSovits = (sovitsPath || model.sovits_path_hint || "").trim();
  if (!nextGpt || !nextSovits) return null;
  if (nextGpt === model.gpt_path_hint && nextSovits === model.sovits_path_hint) {
    return null;
  }
  return { gpt_path: nextGpt, sovits_path: nextSovits };
}

/**
 * 删除确认文案：旧页只提示“不可恢复”，新目录会级联删除预设。
 * 同时必须说清权重文件的归属：
 * - external：只解除引用，原始 GPT/SoVITS 权重不删除；
 * - managed：模型库内复制的权重会被删除；
 * - builtin：内置权重文件不删除，但可能被启动扫描重新投影。
 */
export function buildModelDeletionMessage(
  model: ModelCatalogModel,
  presetCount: number,
): string {
  const presetPart = presetCount > 0 ? `其下 ${presetCount} 个预设将一并删除。` : "";
  const weightPart =
    model.source === "managed"
      ? "模型库内复制托管的权重文件会被一并删除。"
      : model.source === "external"
        ? "只解除模型库中的引用，原始 GPT/SoVITS 权重文件不会被删除。"
        : "内置模型文件不会被删除。";
  const builtinPart =
    model.source === "builtin"
      ? "注意：内置模型删除后，下次启动扫描可能重新出现。"
      : "";
  return `确定删除模型 "${model.model_id}"？${presetPart}${weightPart}模型库记录删除后不可恢复。${builtinPart}`;
}
