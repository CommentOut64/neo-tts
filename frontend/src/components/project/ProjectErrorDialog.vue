<script setup lang="ts">
import { computed } from "vue";
import type { ProjectError } from "@/types/projects";

const props = defineProps<{
  error: ProjectError | null;
}>();

const emit = defineEmits<{
  dismiss: [];
  retry: [];
  "save-as": [];
}>();

const guidance = computed(() => {
  if (!props.error) return "";
  switch (props.error.code) {
    case "READ_ONLY_DEGRADED":
      return "当前工程处于只读降级状态，不能覆盖原 .neo 文件，可选择另存为新路径。";
    case "STALE_CAPTURE":
      return "捕获保存期间后台状态发生了变化，请重试保存。";
    case "ACTIVE_JOB_CONFLICT":
      return "后台仍有渲染或推理任务正在运行，请先暂停/等待完成后再切换项目。";
    case "DRAFT_FLUSH_FAILED":
      return "局部草稿落盘失败，请检查并重试保存。";
    default:
      return "请根据下方诊断信息处理后重试。";
  }
});
</script>

<template>
  <el-dialog
    :model-value="Boolean(error)"
    title="项目操作失败"
    width="460px"
    :close-on-click-modal="true"
    @close="emit('dismiss')"
  >
    <div v-if="error" class="space-y-3 text-xs leading-5">
      <p class="text-sm font-medium text-foreground">{{ error.message }}</p>
      <p class="text-muted-fg">{{ guidance }}</p>
      <div class="rounded border border-border bg-muted/30 p-2.5 font-mono text-[11px] space-y-1">
        <div>code: {{ error.code }}</div>
        <div>phase: {{ error.phase }} · action: {{ error.action }}</div>
        <div v-if="error.request_id">request_id: {{ error.request_id }}</div>
      </div>
    </div>
    <template #footer>
      <div class="flex justify-end gap-2">
        <el-button size="small" @click="emit('dismiss')">关闭</el-button>
        <el-button
          v-if="error?.code === 'READ_ONLY_DEGRADED'"
          size="small"
          type="primary"
          @click="emit('save-as')"
        >
          另存为新项目
        </el-button>
        <el-button
          v-else-if="error?.retryable"
          size="small"
          type="primary"
          @click="emit('retry')"
        >
          重试
        </el-button>
      </div>
    </template>
  </el-dialog>
</template>
