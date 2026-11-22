<script setup lang="ts">
import { computed } from "vue";

const props = withDefaults(
  defineProps<{
    projectId: string | null;
    saveRevision: number;
    dirty: boolean;
    readOnly: boolean;
    lastSaveStale?: boolean;
    lifecycleState?: string;
    targetPath?: string | null;
  }>(),
  {
    lastSaveStale: false,
    lifecycleState: "idle",
    targetPath: null,
  },
);

const statusBadge = computed(() => {
  if (props.lifecycleState === "saving") {
    return { label: "正在保存", toneClass: "border-blue-400/30 bg-blue-50 text-blue-600 dark:bg-blue-900/20 dark:text-blue-400" };
  }
  if (props.lifecycleState === "opening") {
    return { label: "正在打开", toneClass: "border-blue-400/30 bg-blue-50 text-blue-600 dark:bg-blue-900/20 dark:text-blue-400" };
  }
  if (props.readOnly) {
    return { label: "只读降级", toneClass: "border-red-400/30 bg-red-50 text-red-600 dark:bg-red-900/20 dark:text-red-400" };
  }
  if (props.dirty) {
    return { label: "未保存", toneClass: "border-amber-400/30 bg-amber-50 text-amber-700 dark:bg-amber-900/20 dark:text-amber-300" };
  }
  if (props.projectId) {
    return { label: "已保存", toneClass: "border-emerald-400/30 bg-emerald-50 text-emerald-700 dark:bg-emerald-900/20 dark:text-emerald-300" };
  }
  return { label: "未绑定项目", toneClass: "border-border bg-muted/40 text-muted-fg" };
});
</script>

<template>
  <div class="flex items-center gap-2 text-xs text-muted-fg" :title="targetPath || undefined">
    <span class="font-medium text-foreground truncate max-w-[180px]">
      {{ projectId || "未命名项目" }}
    </span>
    <span class="tabular-nums">rev {{ saveRevision }}</span>
    <span class="rounded border px-1.5 py-0.5 text-[11px] font-medium leading-none" :class="statusBadge.toneClass">
      {{ statusBadge.label }}
    </span>
    <span
      v-if="lastSaveStale"
      class="rounded border border-amber-400/30 bg-amber-50 px-1.5 py-0.5 text-[11px] text-amber-700 dark:bg-amber-900/20 dark:text-amber-300"
    >
      捕获后有新变更
    </span>
  </div>
</template>
