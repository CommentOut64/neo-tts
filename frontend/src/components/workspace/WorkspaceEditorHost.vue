<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";

import { redoEditSession, undoEditSession } from "@/api/editSession";
import { useEditSession } from "@/composables/useEditSession";
import { useParameterPanel } from "@/composables/useParameterPanel";
import { usePlayback } from "@/composables/usePlayback";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useSegmentSelection } from "@/composables/useSegmentSelection";
import { useSegmentStore } from "@/composables/useSegmentStore";
import { useWorkspaceAutoplay } from "@/composables/useWorkspaceAutoplay";
import { useWorkspaceDraftPersistence } from "@/composables/useWorkspaceDraftPersistence";
import { registerWorkspaceExitHandlers } from "@/composables/useWorkspaceExitBridge";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
import { WORKSPACE_DRAFT_SCHEMA_VERSION } from "@/utils/workspaceDraftSnapshot";
import EndSessionDialog from "./EndSessionDialog.vue";
import WorkspaceCompositionSandbox from "./WorkspaceCompositionSandbox.vue";
import WorkspaceListEditor from "./WorkspaceListEditor.vue";
import type { WorkspaceEditorLayoutMode } from "./workspace-editor/layoutTypes";
import {
  buildSessionHeadText,
  resolveEndSessionChoiceResult,
  resolveEndSessionGuard,
  type EndSessionChoice,
  type EndSessionGuard,
} from "./sessionHandoff";

const editSession = useEditSession();
const segmentStore = useSegmentStore();
const { pause } = usePlayback();
const runtimeState = useRuntimeState();
const parameterPanel = useParameterPanel();
const projectCapability = useProjectCapability();
const segmentSelection = useSegmentSelection();
const workspaceProcessing = useWorkspaceProcessing();
const workspaceDraftPersistence = useWorkspaceDraftPersistence();
const { isAutoPlayEnabled, toggleAutoPlay } = useWorkspaceAutoplay();

const layoutMode = ref<WorkspaceEditorLayoutMode>("list");
const endSessionDialogVisible = ref(false);
const endSessionDialogMode = ref<EndSessionGuard>("confirm_plain");
const isEndingSession = ref(false);
const isHistoryStepping = ref(false);
let draftSaveTimer: ReturnType<typeof setTimeout> | null = null;
let lastHydrationKey = "";

const isBusyOrLocked = computed(
  () =>
    projectCapability.readOnly.value ||
    !projectCapability.canEdit.value ||
    !runtimeState.canMutate.value ||
    workspaceProcessing.isInteractionLocked.value ||
    isHistoryStepping.value,
);

const canUndoAction = computed(() => !isBusyOrLocked.value && segmentStore.canUndo.value);
const canRedoAction = computed(() => !isBusyOrLocked.value && segmentStore.canRedo.value);

const undoTooltip = computed(() =>
  segmentStore.undoLabel.value ? `撤销：${segmentStore.undoLabel.value}` : "暂无可撤销操作",
);
const redoTooltip = computed(() =>
  segmentStore.redoLabel.value ? `重做：${segmentStore.redoLabel.value}` : "暂无可重做操作",
);

watch(
  [
    () => editSession.snapshot.value?.document_id,
    () => editSession.snapshot.value?.document_version,
    () => editSession.segmentsLoaded.value,
    () => editSession.edgesLoaded.value,
  ],
  ([docId, docVersion, segsLoaded, edgesLoaded]) => {
    const snap = editSession.snapshot.value;
    if (!snap || !docId || editSession.sessionStatus.value !== "ready") {
      return;
    }
    if (!segsLoaded && snap.segments.length === 0) {
      return;
    }
    const segSource = editSession.segments.value.length > 0 ? editSession.segments.value : snap.segments;
    const edgeSource =
      edgesLoaded || editSession.edges.value.length > 0
        ? editSession.edges.value
        : snap.edges ?? [];
    const nextKey = `${docId}:${docVersion ?? 0}:${segSource.length}:${edgeSource.length}`;
    if (nextKey === lastHydrationKey) {
      return;
    }
    lastHydrationKey = nextKey;
    segmentStore.hydrateFromSession(snap, segSource, edgeSource);

    // 尝试恢复匹配当前文档/版本的本地未提交草稿 diff
    const saved = workspaceDraftPersistence.readCompatibleSnapshot({
      documentId: docId,
      documentVersion: docVersion ?? 1,
      segmentIds: segSource.map((s) => s.segment_id),
    });
    if (saved) {
      layoutMode.value = saved.mode === "preview" ? "composition" : "list";
      segmentStore.restoreDraftDiff(saved.draftDiff);
    }
  },
  { immediate: true },
);

