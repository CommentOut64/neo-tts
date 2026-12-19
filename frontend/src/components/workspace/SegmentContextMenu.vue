<script setup lang="ts">
import { ref, watch, onBeforeUnmount } from "vue";

const props = defineProps<{
  visible: boolean;
  x: number;
  y: number;
  segmentId: string | null;
  canInsert: boolean;
  canSplit: boolean;
  canMergePrev: boolean;
  canMergeNext: boolean;
  canDelete: boolean;
}>();

const emit = defineEmits<{
  close: [];
  "insert-before": [segmentId: string];
  "insert-after": [segmentId: string];
  split: [segmentId: string];
  "merge-prev": [segmentId: string];
  "merge-next": [segmentId: string];
  delete: [segmentId: string];
}>();

const menuRef = ref<HTMLElement | null>(null);
const adjustedX = ref(0);
const adjustedY = ref(0);

function clampPosition() {
  const menuWidth = 176;
  const menuHeight = 236;
  const margin = 8;

  const maxX = window.innerWidth - menuWidth - margin;
  const maxY = window.innerHeight - menuHeight - margin;

  adjustedX.value = Math.max(margin, Math.min(props.x, maxX));
  adjustedY.value = Math.max(margin, Math.min(props.y, maxY));
}

function onClickOutside(event: MouseEvent) {
  if (menuRef.value && !menuRef.value.contains(event.target as Node)) {
    emit("close");
  }
}

function onKeyDown(event: KeyboardEvent) {
  if (event.key === "Escape") {
    emit("close");
  }
}

function emitSegmentAction(
  eventName:
    | "insert-before"
    | "insert-after"
    | "split"
    | "merge-prev"
    | "merge-next"
    | "delete",
  enabled: boolean,
) {
  if (!enabled || !props.segmentId) {
    return;
  }
  switch (eventName) {
    case "insert-before":
      emit("insert-before", props.segmentId);
      return;
    case "insert-after":
      emit("insert-after", props.segmentId);
      return;
    case "split":
      emit("split", props.segmentId);
      return;
    case "merge-prev":
      emit("merge-prev", props.segmentId);
      return;
    case "merge-next":
      emit("merge-next", props.segmentId);
      return;
    case "delete":
      emit("delete", props.segmentId);
      return;
  }
}

watch(
  () => props.visible,
  (visible) => {
    if (visible) {
      clampPosition();
      document.addEventListener("mousedown", onClickOutside, true);
      document.addEventListener("keydown", onKeyDown, true);
    } else {
      document.removeEventListener("mousedown", onClickOutside, true);
      document.removeEventListener("keydown", onKeyDown, true);
    }
  },
);

onBeforeUnmount(() => {
  document.removeEventListener("mousedown", onClickOutside, true);
  document.removeEventListener("keydown", onKeyDown, true);
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="visible"
      ref="menuRef"
      class="fixed z-50 min-w-[164px] rounded-lg border border-border bg-card py-1 shadow-lg backdrop-blur"
      :style="{ left: `${adjustedX}px`, top: `${adjustedY}px` }"
    >
      <button
        type="button"
        class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs transition-colors"
        :class="canInsert
          ? 'text-foreground hover:bg-secondary/60 cursor-pointer'
          : 'text-muted-fg/50 cursor-not-allowed'"
        :disabled="!canInsert"
        @click="emitSegmentAction('insert-before', canInsert)"
      >
        在上方插入段
      </button>
      <button
        type="button"
        class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs transition-colors"
        :class="canInsert
          ? 'text-foreground hover:bg-secondary/60 cursor-pointer'
          : 'text-muted-fg/50 cursor-not-allowed'"
        :disabled="!canInsert"
        @click="emitSegmentAction('insert-after', canInsert)"
      >
        在下方插入段
      </button>
      <button
        type="button"
        class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs transition-colors"
        :class="canSplit
          ? 'text-foreground hover:bg-secondary/60 cursor-pointer'
          : 'text-muted-fg/50 cursor-not-allowed'"
        :disabled="!canSplit"
        @click="emitSegmentAction('split', canSplit)"
      >
        拆分此段
      </button>
      <button
        type="button"
        class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs transition-colors"
        :class="canMergePrev
          ? 'text-foreground hover:bg-secondary/60 cursor-pointer'
          : 'text-muted-fg/50 cursor-not-allowed'"
        :disabled="!canMergePrev"
        @click="emitSegmentAction('merge-prev', canMergePrev)"
      >
        与上一段合并
      </button>
      <button
        type="button"
        class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs transition-colors"
        :class="canMergeNext
          ? 'text-foreground hover:bg-secondary/60 cursor-pointer'
          : 'text-muted-fg/50 cursor-not-allowed'"
        :disabled="!canMergeNext"
        @click="emitSegmentAction('merge-next', canMergeNext)"
      >
        与下一段合并
      </button>
      <div class="my-1 h-px bg-border/60" />
      <button
        type="button"
        class="flex w-full items-center gap-2 px-3 py-1.5 text-left text-xs transition-colors"
        :class="canDelete
          ? 'text-destructive hover:bg-destructive/10 cursor-pointer'
          : 'text-muted-fg/50 cursor-not-allowed'"
        :disabled="!canDelete"
        @click="emitSegmentAction('delete', canDelete)"
      >
        删除此段
      </button>
    </div>
  </Teleport>
</template>
