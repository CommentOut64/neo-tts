<script setup lang="ts">
import { ref } from "vue";

import type { CatalogTreeItem, ModelPreset } from "@/api/modelCatalog";
import ParameterSlider from "@/components/ParameterSlider.vue";
import { resolvePresetsForModel } from "@/features/modelPresetTree";
import ModelPresetSelector from "./ModelPresetSelector.vue";
import PresetEditorDialog from "./PresetEditorDialog.vue";

const props = withDefaults(
  defineProps<{
    tree: CatalogTreeItem[];
    modelId: string;
    presetId: string;
    speed: number | null;
    pauseLength?: number | null;
    temperature?: number | null;
    topP?: number | null;
    topK?: number | null;
    noiseScale?: number | null;
    disabled?: boolean;
    loading?: boolean;
    mixedModel?: boolean;
    mixedPreset?: boolean;
    mixedMask?: boolean;
    showPause?: boolean;
    showCrud?: boolean;
    showApplyPresetDefaults?: boolean;
    applyPresetDefaultsDisabled?: boolean;
    advancedExpanded?: boolean;
  }>(),
  {
    pauseLength: null,
    temperature: null,
    topP: null,
    topK: null,
    noiseScale: null,
    disabled: false,
    loading: false,
    mixedModel: false,
    mixedPreset: false,
    mixedMask: false,
    showPause: true,
    showCrud: true,
    showApplyPresetDefaults: true,
    applyPresetDefaultsDisabled: false,
    advancedExpanded: true,
  },
);

const emit = defineEmits<{
  "update:model": [modelId: string];
  "update:preset": [payload: { modelId: string; presetId: string }];
  "update:param": [payload: { field: string; value: number }];
  "gesture-start": [field: string];
  "gesture-end": [];
  "apply-preset-defaults": [];
  "create-preset": [modelId: string];
  "edit-preset": [payload: { modelId: string; presetId: string }];
  "delete-preset": [payload: { modelId: string; presetId: string }];
  "preset-saved": [payload: { preset: ModelPreset; mode: "create" | "edit" }];
}>();

const advancedOpen = ref(props.advancedExpanded);

const presetDialogVisible = ref(false);
const editingPreset = ref<ModelPreset | null>(null);
const dialogModelId = ref("");

const defaultLanguage = ref("auto");

function openCreateDialog(modelId: string) {
  if (props.disabled || !modelId) return;
  dialogModelId.value = modelId;
  editingPreset.value = null;
  presetDialogVisible.value = true;
  emit("create-preset", modelId);
}

function openEditDialog(payload: { modelId: string; presetId: string }) {
  if (props.disabled) return;
  const preset =
    resolvePresetsForModel(props.tree, payload.modelId).find(
      (item) => item.preset_id === payload.presetId,
    ) ?? null;
  if (!preset) return;
  dialogModelId.value = payload.modelId;
  editingPreset.value = preset;
  presetDialogVisible.value = true;
}

function update(field: string, value: number) {
  if (props.disabled) return;
  emit("update:param", { field, value });
}

function fallback(current: number | null, defaultValue: number): number {
  return typeof current === "number" && Number.isFinite(current)
    ? current
    : defaultValue;
}
</script>

