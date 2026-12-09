<script setup lang="ts">
import type { AppError, ErrorAction } from "@/types/errors";
import type { ErrorContext } from "@/utils/appError";
import ErrorDetailsPanel from "./ErrorDetailsPanel.vue";

withDefaults(
  defineProps<{
    error: AppError | null;
    context?: ErrorContext;
    dismissible?: boolean;
  }>(),
  {
    context: () => ({}),
    dismissible: true,
  },
);

const emit = defineEmits<{
  dismiss: [];
  action: [action: ErrorAction];
}>();
</script>

<template>
  <div
    v-if="error"
    class="rounded-card border border-destructive/30 bg-destructive/5 p-3"
    role="alert"
  >
    <ErrorDetailsPanel
      :error="error"
      :context="context"
      compact
      @action="emit('action', $event)"
    />
    <button
      v-if="dismissible"
      type="button"
      class="mt-2 text-[11px] text-muted-fg hover:text-foreground"
      @click="emit('dismiss')"
    >
      收起提示
    </button>
  </div>
</template>