watch(
  [() => segmentStore.hasPendingChanges.value, () => segmentStore.undoDepth.value, layoutMode],
  () => {
    const docId = segmentStore.documentId.value;
    if (!docId || editSession.sessionStatus.value !== "ready") {
      return;
    }
    if (draftSaveTimer) {
      clearTimeout(draftSaveTimer);
    }
    draftSaveTimer = setTimeout(() => {
      draftSaveTimer = null;
      const snap = editSession.snapshot.value;
      if (!snap || snap.document_id !== docId) {
        return;
      }
      if (!segmentStore.hasPendingChanges.value && layoutMode.value === "list") {
        workspaceDraftPersistence.clearSnapshot(docId);
        return;
      }
      workspaceDraftPersistence.saveSnapshot({
        schemaVersion: WORKSPACE_DRAFT_SCHEMA_VERSION,
        documentId: docId,
        documentVersion: snap.document_version ?? 1,
        segmentIds: (editSession.segments.value.length > 0
          ? editSession.segments.value
          : snap.segments
        ).map((s) => s.segment_id),
        mode: layoutMode.value === "composition" ? "preview" : "editing",
        draftDiff: segmentStore.exportDraftDiff(),
        updatedAt: new Date().toISOString(),
      });
    }, 200);
  },
);

async function executeUndo() {
  if (!canUndoAction.value) {
    return;
  }
  if (segmentStore.undoLocal()) {
    return;
  }
  if (!segmentStore.backendHistory.value.can_undo) {
    return;
  }
  isHistoryStepping.value = true;
  try {
    await pause();
    const restoredSnapshot = await undoEditSession();
    lastHydrationKey = "";
    await editSession.refreshFormalSessionState();
    if (editSession.snapshot.value) {
      segmentStore.hydrateFromSession(
        restoredSnapshot,
        editSession.segments.value.length > 0 ? editSession.segments.value : restoredSnapshot.segments,
        editSession.edges.value.length > 0 ? editSession.edges.value : restoredSnapshot.edges ?? [],
      );
    }
    await editSession.refreshTimeline();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : "撤销失败");
  } finally {
    isHistoryStepping.value = false;
  }
}

async function executeRedo() {
  if (!canRedoAction.value) {
    return;
  }
  if (segmentStore.redoLocal()) {
    return;
  }
  if (!segmentStore.backendHistory.value.can_redo) {
    return;
  }
  isHistoryStepping.value = true;
  try {
    await pause();
    const restoredSnapshot = await redoEditSession();
    lastHydrationKey = "";
    await editSession.refreshFormalSessionState();
    if (editSession.snapshot.value) {
      segmentStore.hydrateFromSession(
        restoredSnapshot,
        editSession.segments.value.length > 0 ? editSession.segments.value : restoredSnapshot.segments,
        editSession.edges.value.length > 0 ? editSession.edges.value : restoredSnapshot.edges ?? [],
      );
    }
    await editSession.refreshTimeline();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : "重做失败");
  } finally {
    isHistoryStepping.value = false;
  }
}

function isEditableElementFocused(): boolean {
  const active = document.activeElement;
  if (!(active instanceof HTMLElement)) {
    return false;
  }
  if (active.closest("[data-workspace-list-editor]") || active.closest("[data-workspace-composition-sandbox]")) {
    return false;
  }
  return (
    active.tagName === "INPUT" ||
    active.tagName === "TEXTAREA" ||
    active.isContentEditable
  );
}

function handleGlobalUndoRedoKeydown(event: KeyboardEvent) {
  if (!(event.ctrlKey || event.metaKey)) {
    return;
  }
  const key = event.key.toLowerCase();
  if (key === "s") {
    return;
  }
  if (isEditableElementFocused()) {
    return;
  }
  if (key === "z" && !event.shiftKey) {
    event.preventDefault();
    void executeUndo();
  } else if ((key === "z" && event.shiftKey) || (key === "y" && !event.shiftKey)) {
    event.preventDefault();
    void executeRedo();
  }
}

function switchLayoutMode(nextMode: WorkspaceEditorLayoutMode) {
  if (layoutMode.value === nextMode) {
    return;
  }
  segmentStore.flushTypingHistory();
  layoutMode.value = nextMode;
}

function requestEndSession() {
  endSessionDialogMode.value = resolveEndSessionGuard({
    hasPendingTextChanges: segmentStore.hasPendingChanges.value,
    hasPendingRerender: segmentStore.pendingRenderCount.value > 0,
    hasDirtyParameterDraft: parameterPanel.hasDirty.value,
    hasPendingReorderDraft: segmentStore.orderDirty.value,
  });
  endSessionDialogVisible.value = true;
}

