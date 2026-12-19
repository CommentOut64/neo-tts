<script setup lang="ts">
import { computed } from "vue";
import { ElMessage } from "element-plus";
import type { AppError, ErrorAction } from "@/types/errors";
import { buildDiagnosticText, formatAppError, type ErrorContext } from "@/utils/appError";
import { resolveErrorCopy } from "@/utils/errorCatalog";

const props = withDefaults(
  defineProps<{
    error: AppError;
    context?: ErrorContext;
    compact?: boolean;
  }>(),
  {
    context: () => ({}),
    compact: false,
  },
);

const emit = defineEmits<{
  action: [action: ErrorAction];
}>();

const formatted = computed(() => formatAppError(props.error, props.context));
const copy = computed(() => resolveErrorCopy(props.error));
const visibleActions = computed(() =>
  copy.value.actions.filter((action) => action !== "copy_diagnostics"),
);

const ACTION_LABELS: Record<string, string> = {
  retry: "重试",
  use_auto: "切换为自动语言",
  select_model: "重新选择模型",
  select_reference: "重新选择参考音频",
  refresh_reference: "刷新参考特征",
  install_resource: "安装资源",
  open_logs: "打开日志",
  view_logs: "查看日志",
  save_as: "另存为",
  save_as_or_resolve_model: "另存为或更换模型",
  wait_or_cancel_job: "等待或取消任务",
  refresh_state: "刷新状态",
  choose_path: "选择工程路径",
  choose_name: "修改名称",
  choose_directory: "选择目录",
  save_first: "先保存工程",
  fix_request: "修正输入",
  repair_project: "修复工程",
  retry_or_check_disk: "检查磁盘后重试",
  retry_or_discard_draft: "重试或放弃草稿",
  refresh_recent: "刷新最近项目",
  update_audio: "先更新音频",
  restart_app: "重启应用",
  copy_diagnostics: "复制诊断信息",
  dismiss: "关闭",
};

function actionLabel(action: ErrorAction): string {
  return ACTION_LABELS[action] ?? action;
}

async function copyDiagnostics() {
  const text = buildDiagnosticText(props.error, props.context);
  try {
    await navigator.clipboard.writeText(text);
    ElMessage.success("诊断信息已复制");
  } catch {
    ElMessage.warning("复制失败，请手动选择详情文本");
  }
}
</script>

<template>
  <div class="error-details space-y-3 text-xs leading-5">
    <div>
      <p class="text-sm font-medium text-foreground">{{ formatted.title }}</p>
      <p class="mt-1 text-muted-fg">{{ formatted.summary }}</p>
      <p class="mt-1 text-foreground/85">{{ formatted.suggestion }}</p>
    </div>

    <div v-if="formatted.locationLabel" class="text-muted-fg">
      位置：{{ formatted.locationLabel }}
    </div>

    <details v-if="!compact" class="rounded border border-border bg-muted/30 p-2.5">
      <summary class="cursor-pointer font-medium text-foreground/85">
        技术详情（便于排查）
      </summary>
      <div class="mt-2 space-y-1 font-mono text-[11px] text-muted-fg">
        <div>code: {{ error.domain }}:{{ error.code }}</div>
        <div>severity: {{ error.severity }} · retryable: {{ error.retryable }}</div>
        <div v-if="formatted.stageLabel">phase: {{ formatted.stageLabel }}</div>
        <div v-if="error.http_status != null">http: {{ error.http_status }}</div>
        <div v-if="formatted.traceId">trace: {{ formatted.traceId }}</div>
        <div v-if="error.request_id">request_id: {{ error.request_id }}</div>
        <div v-if="error.job_id">job_id: {{ error.job_id }}</div>
        <div v-if="error.segment_id">segment_id: {{ error.segment_id }}</div>
        <div v-if="error.edge_id">edge_id: {{ error.edge_id }}</div>
        <div v-for="(value, key) in error.details" :key="key">{{ key }}: {{ value }}</div>
      </div>
    </details>

    <div class="flex flex-wrap items-center gap-2 pt-1">
      <el-button size="small" @click="copyDiagnostics">复制诊断信息</el-button>
      <el-button
        v-for="action in visibleActions"
        :key="action"
        size="small"
        :type="action === 'retry' || action === 'update_audio' ? 'primary' : 'default'"
        @click="emit('action', action)"
      >
        {{ actionLabel(action) }}
      </el-button>
    </div>
  </div>
</template>
