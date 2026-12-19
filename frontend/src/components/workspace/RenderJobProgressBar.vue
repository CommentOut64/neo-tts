<script setup lang="ts">
import { computed } from "vue";
import { Loading } from "@element-plus/icons-vue";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { ElProgress, ElButton, ElMessage, ElIcon } from "element-plus";
import { resolveJobProgressView } from "@/utils/jobLifecycle";
import {
  getPrimaryRenderActionKind,
  getPrimaryRenderActionLabel,
} from "./renderJobControls";

const { currentRenderJob, isResumingCheckpoint, pauseJob, cancelJob, resumeJob, dismissFailedJob } = useRuntimeState();
const editor = useWorkspaceEditor();

const view = computed(() => resolveJobProgressView(currentRenderJob.value));
const progressPercent = computed(() => view.value.percent);
const statusMessage = computed(() => view.value.message);
const showProgressBar = computed(() => view.value.showProgressBar);
const showSpinner = computed(() =>
  ["model", "reference", "language", "compose", "commit"].includes(view.value.mode),
);

function onPause() {
  if (currentRenderJob.value?.status !== "paused") {
    void pauseJob();
  }
}

async function onResume() {
  try {
    if (editor.activePausedCheckpoint.value) {
      const ok = await editor.resumeCheckpoint();
      if (!ok && editor.lastError.value) {
        ElMessage.error(editor.lastError.value);
      }
      return;
    }
    await resumeJob();
  } catch (error) {
    ElMessage.error(`继续生成失败：${error instanceof Error ? error.message : String(error)}`);
  }
}

const primaryActionKind = computed(() =>
  getPrimaryRenderActionKind(currentRenderJob.value?.status),
);

const primaryActionLabel = computed(() =>
  getPrimaryRenderActionLabel(currentRenderJob.value?.status),
);

function onPrimaryAction() {
  if (primaryActionKind.value === "resume") {
    onResume();
    return;
  }
  onPause();
}

function onCancel() {
  void cancelJob();
}

function onDismissFailed() {
  dismissFailedJob();
}
</script>

<template>
  <div
    class="h-16 w-full shrink-0 bg-accent/10 border border-accent rounded-card shadow-card px-4 flex items-center gap-4"
  >
    <div class="flex-1 flex flex-col gap-1 pr-6">
      <div
        class="flex justify-between items-center text-sm font-semibold text-accent-fg"
      >
        <span class="flex items-center gap-2">
          <ElIcon v-if="showSpinner" class="is-loading">
            <Loading />
          </ElIcon>
          <span>{{ statusMessage }}</span>
        </span>
        <span v-if="showProgressBar">{{ progressPercent }}%</span>
      </div>
      <el-progress
        v-if="showProgressBar"
        class="render-job-progress"
        :percentage="progressPercent"
        :show-text="false"
        status="success"
        stroke-linecap="round"
        :stroke-width="8"
      />
    </div>

    <!-- Job Controls -->
    <div v-if="view.mode !== 'failed'" class="flex items-center gap-2 shrink-0 border-l border-border pl-4">
      <el-button
        :type="primaryActionKind === 'resume' ? 'success' : 'warning'"
        plain
        size="small"
        :loading="isResumingCheckpoint"
        :disabled="isResumingCheckpoint"
        @click="onPrimaryAction"
      >
        {{ primaryActionLabel }}
      </el-button>
      <el-button type="danger" plain size="small" :disabled="isResumingCheckpoint" @click="onCancel"
        >取消</el-button
      >
    </div>
    <div v-else-if="view.mode === 'failed'" class="flex items-center gap-2 shrink-0 border-l border-border pl-4">
      <el-button size="small" plain @click="onDismissFailed">关闭</el-button>
    </div>
  </div>
</template>

<style scoped>
.render-job-progress :deep(.el-progress-bar__inner) {
  transition: width 0.45s cubic-bezier(0.22, 1, 0.36, 1) !important;
}
</style>
