<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";

import { getModelCatalogTree, type ModelPreset } from "@/api/modelCatalog";
import { useGlobalInitConfig } from "@/composables/useGlobalInitConfig";
import { useParameterPanel } from "@/composables/useParameterPanel";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { pickDefaultPreset } from "@/features/modelPresetTree";
import type { VoiceProfile } from "@/types/tts";
import { countCustomizedSegments } from "@/utils/workspaceDocKernel";

import GlobalParameterPanel from "./GlobalParameterPanel.vue";
import { MIXED_VALUE } from "./resolveEffectiveParameters";

const props = defineProps<{
  voices: VoiceProfile[];
  title?: string;
  hint?: string;
}>();

const panel = useParameterPanel();
const editor = useWorkspaceEditor();
const globalConfig = useGlobalInitConfig();

const inputsDisabled = computed(
  () =>
    panel.isSubmitting.value ||
    panel.isResolvingVoice.value ||
    panel.resolvedStatus.value !== "ready",
);

const isReadOnly = ref(false);

const scopeStatusMessage = computed(() => {
  if (panel.resolvedStatus.value === "resolving") {
    return "正在同步当前作用域的正式参数，暂时不可编辑。";
  }
  if (panel.resolvedStatus.value === "unresolved") {
    return "当前作用域的正式参数引用暂不可解析，请稍后重试或重新选择范围。";
  }
  return panel.presetTreeError.value;
});

watch(
  () => props.voices,
  (nextVoices) => {
    panel.setVoices(nextVoices);
  },
  { immediate: true, deep: true },
);

onMounted(() => {
  void panel.loadPresetTree(true);
});

const currentIdentity = computed(() => panel.resolveCurrentModelPreset());

const modelId = computed(() => currentIdentity.value.modelId ?? "");
const presetId = computed(() => currentIdentity.value.presetId ?? "");

const mixedModel = computed(
  () => panel.displayValues.value.voiceBinding.model_id === MIXED_VALUE,
);
const mixedPreset = computed(
  () => panel.displayValues.value.voiceBinding.preset_id === MIXED_VALUE,
);
const mixedMask = computed(
  () =>
    panel.displayValues.value.renderProfile.speed === MIXED_VALUE ||
    panel.displayValues.value.renderProfile.temperature === MIXED_VALUE,
);

const customizedSegmentCount = computed(() =>
  countCustomizedSegments(editor.working.value, editor.baseline.value),
);

async function handleModelChange(nextModelId: string) {
  const modelItem = panel.presetTree.value.find(
    (item) => item.model.model_id === nextModelId,
  );
  const target = pickDefaultPreset(nextModelId, modelItem?.presets ?? []);
  if (!target) {
    ElMessage.warning("该模型下没有可用预设，请先新建预设。");
    return;
  }
  await panel.selectModelPreset(nextModelId, target.preset_id);
}

async function handlePresetChange(payload: {
  modelId: string;
  presetId: string;
}) {
  await panel.selectModelPreset(payload.modelId, payload.presetId);
}

function handleParam(payload: { field: string; value: number }) {
  if (payload.field === "pause_length") {
    handleDefaultPause(payload.value);
    return;
  }
  panel.updateRenderProfileField(
    payload.field as "speed" | "temperature" | "top_p" | "top_k" | "noise_scale",
    payload.value,
  );
}

function handleDefaultPause(value: number) {
  if (panel.scopeContext.value.scope !== "session") {
    ElMessage.info("段间停顿请在段与段之间的停顿胶囊上调整。");
    return;
  }
  editor.patchProjectDefaults(
    { defaultPauseDurationSeconds: value },
    { historyLabel: "调整项目默认段间停顿" },
  );
}

function handleGestureStart() {
  panel.beginParameterGesture();
}

function handleGestureEnd() {
  panel.commitParameterGesture();
}

function handleApplyPresetDefaults() {
  const ok = panel.applyPresetDefaultsOfCurrentPreset();
  if (!ok) {
    ElMessage.info("当前预设未提供默认参数，或当前作用域暂不可写。");
  }
}

async function handleDeletePreset(payload: {
  modelId: string;
  presetId: string;
}) {
  const ok = await panel.deletePresetInScope(payload.modelId, payload.presetId);
  if (ok) {
    globalConfig.refreshCatalogTree(panel.presetTree.value);
    ElMessage.success("预设已删除。");
  }
}

async function refreshTree() {
  const tree = await getModelCatalogTree();
  panel.refreshPresetTree(tree);
  globalConfig.refreshCatalogTree(tree);
}

