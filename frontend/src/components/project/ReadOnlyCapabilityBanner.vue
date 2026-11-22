<script setup lang="ts">
import { computed } from "vue";
import type { ProjectCapability } from "@/types/projects";
import ModelResolutionStatusPanel from "./ModelResolutionStatusPanel.vue";

const props = withDefaults(
  defineProps<{
    capability: ProjectCapability;
    modelResolutionStatus: string;
    diagnostics?: Record<string, unknown> | null;
  }>(),
  {
    diagnostics: null,
  },
);

const isDegraded = computed(
  () =>
    !props.capability.edit ||
    props.modelResolutionStatus === "read_only_degraded" ||
    props.modelResolutionStatus === "incompatible",
);

const allowedActions = computed(() => {
  const items: string[] = [];
  if (props.capability.play) items.push("试听播放");
  if (props.capability.export) items.push("导出音频");
  items.push("另存为副本");
  return items.join(" / ");
});
</script>

<template>
  <div
    v-if="isDegraded"
    class="rounded-md border border-red-400/40 bg-red-50/90 px-3 py-2 text-xs text-red-900 dark:border-red-500/30 dark:bg-red-950/40 dark:text-red-200"
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <ModelResolutionStatusPanel :status="modelResolutionStatus" :diagnostics="diagnostics" />
      <span class="text-[11px] opacity-85">
        允许: {{ allowedActions }}；已禁用编辑、参数提交、重渲染与原路径覆盖保存
      </span>
    </div>
  </div>
</template>
