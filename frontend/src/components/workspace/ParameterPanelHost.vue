<script setup lang="ts">
import { computed } from "vue";

import { useParameterPanel } from "@/composables/useParameterPanel";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useSegmentStore } from "@/composables/useSegmentStore";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
import type { VoiceProfile } from "@/types/tts";

import BatchParameterPanel from "./BatchParameterPanel.vue";
import EdgeParameterPanel from "./EdgeParameterPanel.vue";
import SegmentParameterPanel from "./SegmentParameterPanel.vue";
import SessionParameterPanel from "./SessionParameterPanel.vue";

const props = defineProps<{
  voices: VoiceProfile[];
}>();

const panel = useParameterPanel();
const segmentStore = useSegmentStore();
const projectCapability = useProjectCapability();
const workspaceProcessing = useWorkspaceProcessing();

const scope = computed(() => panel.scopeContext.value.scope);
const isReadOnlyProject = computed(() => projectCapability.readOnly.value);
const isLocked = computed(() => workspaceProcessing.isInteractionLocked.value || isReadOnlyProject.value);

const scopeHeading = computed(() => {
  if (scope.value === "segment") {
    return "当前选中段参数";
  }
  if (scope.value === "batch") {
    return `多段批量参数 (${panel.scopeContext.value.segmentIds.length} 段)`;
  }
  if (scope.value === "edge") {
    return "段间停顿与边界策略";
  }
  return "项目默认配置";
});
</script>

<template>
  <div
    class="space-y-5 w-full h-full overflow-y-auto scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent"
  >
    <div class="relative space-y-4">
      <div class="flex items-center justify-between border-b border-border/70 pb-2 text-xs text-muted-fg">
        <span class="font-medium text-foreground">{{ scopeHeading }}</span>
        <span
          v-if="segmentStore.hasPendingChanges.value && scope !== 'edge'"
          class="rounded bg-amber-500/15 px-2 py-0.5 text-[11px] text-amber-600 dark:text-amber-400"
        >
          有待生成更改 · 点击下方按钮更新音频
        </span>
      </div>

      <div
        class="space-y-5"
        :class="isLocked ? 'pointer-events-none select-none opacity-75' : ''"
      >
        <SessionParameterPanel v-if="scope === 'session'" :voices="props.voices" />
        <SegmentParameterPanel v-else-if="scope === 'segment'" :voices="props.voices" />
        <BatchParameterPanel v-else-if="scope === 'batch'" :voices="props.voices" />
        <EdgeParameterPanel v-else />
      </div>
    </div>
  </div>
</template>
