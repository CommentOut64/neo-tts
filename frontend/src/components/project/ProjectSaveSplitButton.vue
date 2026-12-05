<script setup lang="ts">
import { computed } from "vue";
import { useProjectController } from "@/composables/useProjectController";

const controller = useProjectController();

const primaryLabel = computed(() =>
  controller.readOnly.value ? "另存为副本" : "保存",
);

function handlePrimaryClick() {
  if (controller.busy.value) {
    return;
  }
  if (controller.readOnly.value) {
    void controller.handleSaveProjectAs();
    return;
  }
  void controller.handleSaveProject();
}
</script>

<template>
  <el-button
    plain
    class="!bg-transparent !transition-all !duration-300 !text-sm !font-medium !px-4 !ml-0 !rounded-md"
    :title="
      controller.readOnly.value
        ? '当前项目为只读降级状态，点击另存为新工程副本'
        : controller.dirty.value
          ? '保存当前修改 (Ctrl+S)'
          : '保存当前工程 (Ctrl+S)'
    "
    :disabled="controller.busy.value"
    @click="handlePrimaryClick"
  >
    {{ primaryLabel }}
  </el-button>
</template>
