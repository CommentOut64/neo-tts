<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { Icon } from "@iconify/vue";

import type { CatalogTreeItem, ModelPreset } from "@/api/modelCatalog";
import { getPresetAudioUrl } from "@/api/modelCatalog";
import {
  formatPresetDuration,
  isModelRenderable,
  modelVersionLabel,
  presetDisplayName,
  presetReferenceSummary,
  resolvePresetDeletionGuard,
  resolvePresetsForModel,
} from "@/features/modelPresetTree";

const props = withDefaults(
  defineProps<{
    tree: CatalogTreeItem[];
    modelId: string;
    presetId: string;
    disabled?: boolean;
    mixedModel?: boolean;
    mixedPreset?: boolean;
    loading?: boolean;
    showCrud?: boolean;
  }>(),
  {
    disabled: false,
    mixedModel: false,
    mixedPreset: false,
    loading: false,
    showCrud: true,
  },
);

const emit = defineEmits<{
  "update:model": [modelId: string];
  "update:preset": [payload: { modelId: string; presetId: string }];
  "create-preset": [modelId: string];
  "edit-preset": [payload: { modelId: string; presetId: string }];
  "delete-preset": [payload: { modelId: string; presetId: string }];
}>();

const selectedModelItem = computed<CatalogTreeItem | null>(
  () =>
    props.tree.find((item) => item.model.model_id === props.modelId) ?? null,
);

const presets = computed<ModelPreset[]>(() =>
  resolvePresetsForModel(props.tree, props.modelId),
);

const modelOptions = computed(() =>
  props.tree.map((item) => ({
    value: item.model.model_id,
    label: item.model.model_id,
    status: modelVersionLabel(item.model),
    selectable: isModelRenderable(item.model),
    presetCount: item.presets.length,
  })),
);

const emptyPresetHint = computed(() => {
  if (!props.modelId) return "请先选择模型。";
  return "该模型下还没有预设，请先新建一个预设后再生成。";
});

function selectModel(modelId: string) {
  if (props.disabled || modelId === props.modelId) return;
  emit("update:model", modelId);
}

function selectPreset(presetId: string) {
  if (props.disabled || presetId === props.presetId) return;
  emit("update:preset", { modelId: props.modelId, presetId });
}

function requestCreate() {
  if (props.disabled || !props.modelId) return;
  emit("create-preset", props.modelId);
}

function requestEdit(preset: ModelPreset) {
  if (props.disabled) return;
  emit("edit-preset", { modelId: props.modelId, presetId: preset.preset_id });
}

async function requestDelete(preset: ModelPreset) {
  if (props.disabled) return;
  const guard = resolvePresetDeletionGuard({
    modelId: props.modelId,
    presetId: preset.preset_id,
    presets: presets.value,
  });
  if (!guard.allowed) {
    ElMessage.warning(guard.reason ?? "该预设不可删除。");
    return;
  }
  try {
    await ElMessageBox.confirm(
      `删除预设「${presetDisplayName(preset)}」？该操作不可撤销。`,
      "删除预设",
      { type: "warning", confirmButtonText: "删除", cancelButtonText: "取消" },
    );
  } catch {
    return;
  }
  emit("delete-preset", {
    modelId: props.modelId,
    presetId: preset.preset_id,
  });
}

// ---- 就地试听 ----
const previewingPresetId = ref<string | null>(null);
let previewAudio: HTMLAudioElement | null = null;

function stopPreview() {
  if (previewAudio) {
    previewAudio.pause();
    previewAudio.src = "";
    previewAudio = null;
  }
  previewingPresetId.value = null;
}

function togglePreview(preset: ModelPreset) {
  if (previewingPresetId.value === preset.preset_id) {
    stopPreview();
    return;
  }
  stopPreview();
  const url = getPresetAudioUrl(props.modelId, preset.preset_id);
  const audio = new Audio(url);
  previewAudio = audio;
  previewingPresetId.value = preset.preset_id;
  audio.addEventListener(
    "ended",
    () => {
      if (previewAudio !== audio) return;
      stopPreview();
    },
    { once: true },
  );
  audio.addEventListener(
    "error",
    () => {
      if (previewAudio !== audio) return;
      ElMessage.error("试听失败：参考音频不可读取。");
      stopPreview();
    },
    { once: true },
  );
  void audio.play().catch(() => {
    if (previewAudio !== audio) return;
    ElMessage.error("试听失败：无法播放参考音频。");
    stopPreview();
  });
}

onBeforeUnmount(stopPreview);
</script>

