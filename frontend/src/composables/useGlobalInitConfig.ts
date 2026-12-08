import { computed, effectScope, ref, watch } from "vue";
import {
  getModelCatalogTree,
  type CatalogTreeItem,
  type PresetDefaults,
} from "@/api/modelCatalog";
import { useInferenceParamsCache } from "@/composables/useInferenceParamsCache";
import { useInputDraft, type InputTextLanguage } from "@/composables/useInputDraft";
import {
  isModelRenderable,
  pickDefaultPreset,
  pickDefaultSelectableModel,
  resolvePresetsForModel,
} from "@/features/modelPresetTree";

/**
 * 「项目默认配置」的单一状态源：/text-input 与 /workspace 共用同一份配置，
 * 使线性三步工作流（项目 → 文本输入 → 工作区）在参数层完全连续。
 */
export interface GlobalInitConfigState {
  model_id: string;
  model_revision: string;
  preset_id: string;
  preset_revision: string;
  speed: number;
  temperature: number;
  top_p: number;
  top_k: number;
  noise_scale: number;
  pause_length: number;
}

const DEFAULT_CONFIG: GlobalInitConfigState = {
  model_id: "",
  model_revision: "",
  preset_id: "",
  preset_revision: "",
  speed: 1.0,
  temperature: 1.0,
  top_p: 1.0,
  top_k: 15,
  noise_scale: 0.35,
  pause_length: 0.3,
};

const catalogTree = ref<CatalogTreeItem[]>([]);
const isLoadingCatalog = ref(false);
const catalogError = ref<string | null>(null);
const config = ref<GlobalInitConfigState>({ ...DEFAULT_CONFIG });
const hasManualParamOverride = ref(false);
const pendingAutoStartGenerate = ref(false);
const isRestoring = ref(false);
let hydratedOnce = false;
let cacheWatcherRegistered = false;

function applyPresetDefaultsToConfig(
  current: GlobalInitConfigState,
  defaults: PresetDefaults | undefined,
): GlobalInitConfigState {
  if (!defaults) return current;
  const next: GlobalInitConfigState = { ...current };
  if (typeof defaults.speed === "number") next.speed = defaults.speed;
  if (typeof defaults.temperature === "number") next.temperature = defaults.temperature;
  if (typeof defaults.top_p === "number") next.top_p = defaults.top_p;
  if (typeof defaults.top_k === "number") next.top_k = defaults.top_k;
  if (typeof defaults.noise_scale === "number") next.noise_scale = defaults.noise_scale;
  if (typeof defaults.pause_length === "number") next.pause_length = defaults.pause_length;
  return next;
}

function applyModelAndPreset(
  current: GlobalInitConfigState,
  tree: CatalogTreeItem[],
  modelId: string,
  presetId: string | null | undefined,
  options: { applyPresetDefaults: boolean },
): GlobalInitConfigState {
  const item = tree.find((entry) => entry.model.model_id === modelId);
  if (!item) return current;

  const presets = resolvePresetsForModel(tree, modelId);
  const preset =
    (presetId ? presets.find((p) => p.preset_id === presetId) : null) ??
    pickDefaultPreset(modelId, presets);

  let next: GlobalInitConfigState = {
    ...current,
    model_id: item.model.model_id,
    model_revision: item.model.model_revision,
    preset_id: preset?.preset_id ?? "",
    preset_revision: preset?.preset_revision ?? "",
  };

  if (options.applyPresetDefaults && preset?.defaults) {
    next = applyPresetDefaultsToConfig(next, preset.defaults);
  }
  return next;
}