async function handlePresetSaved(payload: {
  preset: ModelPreset;
  mode: "create" | "edit";
}) {
  try {
    await refreshTree();
  } catch {
    // 若目录刷新失败，回退将返回预设写入本地树，避免后续自动选择失败
    const nextTree = panel.presetTree.value.map((item) =>
      item.model.model_id === payload.preset.model_id
        ? {
            ...item,
            presets: [
              ...item.presets.filter(
                (preset) => preset.preset_id !== payload.preset.preset_id,
              ),
              payload.preset,
            ],
          }
        : item,
    );
    panel.refreshPresetTree(nextTree);
    globalConfig.refreshCatalogTree(nextTree);
  }
  const shouldSyncBinding =
    payload.mode === "create" ||
    (payload.mode === "edit" &&
      currentIdentity.value.modelId === payload.preset.model_id &&
      currentIdentity.value.presetId === payload.preset.preset_id);
  if (shouldSyncBinding) {
    // 新建后自动绑定，或编辑当前绑定预设后同步最新 preset_revision
    await panel.selectModelPreset(payload.preset.model_id, payload.preset.preset_id);
  }
}

const projectDefaultsApplyPending = ref(false);

async function handleApplyDefaultsToAll() {
  if (customizedSegmentCount.value === 0) {
    editor.applyDefaultsToAllSegments();
    return;
  }
  projectDefaultsApplyPending.value = true;
  try {
    await ElMessageBox.confirm(
      `将用「项目默认配置」覆盖全部 ${editor.working.value.segments.length} 段，其中 ${customizedSegmentCount.value} 段已有单独的自定义参数，覆盖后这些自定义会被清除。`,
      "应用到全部段",
      {
        type: "warning",
        confirmButtonText: "覆盖并应用",
        cancelButtonText: "取消",
      },
    );
  } catch {
    return;
  } finally {
    projectDefaultsApplyPending.value = false;
  }
  const ok = editor.applyDefaultsToAllSegments();
  if (ok) {
    ElMessage.success("已应用到全部段（可 Ctrl+Z 撤销）。");
  }
}

defineExpose({
  isReadOnly,
});
</script>

<template>
  <div class="space-y-4">
    <p
      v-if="scopeStatusMessage"
      class="mb-1 rounded-card border border-amber-500/30 bg-amber-500/10 px-3 py-2 text-xs text-muted-fg"
    >
      {{ scopeStatusMessage }}
    </p>

    <GlobalParameterPanel
      :tree="panel.presetTree.value"
      :model-id="modelId"
      :preset-id="presetId"
      :speed="
        panel.displayValues.value.renderProfile.speed === MIXED_VALUE
          ? null
          : panel.displayValues.value.renderProfile.speed
      "
      :temperature="
        panel.displayValues.value.renderProfile.temperature === MIXED_VALUE
          ? null
          : panel.displayValues.value.renderProfile.temperature
      "
      :top-p="
        panel.displayValues.value.renderProfile.top_p === MIXED_VALUE
          ? null
          : panel.displayValues.value.renderProfile.top_p
      "
      :top-k="
        panel.displayValues.value.renderProfile.top_k === MIXED_VALUE
          ? null
          : panel.displayValues.value.renderProfile.top_k
      "
      :noise-scale="
        panel.displayValues.value.renderProfile.noise_scale === MIXED_VALUE
          ? null
          : panel.displayValues.value.renderProfile.noise_scale
      "
      :pause-length="editor.projectDefaults.value.defaultPauseDurationSeconds"
      :disabled="inputsDisabled"
      :loading="panel.isLoadingPresetTree.value"
      :mixed-model="mixedModel"
      :mixed-preset="mixedPreset"
      :mixed-mask="mixedMask"
      :show-pause="panel.scopeContext.value.scope === 'session'"
      :show-crud="true"
      :show-apply-preset-defaults="true"
      :apply-preset-defaults-disabled="inputsDisabled"
      @update:model="handleModelChange"
      @update:preset="handlePresetChange"
      @update:param="handleParam"
      @gesture-start="handleGestureStart"
      @gesture-end="handleGestureEnd"
      @apply-preset-defaults="handleApplyPresetDefaults"
      @delete-preset="handleDeletePreset"
      @preset-saved="handlePresetSaved"
    />

    <section
      v-if="panel.scopeContext.value.scope === 'session'"
      class="bg-card rounded-card p-4 shadow-card border border-border dark:border-transparent animate-fall"
    >
      <div class="flex items-start justify-between gap-3">
        <div class="min-w-0">
          <h3 class="text-[13px] font-semibold text-foreground">应用到全部段</h3>
          <p class="mt-1 text-[11px] text-muted-fg">
            将当前「项目默认配置」应用到全部 {{ editor.working.value.segments.length }} 段。
            <template v-if="customizedSegmentCount > 0">
              其中 {{ customizedSegmentCount }} 段已有单独的自定义参数，覆盖后可 Ctrl+Z 撤销。
            </template>
          </p>
        </div>
        <el-button
          size="small"
          plain
          :loading="projectDefaultsApplyPending"
          :disabled="inputsDisabled"
          @click="handleApplyDefaultsToAll"
        >
          应用到全部段
        </el-button>
      </div>
    </section>
  </div>
</template>
