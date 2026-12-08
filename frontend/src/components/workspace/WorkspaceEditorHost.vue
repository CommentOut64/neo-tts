<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";

import { useEditSession } from "@/composables/useEditSession";
import { useInputDraft } from "@/composables/useInputDraft";
import { useParameterPanel } from "@/composables/useParameterPanel";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { registerWorkspaceExitHandlers } from "@/composables/useWorkspaceExitBridge";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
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
const inputDraft = useInputDraft();
const editor = useWorkspaceEditor();
const runtimeState = useRuntimeState();
const parameterPanel = useParameterPanel();
const projectCapability = useProjectCapability();
const workspaceProcessing = useWorkspaceProcessing();

const isGenerating = computed(
  () =>
    editSession.sessionStatus.value === "initializing" ||
    !runtimeState.canMutate.value ||
    workspaceProcessing.isInteractionLocked.value ||
    editor.isBusy.value,
);
// 生成期间禁止进入组合视图，保持编辑列表视图流式呈现
const layoutMode = computed(() =>
  isGenerating.value ? "list" : editor.layoutMode.value,
);
const isAutoPlayEnabled = computed(() => editor.autoPlayEnabled.value);
const endSessionDialogVisible = ref(false);
const endSessionDialogMode = ref<EndSessionGuard>("confirm_plain");
const isEndingSession = computed(() => editor.txState.value === "ending_session");

const isBusyOrLocked = computed(
  () =>
    projectCapability.readOnly.value ||
    !projectCapability.canEdit.value ||
    !runtimeState.canMutate.value ||
    workspaceProcessing.isInteractionLocked.value ||
    editor.isBusy.value,
);

const canUndoAction = computed(() => !isBusyOrLocked.value && editor.canUndo.value);
const canRedoAction = computed(() => !isBusyOrLocked.value && editor.canRedo.value);

const undoTooltip = computed(() => {
  const localTop = editor.doc.value.undoStack[editor.doc.value.undoStack.length - 1];
  const label = localTop?.label ?? editor.baseline.value?.backendHistory.undo_label ?? null;
  return label ? `撤销：${label}` : "暂无可撤销操作";
});
const redoTooltip = computed(() => {
  const localTop = editor.doc.value.redoStack[editor.doc.value.redoStack.length - 1];
  const label = localTop?.label ?? editor.baseline.value?.backendHistory.redo_label ?? null;
  return label ? `重做：${label}` : "暂无可重做操作";
});

// 被动首屏/初始化水合：仅在无事务所有者时触发，事务中直接跳过
watch(
  [
    () => editSession.sessionStatus.value,
    () => editSession.snapshot.value?.document_id,
    () => editSession.snapshot.value?.document_version,
    () => editSession.stateRevision.value,
  ],
  ([status, docId]) => {
    if (status !== "ready" || !docId || editor.txState.value !== "idle") {
      return;
    }
    void editor.hydrateFromSession({ restoreLocalDraft: true });
  },
  { immediate: true },
);

async function executeUndo() {
  if (!canUndoAction.value) {
    return;
  }
  const ok = await editor.undo();
  if (!ok && editor.lastError.value) {
    ElMessage.error(editor.lastError.value);
  }
}

async function executeRedo() {
  if (!canRedoAction.value) {
    return;
  }
  const ok = await editor.redo();
  if (!ok && editor.lastError.value) {
    ElMessage.error(editor.lastError.value);
  }
}

