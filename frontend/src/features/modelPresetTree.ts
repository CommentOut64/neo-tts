import type {
  CatalogTreeItem,
  ModelCatalogModel,
  ModelPreset,
} from "@/api/modelCatalog";

export interface PresetTreeNode {
  model: ModelCatalogModel;
  presets: ModelPreset[];
}

const ALREADY_DELETED_STATUS = new Set(["missing", "invalid"]);

export function isModelSelectable(model: ModelCatalogModel | null | undefined): boolean {
  if (!model) return false;
  return !["incompatible", "missing", "failed"].includes(model.version_status);
}

export function isModelRenderable(model: ModelCatalogModel | null | undefined): boolean {
  if (!model) return false;
  return model.version_status === "supported" || model.version_status === "unverified";
}

export function modelVersionLabel(model: ModelCatalogModel | null | undefined): string {
  if (!model) return "";
  switch (model.version_status) {
    case "supported":
      return "可用";
    case "unverified":
      return "未验证";
    case "incompatible":
      return "不兼容";
    case "missing":
      return "缺少权重";
    case "stale":
      return "需重新扫描";
    case "failed":
      return "加载失败";
    default:
      return model.version_status;
  }
}

/**
 * 模型间预设严格隔离：只允许返回归属于指定模型的预设。
 */
export function resolvePresetsForModel(
  tree: CatalogTreeItem[],
  modelId: string,
): ModelPreset[] {
  if (!modelId) return [];
  const item = tree.find((entry) => entry.model.model_id === modelId);
  if (!item) return [];
  return item.presets.filter((preset) => preset.model_id === modelId);
}

export function findPreset(
  tree: CatalogTreeItem[],
  modelId: string,
  presetId: string,
): ModelPreset | null {
  return (
    resolvePresetsForModel(tree, modelId).find(
      (preset) => preset.preset_id === presetId,
    ) ?? null
  );
}

export function pickDefaultPreset(
  modelId: string,
  presets: ModelPreset[],
): ModelPreset | null {
  const owned = presets.filter((preset) => preset.model_id === modelId);
  if (owned.length === 0) return null;
  return (
    owned.find((preset) => preset.is_default) ??
    owned.find((preset) => preset.preset_id === `${modelId}:default`) ??
    owned[0] ??
    null
  );
}

export function pickDefaultSelectableModel(
  tree: CatalogTreeItem[],
): CatalogTreeItem | null {
  return (
    tree.find((item) => isModelSelectable(item.model) && item.presets.length > 0) ??
    tree.find((item) => isModelSelectable(item.model)) ??
    tree[0] ??
    null
  );
}

/**
 * 切换模型时联动切到该模型自己的默认预设，绝不跨模型残留旧的 preset_id。
 */
export function resolveModelSwitchTarget(
  tree: CatalogTreeItem[],
  nextModelId: string,
): { model: ModelCatalogModel; preset: ModelPreset | null } | null {
  const item = tree.find((entry) => entry.model.model_id === nextModelId);
  if (!item) return null;
  return {
    model: item.model,
    preset: pickDefaultPreset(item.model.model_id, item.presets),
  };
}

export interface PresetDeletionGuard {
  allowed: boolean;
  reason: string | null;
}

/**
 * 默认预设删除保护：默认预设、唯一预设、以及物理缺失的预设都不允许删除。
 */
export function resolvePresetDeletionGuard(input: {
  modelId: string;
  presetId: string;
  presets: ModelPreset[];
}): PresetDeletionGuard {
  const owned = input.presets.filter((preset) => preset.model_id === input.modelId);
  const target = owned.find((preset) => preset.preset_id === input.presetId);

  if (!target) {
    return { allowed: false, reason: "预设不存在或已被删除。" };
  }
  if (owned.length <= 1) {
    return { allowed: false, reason: "该模型仅剩一个预设，不可删除。" };
  }
  if (target.is_default || target.preset_id === `${input.modelId}:default`) {
    return {
      allowed: false,
      reason: "默认预设不可删除，请先把其他预设设为默认。",
    };
  }
  if (target.status && ALREADY_DELETED_STATUS.has(target.status)) {
    return { allowed: false, reason: "预设音频已缺失，无法删除元数据。" };
  }
  return { allowed: true, reason: null };
}

export interface PresetTripletInput {
  audioFile: File | null;
  audioPath: string | null;
  referenceText: string;
  referenceLanguage: string;
  name: string;
}

export interface PresetTripletValidation {
  valid: boolean;
  errors: {
    name?: string;
    audio?: string;
    referenceText?: string;
    referenceLanguage?: string;
  };
}

export const REFERENCE_LANGUAGE_OPTIONS = [
  { value: "auto", label: "自动" },
  { value: "zh", label: "中文" },
  { value: "en", label: "英文" },
  { value: "ja", label: "日文" },
  { value: "yue", label: "粤语" },
  { value: "ko", label: "韩文" },
  { value: "all_zh", label: "纯中文" },
  { value: "all_ja", label: "纯日文" },
  { value: "all_yue", label: "纯粤语" },
  { value: "all_ko", label: "纯韩文" },
] as const;

const SUPPORTED_REFERENCE_LANGUAGES = new Set<string>(
  REFERENCE_LANGUAGE_OPTIONS.map((option) => option.value),
);

/**
 * 新建/编辑预设强制音频 + 文本 + 语言三元组必填。
 */
export function validatePresetTriplet(
  input: PresetTripletInput,
): PresetTripletValidation {
  const errors: PresetTripletValidation["errors"] = {};

  if (!input.name.trim()) {
    errors.name = "预设名称不能为空。";
  }
  if (!input.audioFile && !input.audioPath) {
    errors.audio = "请选择参考音频文件。";
  }
  if (!input.referenceText.trim()) {
    errors.referenceText = "参考文本不能为空。";
  }
  if (!input.referenceLanguage.trim()) {
    errors.referenceLanguage = "参考语言不能为空。";
  } else if (!SUPPORTED_REFERENCE_LANGUAGES.has(input.referenceLanguage.trim())) {
    errors.referenceLanguage = "参考语言不受支持。";
  }

  return { valid: Object.keys(errors).length === 0, errors };
}

export function formatPresetDuration(durationMs: number | null | undefined): string {
  if (typeof durationMs !== "number" || !Number.isFinite(durationMs) || durationMs <= 0) {
    return "—";
  }
  const seconds = durationMs / 1000;
  return `${seconds.toFixed(seconds >= 10 ? 0 : 1)}s`;
}

export function presetDisplayName(preset: ModelPreset | null | undefined): string {
  if (!preset) return "";
  return preset.name?.trim() || preset.preset_id;
}

export function presetReferenceSummary(
  preset: ModelPreset | null | undefined,
  maxChars = 40,
): string {
  const text = preset?.speaker_reference_text?.trim() ?? "";
  if (!text) return "";
  const normalized = text.replace(/\s+/g, " ");
  return normalized.length > maxChars
    ? `${normalized.slice(0, maxChars)}…`
    : normalized;
}

export function buildPresetTree(tree: CatalogTreeItem[]): PresetTreeNode[] {
  return tree.map((item) => ({
    model: item.model,
    presets: item.presets.filter(
      (preset) => preset.model_id === item.model.model_id,
    ),
  }));
}

/**
 * 校验某个模型下是否存在可用预设；为空时禁止「开始生成」。
 */
export function hasUsablePreset(
  tree: CatalogTreeItem[],
  modelId: string,
): boolean {
  return resolvePresetsForModel(tree, modelId).some(
    (preset) => preset.status !== "missing" && preset.status !== "invalid",
  );
}
