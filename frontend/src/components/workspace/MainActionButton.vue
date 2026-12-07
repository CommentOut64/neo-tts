<script setup lang="ts">
import { computed, ref } from "vue";
import { ElMessage } from "element-plus";

import { applyChanges, rerenderSegment } from "@/api/editSession";
import { useEditSession, type SessionStatus } from "@/composables/useEditSession";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useSegmentSelection } from "@/composables/useSegmentSelection";
import { useSegmentStore } from "@/composables/useSegmentStore";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
import { resolveMainActionButtonState } from "./mainActionButtonState";

const props = defineProps<{
  sessionStatus: SessionStatus;
}>();

const editSession = useEditSession();
const segmentStore = useSegmentStore();
const { refreshFormalSessionState, appliedText, backfillInputDraftFromAppliedText } = editSession;
const runtimeState = useRuntimeState();
const workspaceProcessing = useWorkspaceProcessing();
const projectCapability = useProjectCapability();
const segmentSelection = useSegmentSelection();
const isSubmittingApply = ref(false);

const effectiveDirtyCount = computed(() => {
  if (segmentStore.pendingRenderCount.value > 0) {
    return segmentStore.pendingRenderCount.value;
  }
  return segmentStore.hasPendingChanges.value ? 1 : 0;
});

const randomDrawSegmentId = computed(() => {
  if (segmentStore.hasPendingChanges.value) {
    return null;
  }

  const selectedIds = Array.from(segmentSelection.selectedSegmentIds.value);
  if (selectedIds.length !== 1) {
    return null;
  }

  const targetId = selectedIds[0];
  const seg = segmentStore.visibleSegments.value.find(
    (item) => item.localId === targetId || item.serverId === targetId,
  );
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
      runtimeState.canMutate.value &&
      !workspaceProcessing.isInteractionLocked.value &&
      projectCapability.canRender.value &&
      !projectCapability.readOnly.value &&
      !isSubmittingApply.value,
  }),
);

async function handleApplyAndRender() {
  if (isSubmittingApply.value) {
    return;
  }
  isSubmittingApply.value = true;
  try {
    const requestBody = segmentStore.buildApplyChangesRequest({
      triggerRender: true,
    });
    const response = await applyChanges(requestBody);
    segmentStore.reconcileApplyResult(response);

    if (response.job) {
      runtimeState.trackJob(response.job, {
        initialRendering: false,
        refreshSessionOnTerminal: true,
      });
      const terminal = await runtimeState.waitForJobTerminal(response.job.job_id);
      await refreshFormalSessionState();
      if (terminal === "completed" && appliedText.value) {
        backfillInputDraftFromAppliedText(appliedText.value);
      }
    } else {
      await refreshFormalSessionState();
      if (appliedText.value) {
        backfillInputDraftFromAppliedText(appliedText.value);
      }
    }
  } catch (error) {
    console.warn("Apply changes render failed", error);
    ElMessage.error(error instanceof Error ? error.message : "提交生成失败");
  } finally {
    isSubmittingApply.value = false;
  }
}

async function handleRandomDraw() {
  const segmentId = randomDrawSegmentId.value;
  if (!segmentId || isSubmittingApply.value) {
    return;
  }

  isSubmittingApply.value = true;
  runtimeState.lockedSegmentIds.value = new Set([segmentId]);
  try {
    const jobResponse = await rerenderSegment(segmentId);
    runtimeState.trackJob(jobResponse, {
      initialRendering: false,
      lockedSegmentIds: [segmentId],
      refreshSessionOnTerminal: false,
    });

    const terminalStatus = await runtimeState.waitForJobTerminal(jobResponse.job_id);
    if (terminalStatus === "completed") {
      await refreshFormalSessionState();
    }
  } catch (error) {
    console.warn("Random draw rerender failed", error);
    ElMessage.error(error instanceof Error ? error.message : "重新抽卡失败");
  } finally {
    runtimeState.lockedSegmentIds.value = new Set();
    isSubmittingApply.value = false;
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
