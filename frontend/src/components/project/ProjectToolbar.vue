<script setup lang="ts">
import { onBeforeUnmount, onMounted } from "vue";
import SaveStateIndicator from "./SaveStateIndicator.vue";

const props = withDefaults(
  defineProps<{
    projectId: string | null;
    targetPath?: string | null;
    saveRevision: number;
    dirty: boolean;
    readOnly: boolean;
    busy: boolean;
    lastSaveStale?: boolean;
    lifecycleState?: string;
  }>(),
  {
    targetPath: null,
    lastSaveStale: false,
    lifecycleState: "idle",
  },
);

const emit = defineEmits<{
  new: [];
  open: [];
  save: [];
  "save-as": [];
  close: [];
  "import-legacy": [];
}>();

function handleShortcut(event: KeyboardEvent) {
  if (!(event.ctrlKey || event.metaKey) || event.altKey || props.busy) {
    return;
  }
  const key = event.key.toLowerCase();
  if (key === "s") {
    event.preventDefault();
    if (event.shiftKey) {
      emit("save-as");
    } else if (!props.readOnly) {
      emit("save");
    }
    return;
  }
  if (key === "o" && !event.shiftKey) {
    event.preventDefault();
    emit("open");
  }
}

onMounted(() => {
  window.addEventListener("keydown", handleShortcut);
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleShortcut);
});
</script>

<template>
  <div class="fixed top-14 left-4 right-4 z-20 flex flex-wrap items-center gap-2 rounded-md border border-border bg-background/95 px-3 py-2 shadow-sm backdrop-blur">
    <button type="button" class="rounded border border-border px-2 py-1 text-xs hover:bg-secondary/50 disabled:opacity-50" :disabled="busy" @click="emit('new')">新建</button>
    <button type="button" class="rounded border border-border px-2 py-1 text-xs hover:bg-secondary/50 disabled:opacity-50" :disabled="busy" @click="emit('open')">打开</button>
    <button type="button" class="rounded border border-border px-2 py-1 text-xs hover:bg-secondary/50 disabled:opacity-50" :disabled="busy || readOnly" @click="emit('save')">保存</button>
    <button type="button" class="rounded border border-border px-2 py-1 text-xs hover:bg-secondary/50 disabled:opacity-50" :disabled="busy" @click="emit('save-as')">另存为</button>
    <button type="button" class="rounded border border-border px-2 py-1 text-xs hover:bg-secondary/50 disabled:opacity-50" :disabled="busy" @click="emit('close')">关闭</button>
    <button type="button" class="rounded border border-border px-2 py-1 text-xs hover:bg-secondary/50 disabled:opacity-50" :disabled="busy" @click="emit('import-legacy')">导入旧工程</button>
    <SaveStateIndicator
      class="ml-2"
      :project-id="projectId"
      :target-path="targetPath"
      :save-revision="saveRevision"
      :dirty="dirty"
      :read-only="readOnly"
      :last-save-stale="lastSaveStale"
      :lifecycle-state="lifecycleState"
    />
  </div>
</template>
