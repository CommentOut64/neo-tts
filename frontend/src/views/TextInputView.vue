<script setup lang="ts">
import { onActivated, onMounted } from "vue";

import TextInputArea from "@/components/text-input/TextInputArea.vue";
import SegmentPreviewList from "@/components/text-input/SegmentPreviewList.vue";
import SendToWorkspaceBar from "@/components/text-input/SendToWorkspaceBar.vue";
import GlobalParameterPanel from "@/components/workspace/parameter-panel/GlobalParameterPanel.vue";
import { deleteModelPreset } from "@/api/modelCatalog";
import { useGlobalInitConfig } from "@/composables/useGlobalInitConfig";
import { useErrorPresenter } from "@/composables/useErrorPresenter";
import { useInputDraft, type InputTextLanguage } from "@/composables/useInputDraft";
import { useStandardizationPreview } from "@/composables/useStandardizationPreview";
import { ElMessage } from "element-plus";

const { presentError } = useErrorPresenter();
const { text, textLanguage } = useInputDraft();
const {
  segments,
  totalSegments,
  isLoading,
  isLoadingMore,
  errorMessage,
  analysisStage,
  hasMore,
  loadMore,
} = useStandardizationPreview(text, textLanguage);

const globalConfig = useGlobalInitConfig();
const { config } = globalConfig;

function handleTextLanguageChange(nextLanguage: InputTextLanguage) {
  globalConfig.updateTextLanguage(nextLanguage);
}

function handleModelChange(modelId: string) {
  globalConfig.selectModel(modelId);
}

function handlePresetChange(payload: { modelId: string; presetId: string }) {
  globalConfig.selectPreset(payload.modelId, payload.presetId);
}

function handleParam(payload: { field: string; value: number }) {
  globalConfig.updateParam(
    payload.field as
      | "speed"
      | "temperature"
      | "top_p"
      | "top_k"
      | "noise_scale"
      | "pause_length",
    payload.value,
  );
}

function handlePresetSaved() {
  void globalConfig.hydrateCatalogAndConfig({ force: true });
}

async function handleDeletePreset(payload: {
  modelId: string;
  presetId: string;
}) {
  try {
    await deleteModelPreset(payload.modelId, payload.presetId);
  } catch (error) {
    presentError(error, { operation: "删除预设", surface: "toast" });
    return;
  }
  ElMessage.success("预设已删除。");
  await globalConfig.hydrateCatalogAndConfig({ force: true });
}

onMounted(() => {
  void globalConfig.hydrateCatalogAndConfig();
});

onActivated(() => {
  void globalConfig.hydrateCatalogAndConfig({ force: true });
});
</script>

<template>
  <div
    class="max-w-[1440px] mx-auto px-4 lg:px-8 py-6 h-[calc(100vh-3.5rem)] flex flex-col md:flex-row gap-6"
  >
    <!-- 左栏：与语音合成完全一致的项目默认配置栏 -->
    <aside
      class="w-full md:w-[35%] lg:w-[30%] md:max-h-[calc(100vh-6.5rem)] md:overflow-y-auto space-y-5 scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent pr-1"
    >
      <GlobalParameterPanel
        :tree="globalConfig.catalogTree.value"
        :model-id="config.model_id"
        :preset-id="config.preset_id"
        :speed="config.speed"
        :temperature="config.temperature"
        :top-p="config.top_p"
        :top-k="config.top_k"
        :noise-scale="config.noise_scale"
        :pause-length="config.pause_length"
        :loading="globalConfig.isLoadingCatalog.value"
        :show-pause="true"
        @update:model="handleModelChange"
        @update:preset="handlePresetChange"
        @update:param="handleParam"
        @apply-preset-defaults="globalConfig.applyPresetDefaults()"
        @preset-saved="handlePresetSaved"
        @delete-preset="handleDeletePreset"
      />
    </aside>

    <!-- 右栏：输入文本 + 切分预览 + 动作条 -->
    <main
      class="w-full md:w-[65%] lg:w-[70%] flex flex-col min-w-0 min-h-0 overflow-hidden relative gap-3"
    >
      <TextInputArea class="w-full shrink-0" />

      <SegmentPreviewList
        class="flex-1 min-h-[120px]"
        :text="text"
        :segments="segments"
        :total-segments="totalSegments"
        :is-loading="isLoading"
        :is-loading-more="isLoadingMore"
        :error-message="errorMessage"
        :analysis-stage="analysisStage"
        :has-more="hasMore"
        :load-more="loadMore"
      />

      <SendToWorkspaceBar
        class="shrink-0"
        :text-language="textLanguage"
        @update:text-language="handleTextLanguageChange"
      />
    </main>
  </div>
</template>
