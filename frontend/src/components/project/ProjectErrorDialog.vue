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

const ACTION_LABELS: Record<string, string> = {
  wait_or_cancel_job: "请先暂停、取消或等待当前渲染任务结束",
  retry: "请稍后点击“重试”再次执行",
  save_as_or_resolve_model: "请选择“另存为新项目”或安装匹配的模型权重",
  choose_path: "请重新选择有效的 .neo 工程路径",
  choose_name: "请关闭提示后，使用其他工程名称重新重命名",
  save_first: "请先保存当前工程，再执行重命名",
  refresh_state: "请刷新当前工程状态后重试",
  fix_request: "请修改工程名称后重试",
  repair_project: "工程文件可能已损坏，请检查或更换工程文件",
  view_logs: "请查看应用日志定位详细异常",
};

const actionSummary = computed(() => {
  if (!props.error?.action) return "";
  return ACTION_LABELS[props.error.action] ?? props.error.action;
});

const guidance = computed(() => {
  if (!props.error) return "";
  switch (props.error.code) {
    case "READ_ONLY_DEGRADED":
      return "当前工程处于只读降级状态，不能覆盖原 .neo 文件，可选择另存为新路径。";
    case "STALE_CAPTURE":
      return "捕获保存期间后台状态发生了变化，请重试保存。";
    case "ACTIVE_JOB_CONFLICT":
      return "后台仍有渲染或推理任务正在运行，请先暂停、取消或等待完成后再切换工程。";
    case "NEO_WRITE_BUSY":
    case "NEO_TARGET_BUSY":
      return "工程文件当前正忙（可能正在渲染或写入），请等待当前操作完成后重试。";
    case "DRAFT_FLUSH_FAILED":
      return "局部草稿落盘失败，请检查并重试保存。";
    case "NEO_NOT_FOUND":
      return "未找到目标工程文件，请确认文件未被移动或删除。";
    case "PROJECT_RENAME_CONFLICT":
      return "同目录已存在该名称的工程，请使用其他名称。原工程文件名保持不变。";
    case "PROJECT_NOT_SAVED":
      return "当前工程尚未保存，请先保存为 .neo 文件，再修改文件名。";
    case "PROJECT_TARGET_CHANGED":
      return "当前工程路径已经变化，请刷新状态后重新操作。";
    case "PROJECT_INVALID_NAME":
      return "工程名称无效，请避免保留名称、特殊字符、末尾空格或句点。";
    default:
      return actionSummary.value || "请根据下方诊断信息处理后重试。";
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
      <p v-if="actionSummary" class="text-xs font-medium text-foreground/85">
        建议操作：{{ actionSummary }}
      </p>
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
