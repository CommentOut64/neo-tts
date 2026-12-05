<script setup lang="ts">
import { computed } from "vue";

const props = withDefaults(
  defineProps<{
    status: string;
    diagnostics?: Record<string, unknown> | null;
  }>(),
  {
    diagnostics: null,
  },
);

const statusLabel = computed(() => {
  if (props.diagnostics?.code === "MODEL_IDENTITY_UNVERIFIED") return "历史模型身份无法验证（只读，可播放、导出和另存归档副本）";
  if (props.status === "incompatible") return "工程版本/模型不兼容";
  if (props.status === "read_only_degraded") return "只读降级（仅保留可读能力）";
  return "模型匹配正常";
});

const diagnosticCode = computed(() =>
  props.diagnostics && typeof props.diagnostics.code === "string" ? props.diagnostics.code : null,
);

const diagnosticMessage = computed(() =>
  props.diagnostics && typeof props.diagnostics.message === "string" ? props.diagnostics.message : null,
);

const modelSummary = computed(() => {
  const identity =
    props.diagnostics && typeof props.diagnostics.model_identity === "object" && props.diagnostics.model_identity
      ? (props.diagnostics.model_identity as Record<string, unknown>)
      : null;
  const modelId =
    (props.diagnostics && typeof props.diagnostics.model_id === "string" ? props.diagnostics.model_id : null) ??
    (identity && typeof identity.model_id === "string" ? identity.model_id : null);
  const modelRevision = identity && typeof identity.model_revision === "string" ? identity.model_revision : null;
  if (!modelId) return null;
  return modelRevision ? `${modelId} (${modelRevision})` : modelId;
});
</script>

<template>
  <div v-if="status !== 'exact' || diagnosticCode || diagnosticMessage" class="flex flex-wrap items-center gap-2 text-xs">
    <span class="font-medium">{{ statusLabel }}</span>
    <span v-if="diagnosticCode" class="rounded bg-black/5 px-1.5 py-0.5 font-mono text-[11px] dark:bg-white/10">
      {{ diagnosticCode }}
    </span>
    <span v-if="modelSummary" class="text-muted-fg">模型: {{ modelSummary }}</span>
    <span v-if="diagnosticMessage" class="text-muted-fg">{{ diagnosticMessage }}</span>
  </div>
</template>