<template>
  <div class="space-y-3">
    <!-- 一级：模型 -->
    <div class="flex items-end gap-2">
      <div class="flex flex-col gap-1.5">
        <label class="text-[15px] font-semibold text-foreground">模型</label>
        <el-select
          :model-value="modelId"
          :disabled="disabled || loading"
          :placeholder="mixedModel ? '多个模型' : '选择模型'"
          size="default"
          class="!w-min"
          style="min-width: 200px"
          filterable
          @update:model-value="selectModel"
        >
          <el-option
            v-for="opt in modelOptions"
            :key="opt.value"
            :value="opt.value"
            :label="`${opt.label} · ${opt.status}`"
            :disabled="!opt.selectable"
          >
            <div class="flex w-full items-center justify-between gap-3">
              <span class="truncate">{{ opt.label }}</span>
              <span
                class="shrink-0 text-[11px]"
                :class="opt.selectable ? 'text-muted-fg' : 'text-warning'"
              >
                {{ opt.status }} · {{ opt.presetCount }} 预设
              </span>
            </div>
          </el-option>
        </el-select>
      </div>
      <el-tooltip
        v-if="props.showCrud"
        content="在当前模型下新建预设"
        placement="top"
        :disabled="Boolean(modelId)"
      >
        <el-button
          size="default"
          :disabled="disabled || !modelId"
          @click="requestCreate"
        >
          + 新建预设
        </el-button>
      </el-tooltip>
    </div>

    <!-- 二级：该模型归属的预设 -->
    <div class="flex flex-col gap-1.5">
      <div class="flex items-center justify-between">
        <label class="text-[15px] font-semibold text-foreground">预设</label>
        <span class="text-[11px] text-muted-fg">{{ presets.length }} 个</span>
      </div>

      <div
        v-if="loading"
        class="rounded border border-border/60 bg-muted/20 px-3 py-2 text-xs text-muted-fg"
      >
        正在加载模型预设…
      </div>

      <div
        v-else-if="presets.length === 0"
        class="rounded border border-dashed border-border/60 px-3 py-2 text-xs text-muted-fg"
      >
        {{ emptyPresetHint }}
      </div>

      <ul
        v-else
        class="flex max-h-[260px] flex-col gap-1 overflow-y-auto scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent"
        :class="disabled ? 'pointer-events-none opacity-60' : ''"
      >
        <li
          v-for="preset in presets"
          :key="preset.preset_id"
          class="group flex min-w-0 items-center gap-2 rounded border px-2 py-1.5 text-xs transition-colors"
          :class="
            preset.preset_id === presetId
              ? 'border-accent/50 bg-accent/10'
              : 'border-border hover:bg-secondary/60'
          "
          :title="presetReferenceSummary(preset, 80)"
        >
          <button
            type="button"
            class="flex min-w-0 flex-1 cursor-pointer items-center gap-2 rounded text-left focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-accent"
            :aria-pressed="preset.preset_id === presetId && !mixedPreset"
            :disabled="disabled"
            @click="selectPreset(preset.preset_id)"
          >
            <span class="flex max-w-[46%] shrink-0 items-center gap-1.5">
              <span class="inline-flex items-center gap-1 truncate font-semibold">
                <Icon
                  v-if="preset.preset_id === presetId && !mixedPreset"
                  icon="uil:check"
                  width="12"
                  height="12"
                  class="shrink-0"
                />
                {{ presetDisplayName(preset) }}
              </span>
              <span
                v-if="preset.emotion_label"
                class="shrink-0 rounded bg-secondary px-1 text-[10px] leading-4 text-muted-fg"
              >
                {{ preset.emotion_label }}
              </span>
              <span
                v-if="preset.is_default"
                class="shrink-0 rounded bg-accent/15 px-1 text-[10px] leading-4 text-muted-fg"
              >
                默认
              </span>
            </span>

            <span class="flex min-w-0 flex-1 items-center gap-2 text-muted-fg">
              <span class="shrink-0 text-[11px] tabular-nums">
                {{ formatPresetDuration(preset.speaker_audio_duration_ms) }}
              </span>
              <span class="truncate">{{
                presetReferenceSummary(preset, 28)
              }}</span>
            </span>
          </button>

          <span
            class="flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100 group-focus-within:opacity-100"
            :class="{ 'opacity-100': preset.preset_id === presetId }"
            @click.stop
          >
            <button
              type="button"
              class="rounded border border-border px-1 text-[11px] leading-[18px] transition-colors hover:bg-secondary"
              :aria-label="
                previewingPresetId === preset.preset_id ? '停止试听' : '试听'
              "
              @click="togglePreview(preset)"
            >
              {{ previewingPresetId === preset.preset_id ? "■" : "▶" }}
            </button>
            <button
              v-if="props.showCrud"
              type="button"
              class="rounded border border-border px-1 text-[11px] leading-[18px] transition-colors hover:bg-secondary"
              aria-label="编辑预设"
              @click="requestEdit(preset)"
            >
              编辑
            </button>
            <button
              v-if="props.showCrud"
              type="button"
              class="rounded border border-border px-1 text-[11px] leading-[18px] text-destructive/90 transition-colors hover:bg-destructive/10"
              aria-label="删除预设"
              @click="requestDelete(preset)"
            >
              删除
            </button>
          </span>
        </li>
      </ul>
    </div>

    <p
      v-if="selectedModelItem && !isModelRenderable(selectedModelItem.model)"
      class="rounded border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-muted-fg"
    >
      当前模型状态为「{{
        modelVersionLabel(selectedModelItem.model)
      }}」，无法用于生成。
    </p>
  </div>
</template>
