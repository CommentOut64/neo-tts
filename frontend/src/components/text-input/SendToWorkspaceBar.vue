<script setup lang="ts">
import { computed } from "vue";
import { useRouter } from "vue-router";
import { Right } from "@element-plus/icons-vue";
import { ElMessage } from "element-plus";

import { useEditSession } from "@/composables/useEditSession";
import { useGlobalInitConfig } from "@/composables/useGlobalInitConfig";
import { useProjectController } from "@/composables/useProjectController";
import { useInputDraft, type InputTextLanguage } from "@/composables/useInputDraft";

const props = defineProps<{
  textLanguage?: InputTextLanguage;
}>();

const emit = defineEmits<{
  "update:textLanguage": [value: InputTextLanguage];
}>();

const router = useRouter();
const draft = useInputDraft();
const editSession = useEditSession();
const projectController = useProjectController();
const globalConfig = useGlobalInitConfig();

const currentLanguage = computed<InputTextLanguage>(
  () => props.textLanguage ?? "auto",
);

const canStart = computed(
  () => !draft.isEmpty.value && globalConfig.canStartGenerate.value,
);

const disabledReason = computed(() => {
  if (draft.isEmpty.value) return "请先输入或导入正文";
  if (!globalConfig.config.value.model_id) return "请先选择模型";
  if (!globalConfig.config.value.preset_id) return "请先选择或新建预设";
  if (!globalConfig.canStartGenerate.value) return "当前模型或预设不可用于生成";
  return null;
});

function handleLanguageChange(value: InputTextLanguage) {
  emit("update:textLanguage", value);
}

function handleStartGenerate() {
  if (!canStart.value) {
    if (disabledReason.value) ElMessage.warning(disabledReason.value);
    return;
  }
  if (projectController.renderJobActive.value) {
    ElMessage.warning("后台渲染任务进行中，请先暂停或取消后再开始生成");
    return;
  }
  if (editSession.sessionStatus.value === "ready") {
    if (projectController.readOnly.value) {
      ElMessage.warning("当前项目为只读降级状态，不能结束或重建，请先另存为或新建项目");
      return;
    }
    draft.requestRebuildHandoff();
  }
  // 「开始生成」直达工作区并启动首次渲染
  globalConfig.requestAutoStartGenerate();
  void router.push("/workspace");
}
</script>

<template>
  <div
    class="flex items-center justify-between gap-4 bg-card rounded-card shadow-card py-3 px-5 border border-border dark:border-transparent animate-fall"
  >
    <!-- 最左侧：文本语言 -->
    <div class="flex min-w-0 items-center gap-2">
      <label class="whitespace-nowrap text-[13px] font-semibold text-foreground">
        文本语言
      </label>
      <el-select
        :model-value="currentLanguage"
        size="small"
        class="w-min! min-w-[70px]"
        @update:model-value="handleLanguageChange"
      >
        <el-option value="auto" label="自动" />
        <el-option value="zh" label="中文" />
        <el-option value="en" label="英文" />
        <el-option value="ja" label="日文" />
      </el-select>
    </div>

    <el-button
      type="primary"
      class="min-w-[140px] shrink-0 shadow-sm"
      :disabled="!canStart"
      :title="disabledReason ?? undefined"
      @click="handleStartGenerate"
    >
      开始生成
      <el-icon class="ml-2"><Right /></el-icon>
    </el-button>
  </div>
</template>

<!-- <style scoped>
:deep(.el-select__placeholder),
:deep(.el-select__input) {
  text-align: center;
}
</style> -->