function toggleAutoPlay() {
  editor.setAutoPlayEnabled(!editor.autoPlayEnabled.value);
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

function isActiveTextEditingElement(): boolean {
  const active = document.activeElement;
  if (!(active instanceof HTMLElement)) {
    return false;
  }
  if (active.closest('[role="dialog"]')) {
    return true;
  }
  if (active.tagName === "INPUT") {
    return !(active as HTMLInputElement).readOnly && !(active as HTMLInputElement).disabled;
  }
  if (active.tagName === "TEXTAREA") {
    return !(active as HTMLTextAreaElement).readOnly && !(active as HTMLTextAreaElement).disabled;
  }
  return active.isContentEditable;
}

function handleGlobalUndoRedoKeydown(event: KeyboardEvent) {
  if (event.isComposing) {
    return;
  }
  if (!(event.ctrlKey || event.metaKey)) {
    return;
  }
  const key = event.key.toLowerCase();
  if (key === "s") {
    return;
  }
  if (key === "a" && !event.shiftKey && !event.altKey) {
    if (
      endSessionDialogVisible.value ||
      editor.isEditingText.value ||
      isActiveTextEditingElement() ||
      editor.segments.value.length === 0
    ) {
      return;
    }
    event.preventDefault();
    editor.selectAllSegments();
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
  editor.switchLayoutMode(nextMode);
}

function requestEndSession() {
  endSessionDialogMode.value = resolveEndSessionGuard({
    hasPendingTextChanges: editor.hasPendingTextChanges.value,
    hasPendingRerender: editor.pendingRenderCount.value > 0,
    hasDirtyParameterDraft:
      editor.hasPendingParamChanges.value ||
      editor.hasPendingEdgeChanges.value ||
      editor.hasPendingDefaultChanges.value,
    hasPendingReorderDraft: editor.orderDirty.value,
  });
  endSessionDialogVisible.value = true;
}

async function finalizeEndSession(choice: EndSessionChoice) {
  const previewResult = resolveEndSessionChoiceResult({
    choice,
    workingText: editor.segments.value.map((s) => s.text).join("\n"),
    appliedText: buildSessionHeadText(editSession.segments.value),
  });
  if (!previewResult.shouldEndSession) {
    endSessionDialogVisible.value = false;
    return;
  }

  const ok = await editor.finalizeEndSession({
    applyBeforeEnd: Boolean(previewResult.shouldApplyUpdatesBeforeEndSession),
    buildHandoffText: () => {
      const latest = resolveEndSessionChoiceResult({
        choice,
        workingText: editor.segments.value.map((s) => s.text).join("\n"),
        appliedText:
          editor.segments.value.map((s) => s.text).join("\n") ||
          buildSessionHeadText(editSession.segments.value),
      });
      return latest.nextInputText ?? "";
    },
    onEnded: (handoffText) => {
      editSession.resetSessionState();
      parameterPanel.discardDraft();
      if (previewResult.nextInputSource === "applied_text" && handoffText) {
        inputDraft.backfillFromAppliedText(handoffText);
      } else if (previewResult.nextInputSource === "input_handoff" && handoffText) {
        inputDraft.handoffFromWorkspace(handoffText);
      } else if (handoffText) {
        inputDraft.setText(handoffText);
      }
      endSessionDialogVisible.value = false;
    },
  });
  if (!ok && editor.lastError.value) {
    ElMessage.error(editor.lastError.value);
  }
}

let unregisterExitBridge: (() => void) | null = null;

onMounted(() => {
  editor.mountHost();
  window.addEventListener("keydown", handleGlobalUndoRedoKeydown);
  unregisterExitBridge = registerWorkspaceExitHandlers({
    hasPendingTextChanges: () => editor.hasPendingChanges.value,
    flushDraft: () => {
      editor.flushAllPendingHistory();
      editor.flushDraftSync();
    },
    clearDraft: () => {
      editor.reset();
    },
  });
});

onBeforeUnmount(() => {
  window.removeEventListener("keydown", handleGlobalUndoRedoKeydown);
  unregisterExitBridge?.();
  editor.unmountHost();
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
          项目正文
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
            class="px-2.5 py-1 text-xs transition-colors disabled:pointer-events-none disabled:opacity-40"
            :class="layoutMode === 'composition' ? 'bg-blue-500 text-white' : 'bg-transparent text-foreground'"
            :disabled="isGenerating"
            :title="
              isGenerating
                ? '音频生成中暂不支持切换组合视图'
                : '组合式连读视图（仅支持段内微调；增删/拆合/调序请切回列表模式）'
            "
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
          结束工作区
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
