<script setup lang="ts">
import { computed } from "vue";
import { Warning, Refresh, Back } from "@element-plus/icons-vue";
import { useEditSession } from "@/composables/useEditSession";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { toAppError } from "@/utils/appError";
import ErrorDetailsPanel from "@/components/common/ErrorDetailsPanel.vue";
import type { ErrorAction } from "@/types/errors";

const { initialize, lastInitParams, sessionStatus } = useEditSession();
const { lastRuntimeError } = useRuntimeState();

const appError = computed(() =>
  toAppError(lastRuntimeError.value ?? {
    schema_version: 1,
    code: "CLIENT_UNEXPECTED_ERROR",
    domain: "client",
    phase: null,
    checkpoint: null,
    message: "工作区初始化失败，请返回并重新开始。",
    retryable: false,
    action: "fix_request",
    severity: "error",
    request_id: null,
    job_id: null,
    segment_id: null,
    edge_id: null,
    http_status: null,
    details: {},
  }, { operation: "工作区初始化" }),
);

const canRetry = computed(() => {
  const p = lastInitParams?.value;
  return !!(p && p.raw_text && p.voice_id);
});

async function onRetry() {
  if (!canRetry.value) return;
  await initialize(lastInitParams.value!);
}

function onReset() {
  sessionStatus.value = "empty";
}

function onAction(action: ErrorAction) {
  if (action === "retry") {
    void onRetry();
    return;
  }
  if (action === "refresh_state" || action === "fix_request") {
    onReset();
  }
}
</script>

<template>
  <div class="h-full flex flex-col items-center justify-center p-8">
    <div
      class="max-w-lg w-full bg-card rounded-card shadow-card p-6 flex flex-col text-left border border-border dark:border-transparent animate-fall"
    >
      <div class="flex items-center gap-3 mb-3">
        <div class="w-10 h-10 bg-destructive/10 rounded-full flex items-center justify-center">
          <el-icon class="text-2xl text-destructive"><Warning /></el-icon>
        </div>
        <div>
          <h2 class="text-lg font-bold text-foreground">工作区未能完成初始化</h2>
          <p class="text-xs text-muted-fg">请根据诊断信息处理后重试</p>
        </div>
      </div>

      <ErrorDetailsPanel :error="appError" @action="onAction" />

      <div class="flex items-center gap-3 w-full justify-center mt-4">
        <el-button @click="onReset" :icon="Back"> 返回并重配 </el-button>
        <el-button
          v-if="canRetry"
          type="primary"
          :icon="Refresh"
          @click="onRetry"
        >
          校验并静默重试
        </el-button>
      </div>
    </div>
  </div>
</template>
