<script setup lang="ts">
import type { AppError, ErrorAction } from "@/types/errors";
import type { ErrorContext } from "@/utils/appError";
import ErrorDetailsPanel from "./ErrorDetailsPanel.vue";

withDefaults(
  defineProps<{
    error: AppError | null;
    context?: ErrorContext;
  }>(),
  {
    context: () => ({}),
  },
);

const emit = defineEmits<{
  dismiss: [];
  action: [action: ErrorAction];
}>();
</script>

<template>
  <el-dialog
    :model-value="Boolean(error)"
    title="操作失败"
    width="520px"
    :close-on-click-modal="true"
    :lock-scroll="false"
    @close="emit('dismiss')"
  >
    <ErrorDetailsPanel
      v-if="error"
      :error="error"
      :context="context"
      @action="emit('action', $event)"
    />
    <template #footer>
      <div class="flex justify-end">
        <el-button size="small" @click="emit('dismiss')">关闭</el-button>
      </div>
    </template>
  </el-dialog>
</template>
