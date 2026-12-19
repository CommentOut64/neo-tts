<script setup lang="ts">
import { computed } from "vue";
import { ElMessage } from "element-plus";

import { useEditSession, type SessionStatus } from "@/composables/useEditSession";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
import { resolveMainActionButtonState } from "./mainActionButtonState";

const props = defineProps<{
  sessionStatus: SessionStatus;
}>();

const editSession = useEditSession();
const editor = useWorkspaceEditor();
const { appliedText, backfillInputDraftFromAppliedText } = editSession;
const runtimeState = useRuntimeState();
const workspaceProcessing = useWorkspaceProcessing();
const projectCapability = useProjectCapability();

const effectiveDirtyCount = computed(() => {
  if (editor.pendingRenderCount.value > 0) {
    return editor.pendingRenderCount.value;
  }
  return editor.hasPendingChanges.value ? 1 : 0;
});

const randomDrawSegmentId = computed(() => {
  if (editor.hasPendingChanges.value) {
    return null;
  }
  const sel = editor.selection.value;
  if (sel.kind !== "segments" || sel.uids.length !== 1) {
    return null;
  }
  const seg = editor.segments.value.find((item) => item.uid === sel.uids[0]);
  return seg?.serverId ?? null;
});

const buttonState = computed(() =>
  resolveMainActionButtonState({
    sessionStatus: props.sessionStatus,
    dirtyCount: effectiveDirtyCount.value,
    hasReorderDraft: false,
    canRandomDraw: randomDrawSegmentId.value !== null,
    canInitialize: false,
    canMutate:
      editor.canWriteLocal.value &&
      runtimeState.canMutate.value &&
      !workspaceProcessing.isInteractionLocked.value &&
      projectCapability.canRender.value &&
      !projectCapability.readOnly.value,
  }),
);

async function handleApplyAndRender() {
  const ok = await editor.submitApplyChanges();
  if (ok && appliedText.value) {
    backfillInputDraftFromAppliedText(appliedText.value);
  } else if (!ok && editor.lastError.value) {
    ElMessage.error(editor.lastError.value);
  }
}

async function handleRandomDraw() {
  const segmentId = randomDrawSegmentId.value;
  if (!segmentId) {
    return;
  }
  const ok = await editor.randomDraw(segmentId);
  if (!ok && editor.lastError.value) {
    ElMessage.error(editor.lastError.value);
  }
}

async function onClick() {
  if (buttonState.value.disabled) {
    return;
  }
  if (buttonState.value.mode === "random_draw") {
    await handleRandomDraw();
    return;
  }
  await handleApplyAndRender();
}
</script>

<template>
  <div class="relative shrink-0">
    <button
      :disabled="buttonState.disabled"
      class="animate-fall flex justify-center items-center gap-2 px-4 h-16 rounded-card font-semibold transition-all duration-300 min-w-[140px] text-center shadow-card"
      :class="{
        'hover-state-layer': buttonState.mode !== 'rerender',
        'bg-cta text-white':
          buttonState.mode === 'init' && !buttonState.disabled,
        'bg-[#fc8c4a] hover:bg-[#e37e2e] dark:bg-[#e37e2e] dark:hover:bg-[#fc8c4a] text-white':
          (buttonState.mode === 'rerender' || buttonState.mode === 'random_draw') && !buttonState.disabled,
        'bg-blue-500 hover:bg-blue-600 text-white':
          buttonState.mode === 'apply_reorder' && !buttonState.disabled,
        'bg-secondary/50 text-muted-fg cursor-not-allowed': buttonState.disabled,
      }"
      @click="onClick"
    >
      {{ buttonState.label }}
    </button>
  </div>
</template>