async function finalizeEndSession(choice: EndSessionChoice) {
  const result = resolveEndSessionChoiceResult({
    choice,
    workingText: segmentStore.visibleSegments.value.map((s) => s.text).join("\n"),
    appliedText: buildSessionHeadText(editSession.segments.value),
  });
  if (!result.shouldEndSession) {
    endSessionDialogVisible.value = false;
    return;
  }
  isEndingSession.value = true;
  try {
    await pause();
    await editSession.endSession(
      result.nextInputText !== null && result.nextInputSource
        ? {
            nextInputText: result.nextInputText,
            nextInputSource: result.nextInputSource,
          }
        : undefined,
    );
    parameterPanel.discardDraft();
    segmentStore.reset();
    segmentSelection.clearSelection();
    endSessionDialogVisible.value = false;
  } finally {
    isEndingSession.value = false;
  }
}

let unregisterExitBridge: (() => void) | null = null;

onMounted(() => {
  window.addEventListener("keydown", handleGlobalUndoRedoKeydown);
  unregisterExitBridge = registerWorkspaceExitHandlers({
    hasPendingTextChanges: () => segmentStore.hasPendingChanges.value,
    flushDraft: () => {
      segmentStore.flushTypingHistory();
    },
    clearDraft: () => {
      segmentStore.reset();
    },
  });
});

onBeforeUnmount(() => {
  void pause();
  window.removeEventListener("keydown", handleGlobalUndoRedoKeydown);
  unregisterExitBridge?.();
  if (draftSaveTimer) {
    clearTimeout(draftSaveTimer);
    draftSaveTimer = null;
  }
});
</script>

<template>
  <section
    class="relative flex-1 min-h-0 flex flex-col bg-card rounded-card shadow-card border border-border overflow-hidden"
  >
    <!-- 顶部工具栏（沿用原 h-12 样式与蓝底布局切换按钮） -->
    <header class="flex h-12 shrink-0 items-center justify-between border-b border-border/70 px-4 dark:border-border/30">
      <div class="flex min-w-0 items-center gap-2">
        <h3 class="text-sm font-semibold leading-none text-foreground">
          会话正文
        </h3>
        <div class="inline-flex overflow-hidden rounded border border-border">
          <button
            type="button"
            class="px-2.5 py-1 text-xs transition-colors"
            :class="layoutMode === 'list' ? 'bg-blue-500 text-white' : 'bg-transparent text-foreground'"
            data-layout-mode-btn="list"
            @click="switchLayoutMode('list')"
          >
            列表
          </button>
          <button
            type="button"
            class="px-2.5 py-1 text-xs transition-colors"
            :class="layoutMode === 'composition' ? 'bg-blue-500 text-white' : 'bg-transparent text-foreground'"
            title="组合式连读视图（仅支持段内微调；增删/拆合/调序请切回列表模式）"
            data-layout-mode-btn="composition"
            @click="switchLayoutMode('composition')"
          >
            组合
          </button>
        </div>

        <div class="flex items-center gap-1 border-l border-border/70 pl-2">
          <button
            type="button"
            class="rounded border border-transparent px-2 py-1 text-xs font-medium text-muted-fg transition-colors hover:border-border hover:bg-secondary/50 hover:text-foreground disabled:pointer-events-none disabled:opacity-35"
            :disabled="!canUndoAction"
            :title="undoTooltip"
            data-undo-btn=""
            @click="executeUndo"
          >
            ↩
          </button>
          <button
            type="button"
            class="rounded border border-transparent px-2 py-1 text-xs font-medium text-muted-fg transition-colors hover:border-border hover:bg-secondary/50 hover:text-foreground disabled:pointer-events-none disabled:opacity-35"
            :disabled="!canRedoAction"
            :title="redoTooltip"
            data-redo-btn=""
            @click="executeRedo"
          >
            ↪
          </button>
        </div>
      </div>

      <div class="flex items-center justify-end gap-2">
        <button
          type="button"
          class="rounded border px-2.5 py-1 text-xs font-medium transition-colors"
          :class="isAutoPlayEnabled
            ? 'border-blue-400/30 bg-blue-50 text-blue-600 hover:bg-blue-100/80 dark:border-blue-400/30 dark:bg-blue-900/20 dark:text-blue-400 dark:hover:bg-blue-900/30'
            : 'border-border text-muted-fg hover:bg-secondary/50'"
          :aria-pressed="isAutoPlayEnabled"
          @click="toggleAutoPlay()"
        >
          自动播放
        </button>

        <button
          type="button"
          class="rounded border border-destructive/30 px-2.5 py-1 text-xs font-medium text-destructive transition-colors hover:bg-destructive/10 disabled:opacity-50"
          :disabled="isEndingSession"
          @click="requestEndSession"
        >
          结束会话
        </button>
      </div>
    </header>

    <!-- 主编辑视图：纯 Vue List 引擎 / 组合视图沙箱 -->
    <WorkspaceListEditor v-if="layoutMode === 'list'" />
    <WorkspaceCompositionSandbox v-else />

    <EndSessionDialog
      v-model:visible="endSessionDialogVisible"
      :mode="endSessionDialogMode"
      :loading="isEndingSession"
      @choose="finalizeEndSession"
    />
  </section>
</template>