<template>
  <div class="space-y-4">
    <section
      class="bg-card rounded-card p-4 shadow-card border border-border dark:border-transparent animate-fall"
    >
      <h3 class="mb-3 text-[15px] font-semibold text-foreground">
        模型 → 预设
      </h3>
      <ModelPresetSelector
        :tree="props.tree"
        :model-id="props.modelId"
        :preset-id="props.presetId"
        :disabled="props.disabled"
        :loading="props.loading"
        :mixed-model="props.mixedModel"
        :mixed-preset="props.mixedPreset"
        :show-crud="props.showCrud"
        @update:model="emit('update:model', $event)"
        @update:preset="emit('update:preset', $event)"
        @create-preset="openCreateDialog"
        @edit-preset="openEditDialog"
        @delete-preset="emit('delete-preset', $event)"
      />

      <div
        v-if="props.showApplyPresetDefaults"
        class="mt-3 flex items-center justify-between gap-2 border-t border-border/60 pt-2"
      >
        <!-- <span class="text-[11px] text-muted-fg">
          语速与采样参数不会自动跟随预设，可手动应用一次。
        </span> -->
        <el-button
          size="default"
          plain
          :disabled="props.disabled || props.applyPresetDefaultsDisabled"
          @click="emit('apply-preset-defaults')"
        >
          应用预设默认参数
        </el-button>
      </div>
    </section>

    <section
      class="bg-card rounded-card p-4 shadow-card border border-border dark:border-transparent animate-fall"
    >
      <h3 class="mb-3 text-[15px] font-semibold text-foreground">创作参数</h3>
      <div class="space-y-4">
        <ParameterSlider
          :model-value="fallback(props.speed, 1)"
          label="语速"
          :min="0.5"
          :max="2.0"
          :step="0.05"
          unit="x"
          tooltip="语音播放速度"
          :mixed="props.mixedMask"
          :disabled="props.disabled"
          @gesture-start="emit('gesture-start', 'speed')"
          @gesture-end="emit('gesture-end')"
          @update:model-value="update('speed', $event)"
        />
        <ParameterSlider
          v-if="props.showPause"
          :model-value="fallback(props.pauseLength, 0.3)"
          label="段间停顿"
          :min="0"
          :max="2"
          :step="0.05"
          unit="s"
          tooltip="相邻段之间的静音时长"
          :mixed="props.mixedMask"
          :disabled="props.disabled"
          @gesture-start="emit('gesture-start', 'pause_length')"
          @gesture-end="emit('gesture-end')"
          @update:model-value="update('pause_length', $event)"
        />
      </div>
    </section>

    <section
      class="bg-card rounded-card overflow-hidden shadow-card border border-border dark:border-transparent animate-fall"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between px-4 py-3 text-[15px] font-semibold text-foreground transition-colors"
        @click="advancedOpen = !advancedOpen"
      >
        高级采样微调
        <span class="text-xs text-muted-fg">{{
          advancedOpen ? "收起" : "展开"
        }}</span>
      </button>
      <el-collapse-transition>
        <div v-show="advancedOpen" class="overflow-hidden">
          <div class="space-y-4 px-4 pb-4 pt-1">
            <ParameterSlider
              :model-value="fallback(props.temperature, 1)"
              label="温度"
              :min="0.1"
              :max="2.0"
              :step="0.05"
              tooltip="控制随机性"
              :mixed="props.mixedMask"
              :disabled="props.disabled"
              @gesture-start="emit('gesture-start', 'temperature')"
              @gesture-end="emit('gesture-end')"
              @update:model-value="update('temperature', $event)"
            />
            <ParameterSlider
              :model-value="fallback(props.topP, 1)"
              label="Top P"
              :min="0.0"
              :max="1.0"
              :step="0.05"
              tooltip="核采样概率阈值"
              :mixed="props.mixedMask"
              :disabled="props.disabled"
              @gesture-start="emit('gesture-start', 'top_p')"
              @gesture-end="emit('gesture-end')"
              @update:model-value="update('top_p', $event)"
            />
            <ParameterSlider
              :model-value="fallback(props.topK, 15)"
              label="Top K"
              :min="1"
              :max="50"
              :step="1"
              tooltip="候选 token 数量"
              :mixed="props.mixedMask"
              :disabled="props.disabled"
              @gesture-start="emit('gesture-start', 'top_k')"
              @gesture-end="emit('gesture-end')"
              @update:model-value="update('top_k', $event)"
            />
            <ParameterSlider
              :model-value="fallback(props.noiseScale, 0.35)"
              label="Noise Scale"
              :min="0.1"
              :max="1.0"
              :step="0.05"
              tooltip="控制音色细节扰动"
              :mixed="props.mixedMask"
              :disabled="props.disabled"
              @gesture-start="emit('gesture-start', 'noise_scale')"
              @gesture-end="emit('gesture-end')"
              @update:model-value="update('noise_scale', $event)"
            />
          </div>
        </div>
      </el-collapse-transition>
    </section>

    <PresetEditorDialog
      v-model:visible="presetDialogVisible"
      :model-id="dialogModelId || props.modelId"
      :preset="editingPreset"
      :default-language="defaultLanguage"
      :default-defaults="null"
      @saved="emit('preset-saved', $event)"
    />
  </div>
</template>