export function useGlobalInitConfig() {
  const { textLanguage, setTextLanguage } = useInputDraft();
  const { restoreCache, persistCacheWhenIdle } = useInferenceParamsCache();

  if (!cacheWatcherRegistered) {
    cacheWatcherRegistered = true;
    const scope = effectScope(true);
    scope.run(() => {
      watch(
        [config, textLanguage],
        () => {
          if (isRestoring.value) return;
          persistCacheWhenIdle({
            model_id: config.value.model_id,
            model_revision: config.value.model_revision,
            preset_id: config.value.preset_id,
            preset_revision: config.value.preset_revision,
            // 兼容旧 v1 缓存键
            voice_id: config.value.model_id,
            speed: config.value.speed,
            temperature: config.value.temperature,
            top_p: config.value.top_p,
            top_k: config.value.top_k,
            noise_scale: config.value.noise_scale,
            pause_length: config.value.pause_length,
            text_lang: textLanguage.value,
            hasManualParamOverride: hasManualParamOverride.value,
          });
        },
        { deep: true },
      );
    });
  }

  const selectedModelItem = computed<CatalogTreeItem | null>(
    () =>
      catalogTree.value.find(
        (item) => item.model.model_id === config.value.model_id,
      ) ?? null,
  );

  const selectedModelPresets = computed(() =>
    resolvePresetsForModel(catalogTree.value, config.value.model_id),
  );

  const selectedPreset = computed(
    () =>
      selectedModelPresets.value.find(
        (preset) => preset.preset_id === config.value.preset_id,
      ) ?? null,
  );

  const canStartGenerate = computed(
    () =>
      Boolean(selectedModelItem.value) &&
      isModelRenderable(selectedModelItem.value?.model) &&
      Boolean(selectedPreset.value) &&
      selectedPreset.value?.status !== "missing" &&
      selectedPreset.value?.status !== "invalid",
  );

  function selectModel(modelId: string) {
    config.value = applyModelAndPreset(
      config.value,
      catalogTree.value,
      modelId,
      null,
      { applyPresetDefaults: !hasManualParamOverride.value },
    );
  }

  function selectPreset(modelId: string, presetId: string) {
    config.value = applyModelAndPreset(
      config.value,
      catalogTree.value,
      modelId,
      presetId,
      { applyPresetDefaults: !hasManualParamOverride.value },
    );
  }

  function applyPresetDefaults() {
    const preset = selectedPreset.value;
    if (!preset?.defaults) return;
    config.value = applyPresetDefaultsToConfig(config.value, preset.defaults);
    hasManualParamOverride.value = false;
  }

  function updateParam(
    field:
      | "speed"
      | "temperature"
      | "top_p"
      | "top_k"
      | "noise_scale"
      | "pause_length",
    value: number,
  ) {
    config.value = { ...config.value, [field]: value };
    hasManualParamOverride.value = true;
  }

  function updateTextLanguage(nextLang: InputTextLanguage) {
    setTextLanguage(nextLang);
  }

  function refreshCatalogTree(tree: CatalogTreeItem[]) {
    catalogTree.value = tree;
    const currentModel = tree.find(
      (item) => item.model.model_id === config.value.model_id,
    );
    if (currentModel) {
      config.value = applyModelAndPreset(
        config.value,
        tree,
        currentModel.model.model_id,
        config.value.preset_id,
        { applyPresetDefaults: false },
      );
      return;
    }
    const fallback = pickDefaultSelectableModel(tree);
    if (fallback) {
      config.value = applyModelAndPreset(
        config.value,
        tree,
        fallback.model.model_id,
        null,
        { applyPresetDefaults: !hasManualParamOverride.value },
      );
    }
  }

  async function hydrateCatalogAndConfig(options: { force?: boolean } = {}) {
    if (isLoadingCatalog.value) return;
    if (hydratedOnce && !options.force && catalogTree.value.length > 0) return;

    isLoadingCatalog.value = true;
    catalogError.value = null;
    isRestoring.value = true;
    try {
      const tree = await getModelCatalogTree();
      catalogTree.value = tree;

      if (!hydratedOnce) {
        const cached = await restoreCache();
        const p = cached?.payload ?? null;
        const cachedModelId =
          p && typeof p.model_id === "string" && p.model_id
            ? p.model_id
            : p && typeof p.voice_id === "string"
              ? p.voice_id
              : "";
        const cachedPresetId =
          p && typeof p.preset_id === "string" ? p.preset_id : "";

        const matchedModel =
          tree.find((item) => item.model.model_id === cachedModelId) ??
          pickDefaultSelectableModel(tree);

        if (matchedModel) {
          let next = applyModelAndPreset(
            { ...DEFAULT_CONFIG },
            tree,
            matchedModel.model.model_id,
            cachedPresetId || null,
            { applyPresetDefaults: false },
          );
          const preset = resolvePresetsForModel(
            tree,
            matchedModel.model.model_id,
          ).find((item) => item.preset_id === next.preset_id);
          if (preset?.defaults) {
            next = applyPresetDefaultsToConfig(next, preset.defaults);
          }
          if (p) {
            if (typeof p.speed === "number") next.speed = p.speed;
            if (typeof p.temperature === "number") next.temperature = p.temperature;
            if (typeof p.top_p === "number") next.top_p = p.top_p;
            if (typeof p.top_k === "number") next.top_k = p.top_k;
            if (typeof p.noise_scale === "number") next.noise_scale = p.noise_scale;
            if (typeof p.pause_length === "number") next.pause_length = p.pause_length;
            hasManualParamOverride.value = Boolean(p.hasManualParamOverride);
          }
          config.value = next;
        }
        hydratedOnce = true;
      } else {
        refreshCatalogTree(tree);
      }
    } catch (error) {
      catalogError.value =
        error instanceof Error ? error.message : "加载模型目录失败";
    } finally {
      isRestoring.value = false;
      isLoadingCatalog.value = false;
    }
  }

  function requestAutoStartGenerate() {
    pendingAutoStartGenerate.value = true;
  }

  function consumeAutoStartGenerate(): boolean {
    const val = pendingAutoStartGenerate.value;
    pendingAutoStartGenerate.value = false;
    return val;
  }

  return {
    catalogTree,
    isLoadingCatalog,
    catalogError,
    config,
    textLanguage,
    hasManualParamOverride,
    pendingAutoStartGenerate,
    selectedModelItem,
    selectedModelPresets,
    selectedPreset,
    canStartGenerate,
    hydrateCatalogAndConfig,
    refreshCatalogTree,
    selectModel,
    selectPreset,
    applyPresetDefaults,
    updateParam,
    updateTextLanguage,
    requestAutoStartGenerate,
    consumeAutoStartGenerate,
  };
}

export function _resetGlobalInitConfigForTest() {
  catalogTree.value = [];
  isLoadingCatalog.value = false;
  catalogError.value = null;
  config.value = { ...DEFAULT_CONFIG };
  hasManualParamOverride.value = false;
  pendingAutoStartGenerate.value = false;
  isRestoring.value = false;
  hydratedOnce = false;
}
