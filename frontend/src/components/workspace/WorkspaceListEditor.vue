<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import { ElMessage } from "element-plus";

import { useEditSession } from "@/composables/useEditSession";
import { usePlayback } from "@/composables/usePlayback";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { useWorkspaceListReorder } from "@/composables/useWorkspaceListReorder";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
import type { WorkingEdge, WorkingSegment } from "@/types/workspaceEditor";
import { buildSegmentDisplayText } from "@/utils/segmentTextDisplay";
import { edgePairKey } from "@/utils/workspaceDocKernel";
import {
  formatEdgeBoundaryStrategyLabel,
  formatPauseDurationSeconds,
} from "./edgeDisplay";
import SegmentContextMenu from "./SegmentContextMenu.vue";
import { resolvePauseBoundaryChipClass } from "./workspace-editor/pauseBoundaryViewModel";

function findReorderHandleTarget(target: Element | null): string | null {
  const handleTarget = target?.closest("[data-segment-block-handle]");
  return handleTarget?.getAttribute("data-segment-id") ?? null;
}

type ListSegmentView = WorkingSegment & { localId: string };
type ListEdgeView = WorkingEdge & { leftLocalId: string; rightLocalId: string; dirty: boolean };

const editSession = useEditSession();
const editor = useWorkspaceEditor();
const { currentCursor } = usePlayback();
const runtimeState = useRuntimeState();
const projectCapability = useProjectCapability();
const workspaceProcessing = useWorkspaceProcessing();

const scrollContainerRef = ref<HTMLElement | null>(null);
const textareaRefs = new Map<string, HTMLTextAreaElement>();
const editingLocalId = computed({
  get: () => editor.editingUid.value,
  set: (val) => {
    if (val) editor.startEditingSegment(val);
    else editor.stopEditingSegment();
  },
});

const contextMenu = reactive({
  visible: false,
  x: 0,
  y: 0,
  segmentId: null as string | null,
});

const visibleSegments = computed<ListSegmentView[]>(() => {
  if (editSession.sessionStatus.value === "initializing") {
    return runtimeState.progressiveSegments.value
      .filter((seg) => seg.renderStatus === "completed")
      .map((seg) => ({
        uid: seg.segmentId,
        localId: seg.segmentId,
        serverId: seg.segmentId,
        text: seg.displayText || seg.rawText,
        textLanguage: "auto",
        detectedLanguage: null,
        inferenceExclusionReason: null,
        audioState: "ready",
        renderAssetId: seg.renderAssetId,
        renderVersion: 1,
        segmentRevision: 1,
        effectiveDurationSamples: null,
        groupId: null,
        renderProfileId: null,
        voiceBindingId: null,
        bindingOverride: null,
        renderProfileOverride: null,
        clearBindingOverride: false,
        clearRenderProfileOverride: false,
        frozenSnapshotStatus: "none",
        lastError: null,
      }));
  }
  if (
    editSession.sessionStatus.value === "ready" &&
    editor.baseline.value === null &&
    editSession.segments.value.length > 0
  ) {
    // 初始化刚转入 ready 尚未完成 editor 水合的瞬间，无缝承接正式段列表避免闪烁
    return editSession.segments.value.map((seg) => ({
      uid: seg.segment_id,
      localId: seg.segment_id,
      serverId: seg.segment_id,
      text: buildSegmentDisplayText(seg),
      textLanguage: seg.text_language || "auto",
      detectedLanguage: seg.detected_language ?? null,
      inferenceExclusionReason: seg.inference_exclusion_reason ?? null,
      audioState: seg.render_status === "ready" && seg.render_asset_id ? "ready" : "pending",
      renderAssetId: seg.render_asset_id ?? null,
      renderVersion: seg.render_version ?? 0,
      segmentRevision: seg.segment_revision ?? 0,
      effectiveDurationSamples: seg.effective_duration_samples ?? null,
      groupId: seg.group_id ?? null,
      renderProfileId: seg.render_profile_id ?? null,
      voiceBindingId: seg.voice_binding_id ?? null,
      bindingOverride: null,
      renderProfileOverride: null,
      clearBindingOverride: false,
      clearRenderProfileOverride: false,
      frozenSnapshotStatus: "none",
      lastError: null,
    }));
  }
  return editor.segments.value.map((seg) => ({ ...seg, localId: seg.uid }));
});

const edges = computed<ListEdgeView[]>(() =>
  editor.edges.value.map((edge) => {
    const key = edgePairKey(edge.leftUid, edge.rightUid);
    return {
      ...edge,
      leftLocalId: edge.leftUid,
      rightLocalId: edge.rightUid,
      dirty: Boolean(editor.derivedDiff.value.edgeDirtyByKey[key]),
    };
  }),
);

const isMutateLocked = computed(
  () =>
    !editor.canWriteLocal.value ||
    projectCapability.readOnly.value ||
    !projectCapability.canEdit.value ||
    !runtimeState.canMutate.value ||
    workspaceProcessing.isInteractionLocked.value,
);

const canReorder = computed(
  () => !isMutateLocked.value && editingLocalId.value === null && visibleSegments.value.length > 1,
);

const edgeAfterByLeftLocalId = computed(() => {
  const map = new Map<string, ListEdgeView>();
  for (const edge of edges.value) {
    map.set(edge.leftLocalId, edge);
  }
  return map;
});

const mirrorRefs = new Map<string, HTMLElement>();

function setMirrorRef(localId: string, el: unknown) {
  if (el instanceof HTMLElement) {
    mirrorRefs.set(localId, el);
  } else {
    mirrorRefs.delete(localId);
  }
}

function setTextareaRef(localId: string, el: unknown) {
  if (el instanceof HTMLTextAreaElement) {
    textareaRefs.set(localId, el);
    autoResizeTextarea(el);
  } else {
    textareaRefs.delete(localId);
  }
}

function autoResizeTextarea(el: HTMLTextAreaElement | null | undefined) {
  if (!el) {
    return;
  }
  el.style.height = "auto";
  el.style.height = `${Math.max(el.scrollHeight, 26)}px`;
}

function resolveCaretOffsetFromMirror(
  localId: string,
  text: string,
  event: MouseEvent,
): number | "end" {
  if (text.length === 0) {
    return 0;
  }
  const mirrorEl = mirrorRefs.get(localId);
  const textNode = mirrorEl?.firstChild;
  if (
    !mirrorEl ||
    !textNode ||
    textNode.nodeType !== Node.TEXT_NODE ||
    typeof document.createRange !== "function"
  ) {
    return "end";
  }
  const mirrorRect = mirrorEl.getBoundingClientRect();
  if (mirrorRect.width === 0 && mirrorRect.height === 0) {
    return "end";
  }
  if (event.clientX <= mirrorRect.left) {
    return 0;
  }
  if (event.clientX >= mirrorRect.right && event.clientY >= mirrorRect.top) {
    return text.length;
  }

  const range = document.createRange();
  let bestOffset = text.length;
  let bestRowDist = Number.POSITIVE_INFINITY;
  let bestXDist = Number.POSITIVE_INFINITY;

  for (let i = 0; i < text.length; i += 1) {
    range.setStart(textNode, i);
    range.setEnd(textNode, i + 1);
    const charRect = range.getBoundingClientRect();
    if (charRect.width === 0 && charRect.height === 0) {
      continue;
    }
    const dy =
      event.clientY < charRect.top
        ? charRect.top - event.clientY
        : event.clientY > charRect.bottom
          ? event.clientY - charRect.bottom
          : 0;
    const midX = (charRect.left + charRect.right) / 2;
    const candidateOffset = event.clientX <= midX ? i : i + 1;
    const dx =
      event.clientX < charRect.left
        ? charRect.left - event.clientX
        : event.clientX > charRect.right
          ? event.clientX - charRect.right
          : Math.abs(event.clientX - midX);

    if (dy < bestRowDist - 0.5 || (Math.abs(dy - bestRowDist) <= 0.5 && dx < bestXDist)) {
      bestRowDist = dy;
      bestXDist = dx;
      bestOffset = candidateOffset;
    }
  }
  range.detach?.();
  return bestOffset;
}

async function focusSegmentTextarea(localId: string, position: "start" | "end" | number = "end") {
  editor.startEditingSegment(localId);
  await nextTick();
  const el = textareaRefs.get(localId);
  if (!el) {
    return;
  }
  el.focus();
  const pos =
    typeof position === "number"
      ? Math.max(0, Math.min(el.value.length, position))
      : position === "start"
        ? 0
        : el.value.length;
  el.setSelectionRange(pos, pos);
  autoResizeTextarea(el);
}

const listReorder = useWorkspaceListReorder({
  canStartDrag: () => canReorder.value,
  getCurrentOrder: () => visibleSegments.value.map((seg) => seg.localId),
  getCommittedOrder: () => visibleSegments.value.map((seg) => seg.localId),
  getScrollContainer: () => scrollContainerRef.value,
  onStage: ({ nextOrder }) => {
    editor.cancelAutoPlayTimer();
    return editor.reorderSegments(nextOrder);
  },
});

const dragGhostLineNumber = computed(() => {
  const draggingId = listReorder.draggingSegmentId.value;
  if (!draggingId) {
    return null;
  }
  const idx = visibleSegments.value.findIndex((seg) => seg.localId === draggingId);
  return idx >= 0 ? idx + 1 : null;
});

const dragGhostText = computed(() => {
  const draggingId = listReorder.draggingSegmentId.value;
  if (!draggingId) {
    return "";
  }
  return visibleSegments.value.find((seg) => seg.localId === draggingId)?.text ?? "";
});

const dragGhostStyle = computed(() => {
  const x = (listReorder.pointerClientX.value ?? 0) + 14;
  const y = (listReorder.pointerClientY.value ?? 0) + 14;
  return {
    left: `${x}px`,
    top: `${y}px`,
  };
});

function isSegmentSelected(seg: ListSegmentView): boolean {
  const sel = editor.selection.value;
  if (sel.kind !== "segments") return false;
  return sel.uids.includes(seg.uid);
}

function isSegmentPlaying(seg: ListSegmentView): boolean {
  if (!currentCursor.value || currentCursor.value.kind !== "segment") {
    return false;
  }
  return (
    currentCursor.value.segmentId === seg.uid ||
    (seg.serverId !== null && currentCursor.value.segmentId === seg.serverId)
  );
}

function isSegmentDirty(seg: ListSegmentView): boolean {
  if (editor.streamingCompletedByUid.value[seg.uid]) {
    return false;
  }
  const syncState = editor.derivedDiff.value.syncStateByUid[seg.uid];
  return (
    (syncState !== undefined && syncState !== "synced") ||
    seg.audioState === "pending" ||
    seg.audioState === "failed"
  );
}

function resolveEdgeSelectionKey(edge: ListEdgeView): string {
  return edgePairKey(edge.leftUid, edge.rightUid);
}

function isEdgeSelected(edge: ListEdgeView): boolean {
  const sel = editor.selection.value;
  if (sel.kind !== "edge") return false;
  return sel.edgeKey === resolveEdgeSelectionKey(edge);
}

function selectPauseEdge(edge: ListEdgeView) {
  editor.selectEdge(resolveEdgeSelectionKey(edge));
}

function getPauseChipClass(edge: ListEdgeView): string {
  const base = resolvePauseBoundaryChipClass({
    isCrossBlock: false,
    isDirty: edge.dirty,
  });
  return isEdgeSelected(edge) ? `${base} pause-boundary-selected` : base;
}

function getPauseTitle(edge: ListEdgeView): string {
  return `段间停顿 · ${formatEdgeBoundaryStrategyLabel(edge.boundaryStrategy)}`;
}

function onSegmentSelectClick(event: MouseEvent, seg: ListSegmentView) {
  if (listReorder.consumeClickSuppression()) {
    return;
  }
  if (event.shiftKey) {
    editor.rangeSelectSegment(seg.uid);
  } else if (event.ctrlKey || event.metaKey) {
    editor.toggleSelectSegment(seg.uid);
  } else {
    editor.selectSegment(seg.uid, {
      autoPlay: editingLocalId.value !== seg.uid,
    });
  }
}

function handleTextareaMouseDown(event: MouseEvent, seg: ListSegmentView) {
  // 展示态下阻止单击直接聚焦 textarea，保持展示态选中与双击进入编辑态流转
  if (editingLocalId.value !== seg.localId) {
    event.preventDefault();
  }
}

function handleSegmentDblClick(event: MouseEvent, seg: ListSegmentView) {
  editor.cancelAutoPlayTimer();
  if (isMutateLocked.value) {
    return;
  }
  window.getSelection()?.removeAllRanges();
  const caretOffset = resolveCaretOffsetFromMirror(seg.localId, seg.text, event);
  void focusSegmentTextarea(seg.localId, caretOffset);
}

function handleTextareaInput(seg: ListSegmentView, event: Event) {
  const target = event.target as HTMLTextAreaElement;
  editor.updateSegmentText(seg.uid, target.value);
  autoResizeTextarea(target);
}

function handleTextareaFocus(seg: ListSegmentView) {
  if (editingLocalId.value !== seg.uid) {
    return;
  }
  editor.startEditingSegment(seg.uid);
}

function handleTextareaBlur(seg: ListSegmentView) {
  if (editingLocalId.value === seg.uid) {
    editor.stopEditingSegment();
  } else {
    editor.flushAllPendingHistory();
  }
}

async function handleTextareaKeydown(seg: ListSegmentView, index: number, event: KeyboardEvent) {
  if (event.isComposing) {
    return;
  }
  if (event.key === "Escape") {
    event.preventDefault();
    (event.target as HTMLTextAreaElement).blur();
    return;
  }
  const target = event.target as HTMLTextAreaElement;
  const start = target.selectionStart ?? 0;
  const end = target.selectionEnd ?? 0;

  if (event.key === "ArrowUp" && start === 0 && end === 0 && index > 0) {
    event.preventDefault();
    const prev = visibleSegments.value[index - 1];
    await focusSegmentTextarea(prev.localId, "end");
    return;
  }

  if (
    event.key === "ArrowDown" &&
    start === target.value.length &&
    end === target.value.length &&
    index < visibleSegments.value.length - 1
  ) {
    event.preventDefault();
    const next = visibleSegments.value[index + 1];
    await focusSegmentTextarea(next.localId, "start");
    return;
  }

  if ((event.ctrlKey || event.metaKey) && event.key === "Enter") {
    if (isMutateLocked.value) {
      return;
    }
    event.preventDefault();
    const createdUid = editor.splitSegmentAt(seg.uid, start);
    if (createdUid) {
      await focusSegmentTextarea(createdUid, "start");
    }
    return;
  }

  if (event.key === "Backspace" && start === 0 && end === 0 && index > 0) {
    if (isMutateLocked.value) {
      return;
    }
    event.preventDefault();
    const prev = visibleSegments.value[index - 1];
    if (editor.mergeWithNextSegment(prev.uid)) {
      await focusSegmentTextarea(prev.localId, "end");
    }
  }
}

async function handleInsertAfter(afterLocalId: string | null) {
  if (isMutateLocked.value) {
    return;
  }
  const createdUid = editor.insertSegmentAfter(afterLocalId, "");
  if (createdUid) {
    await focusSegmentTextarea(createdUid, "start");
  }
}

async function handleAppendSegment() {
  if (isMutateLocked.value) {
    return;
  }
  const last = visibleSegments.value[visibleSegments.value.length - 1];
  const createdUid = editor.insertSegmentAfter(last ? last.uid : null, "");
  if (createdUid) {
    await focusSegmentTextarea(createdUid, "start");
  }
}

function handleDeleteSegment(seg: ListSegmentView) {
  if (isMutateLocked.value || visibleSegments.value.length <= 1) {
    return;
  }
  editor.deleteSegments([seg.uid]);
}

function onListPointerDown(event: PointerEvent) {
  if (!canReorder.value) {
    return;
  }
  const target = event.target instanceof Element ? event.target : null;
  const segmentId = findReorderHandleTarget(target);
  if (!segmentId) {
    return;
  }
  editor.cancelAutoPlayTimer();
  listReorder.startCandidateDrag(event, segmentId);
}

function onSegmentContextMenu(event: MouseEvent, seg: ListSegmentView) {
  event.preventDefault();
  contextMenu.visible = true;
  contextMenu.x = event.clientX;
  contextMenu.y = event.clientY;
  contextMenu.segmentId = seg.localId;
}

function closeContextMenu() {
  contextMenu.visible = false;
  contextMenu.segmentId = null;
}

const contextSegmentIndex = computed(() => {
  if (!contextMenu.segmentId) {
    return -1;
  }
  return visibleSegments.value.findIndex((seg) => seg.localId === contextMenu.segmentId);
});

const contextSegment = computed(() => {
  if (contextSegmentIndex.value < 0) {
    return null;
  }
  return visibleSegments.value[contextSegmentIndex.value];
});

function executeMenuInsertBefore(localId: string) {
  closeContextMenu();
  const idx = visibleSegments.value.findIndex((s) => s.localId === localId);
  const afterId = idx > 0 ? visibleSegments.value[idx - 1].localId : null;
  void handleInsertAfter(afterId);
}

function executeMenuInsertAfter(localId: string) {
  closeContextMenu();
  void handleInsertAfter(localId);
}

function executeMenuSplit(localId: string) {
  closeContextMenu();
  if (isMutateLocked.value) {
    return;
  }
  const el = textareaRefs.get(localId);
  const seg = visibleSegments.value.find((s) => s.localId === localId);
  if (!seg) {
    return;
  }
  const caret =
    el && document.activeElement === el && el.selectionStart > 0 && el.selectionStart < seg.text.length
      ? el.selectionStart
      : Math.floor(seg.text.length / 2);
  const createdUid = editor.splitSegmentAt(localId, caret);
  if (createdUid) {
    void focusSegmentTextarea(createdUid, "start");
  } else {
    ElMessage.info("请在段中合适位置触发拆段（两端均需保留有效文本）");
  }
}

function executeMenuMergePrev(localId: string) {
  closeContextMenu();
  if (isMutateLocked.value) {
    return;
  }
  const idx = visibleSegments.value.findIndex((s) => s.localId === localId);
  if (idx <= 0) return;
  const prev = visibleSegments.value[idx - 1];
  if (editor.mergeWithNextSegment(prev.uid)) {
    void focusSegmentTextarea(prev.localId, "end");
  }
}

function executeMenuMergeNext(localId: string) {
  closeContextMenu();
  if (isMutateLocked.value) {
    return;
  }
  if (editor.mergeWithNextSegment(localId)) {
    void focusSegmentTextarea(localId, "end");
  }
}

function executeMenuDelete(localId: string) {
  closeContextMenu();
  const seg = visibleSegments.value.find((s) => s.localId === localId);
  if (seg) {
    handleDeleteSegment(seg);
  }
}

watch(
  visibleSegments,
  async () => {
    await nextTick();
    textareaRefs.forEach((el) => autoResizeTextarea(el));
  },
  { flush: "post" },
);

onMounted(() => {
  textareaRefs.forEach((el) => autoResizeTextarea(el));
});

onBeforeUnmount(() => {
  editor.flushAllPendingHistory();
});
</script>

<template>
  <div
    ref="scrollContainerRef"
    class="workspace-list-canvas flex-1 overflow-y-auto overflow-x-auto px-3 py-2 scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent"
    data-workspace-list-editor=""
    @pointerdown="onListPointerDown"
  >
    <div class="workspace-list-inner">
      <div
        v-for="(seg, index) in visibleSegments"
        :key="seg.localId"
        data-segment-block=""
        :data-segment-id="seg.localId"
        class="segment-block group"
        :class="{
          'segment-line-dirty': isSegmentDirty(seg),
          'segment-line-selected': isSegmentSelected(seg),
          'segment-line-playing': isSegmentPlaying(seg),
          'segment-line-editing': editingLocalId === seg.localId,
          'segment-line-reorder-source': listReorder.draggingSegmentId.value === seg.localId,
          'segment-line-drop-before':
            listReorder.dropTargetSegmentId.value === seg.localId && listReorder.dropIntent.value === 'insert-before',
          'segment-line-drop-after':
            listReorder.dropTargetSegmentId.value === seg.localId && listReorder.dropIntent.value === 'insert-after',
          'segment-line-drop-swap':
            listReorder.dropTargetSegmentId.value === seg.localId && listReorder.dropIntent.value === 'swap',
        }"
        @click="onSegmentSelectClick($event, seg)"
        @dblclick="handleSegmentDblClick($event, seg)"
        @contextmenu="onSegmentContextMenu($event, seg)"
      >
        <!-- 复用原 SegmentBlockNodeView 的 38px 左侧序号/六点拖拽手柄 -->
        <div class="segment-block-gutter">
          <span
            class="segment-reorder-handle"
            draggable="false"
            data-segment-block-handle=""
            :data-segment-id="seg.localId"
            :data-visible="canReorder ? 'true' : 'false'"
            :title="canReorder ? '拖拽调整段顺序' : undefined"
            aria-label="拖拽调整段顺序"
          >
            <span class="segment-reorder-line-number">{{ String(index + 1).padStart(2, "0") }}</span>
            <span class="segment-reorder-grip" aria-hidden="true">
              <svg
                xmlns="http://www.w3.org/2000/svg"
                width="14"
                height="14"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                stroke-width="2"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <circle cx="9" cy="12" r="1" />
                <circle cx="9" cy="5" r="1" />
                <circle cx="9" cy="19" r="1" />
                <circle cx="15" cy="12" r="1" />
                <circle cx="15" cy="5" r="1" />
                <circle cx="15" cy="19" r="1" />
              </svg>
            </span>
          </span>
        </div>

        <!-- 与原 TipTap List 一致的紧贴段末内联流：正文按字宽收缩 + 紧贴停顿胶囊 -->
        <div class="segment-block-content">
          <span class="segment-inline-sizer">
            <span
              :ref="(el) => setMirrorRef(seg.localId, el)"
              class="segment-inline-mirror"
              aria-hidden="true"
            >{{ seg.text || "输入本段文本..." }}</span>
            <textarea
              :ref="(el) => setTextareaRef(seg.localId, el)"
              :value="seg.text"
              :readonly="editingLocalId !== seg.localId"
              :disabled="isMutateLocked"
              rows="1"
              cols="1"
              wrap="off"
              placeholder="输入本段文本..."
              class="segment-inline-textarea"
              data-segment-textarea=""
              @mousedown="handleTextareaMouseDown($event, seg)"
              @input="handleTextareaInput(seg, $event)"
              @focus="handleTextareaFocus(seg)"
              @blur="handleTextareaBlur(seg)"
              @keydown="handleTextareaKeydown(seg, index, $event)"
            />
          </span>

          <!-- 紧贴段末的内联停顿胶囊 -->
          <span
            v-if="index < visibleSegments.length - 1 && edgeAfterByLeftLocalId.get(seg.localId)"
            class="segment-pause-inline"
            data-pause-boundary=""
            :data-edge-id="resolveEdgeSelectionKey(edgeAfterByLeftLocalId.get(seg.localId)!)"
            data-layout-mode="list"
            :data-edge-dirty="edgeAfterByLeftLocalId.get(seg.localId)!.dirty ? 'true' : 'false'"
          >
            <button
              type="button"
              class="pause-boundary-btn"
              :class="getPauseChipClass(edgeAfterByLeftLocalId.get(seg.localId)!)"
              :title="getPauseTitle(edgeAfterByLeftLocalId.get(seg.localId)!)"
              @click.stop="selectPauseEdge(edgeAfterByLeftLocalId.get(seg.localId)!)"
            >
              <span>{{ formatPauseDurationSeconds(edgeAfterByLeftLocalId.get(seg.localId)!.pauseDurationSeconds) }}</span>
            </button>
          </span>

          <!-- 异常或覆盖态精简徽标（紧随其后，正常就绪态零噪音） -->
          <span
            v-if="seg.audioState === 'rendering'"
            class="ml-1.5 inline-flex items-center rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] text-sky-600 dark:text-sky-400"
          >
            生成中
          </span>
          <span
            v-else-if="seg.audioState === 'failed'"
            class="ml-1.5 inline-flex items-center rounded bg-red-500/15 px-1.5 py-0.5 text-[10px] text-red-600 dark:text-red-400"
            :title="seg.lastError || '生成失败'"
          >
            失败
          </span>
          <span
            v-if="seg.bindingOverride || seg.voiceBindingId"
            class="ml-1.5 inline-flex items-center rounded bg-secondary/70 px-1.5 py-0.5 text-[10px] text-muted-fg"
          >
            {{ seg.bindingOverride?.preset_id || seg.bindingOverride?.voice_id || "局部预设" }}
          </span>
          <span
            v-if="seg.frozenSnapshotStatus.includes('snapshot')"
            class="ml-1.5 inline-flex items-center rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] text-amber-600 dark:text-amber-400"
          >
            冻结参考
          </span>
        </div>
      </div>

      <!-- 底部安静的添加新段入口 -->
      <div class="pl-[38px] pt-1">
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs text-muted-fg/70 transition-colors hover:bg-secondary/40 hover:text-foreground active:scale-[0.98] disabled:pointer-events-none disabled:opacity-40"
          :disabled="isMutateLocked"
          data-append-segment-btn=""
          @click="handleAppendSegment"
        >
          + 添加新段
        </button>
      </div>
    </div>

    <!-- 与原宿主一致的拖拽浮层 -->
    <div
      v-if="listReorder.mode.value === 'dragging' && listReorder.draggingSegmentId.value"
      class="workspace-reorder-ghost"
      :style="dragGhostStyle"
    >
      <span v-if="dragGhostLineNumber !== null" class="workspace-reorder-ghost-line">
        {{ String(dragGhostLineNumber).padStart(2, "0") }}
      </span>
      <span class="workspace-reorder-ghost-text">
        {{ dragGhostText || "拖动当前段" }}
      </span>
    </div>

    <SegmentContextMenu
      :visible="contextMenu.visible"
      :x="contextMenu.x"
      :y="contextMenu.y"
      :segment-id="contextMenu.segmentId"
      :can-insert="!isMutateLocked"
      :can-split="!isMutateLocked && Boolean(contextSegment && contextSegment.text.length >= 2)"
      :can-merge-prev="!isMutateLocked && contextSegmentIndex > 0"
      :can-merge-next="!isMutateLocked && contextSegmentIndex >= 0 && contextSegmentIndex < visibleSegments.length - 1"
      :can-delete="!isMutateLocked && visibleSegments.length > 1"
      @close="closeContextMenu"
      @insert-before="executeMenuInsertBefore"
      @insert-after="executeMenuInsertAfter"
      @split="executeMenuSplit"
      @merge-prev="executeMenuMergePrev"
      @merge-next="executeMenuMergeNext"
      @delete="executeMenuDelete"
    />
  </div>
</template>

<style scoped>
.workspace-list-canvas {
  color: var(--color-foreground);
  font-family: inherit;
  font-size: 0.9375rem;
  line-height: 1.75;
  user-select: none;
  -webkit-user-select: none;
}

.workspace-list-inner {
  width: max-content;
  min-width: 100%;
}

.segment-block {
  --segment-block-accent-width: 0px;
  --segment-block-accent-color: transparent;
  position: relative;
  display: flex;
  align-items: stretch;
  white-space: nowrap;
  border-radius: 8px;
  cursor: pointer;
  transition:
    background-color 0.15s ease,
    color 0.3s ease,
    box-shadow 0.15s ease,
    border-color 0.15s ease;
}

.segment-block:hover {
  background: rgba(148, 163, 184, 0.08);
}

:global(html.dark) .segment-block:hover {
  background: rgba(148, 163, 184, 0.12);
}

.segment-block:active {
  background: rgba(59, 130, 246, 0.1);
}

.segment-block::before {
  content: "";
  position: absolute;
  inset: 0 auto 0 0;
  width: var(--segment-block-accent-width);
  background: var(--segment-block-accent-color);
  border-top-left-radius: inherit;
  border-bottom-left-radius: inherit;
  pointer-events: none;
}

.segment-block-gutter {
  flex: 0 0 38px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.segment-block-content {
  display: inline-flex;
  align-items: baseline;
  min-width: 0;
  padding: 6px 10px 6px 0;
  white-space: nowrap;
}

.segment-inline-sizer {
  position: relative;
  display: inline-grid;
  align-items: baseline;
  vertical-align: baseline;
}

.segment-inline-mirror {
  grid-area: 1 / 1;
  visibility: hidden;
  white-space: pre;
  font: inherit;
  line-height: 1.75;
  padding: 0 2px 0 0;
}

.segment-inline-textarea {
  grid-area: 1 / 1;
  width: 100%;
  min-width: 0;
  height: 100%;
  resize: none;
  overflow: hidden;
  white-space: pre;
  border: none;
  background: transparent;
  padding: 0 2px 0 0;
  margin: 0;
  color: inherit;
  font: inherit;
  line-height: 1.75;
  outline: none;
}

.segment-inline-textarea[readonly] {
  cursor: pointer;
  pointer-events: none;
  user-select: none;
  -webkit-user-select: none;
}

.segment-inline-textarea:not([readonly]) {
  cursor: text;
  pointer-events: auto;
  user-select: text;
  -webkit-user-select: text;
}

.segment-inline-textarea::placeholder {
  color: var(--color-muted-fg);
  opacity: 0.5;
}

.segment-pause-inline {
  display: inline-block;
  margin-left: 0.25rem;
  vertical-align: baseline;
}

.segment-reorder-handle {
  position: relative;
  display: inline-flex;
  height: 24px;
  width: 24px;
  transform: translateZ(0);
  will-change: transform, opacity, background-color;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-radius: 6px;
  color: var(--color-muted-fg);
  transition:
    background-color 0.15s ease,
    color 0.15s ease,
    opacity 0.15s ease;
}

.segment-reorder-line-number {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.04em;
  opacity: 0.85;
  transition: opacity 0.15s ease;
}

.segment-reorder-grip {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  opacity: 0;
  transition: opacity 0.15s ease;
}

.segment-reorder-handle:hover {
  background: rgba(148, 163, 184, 0.12);
  color: var(--color-foreground);
}

:global(html.dark) .segment-reorder-handle:hover {
  background: rgba(148, 163, 184, 0.18);
}

.segment-reorder-handle[data-visible="true"] {
  cursor: grab;
}

.segment-block.segment-line-reorder-source .segment-reorder-handle[data-visible="true"] {
  cursor: grabbing;
}

.segment-block:hover .segment-reorder-handle[data-visible="true"] .segment-reorder-line-number,
.segment-reorder-handle:hover .segment-reorder-line-number {
  opacity: 0;
}

.segment-block:hover .segment-reorder-handle[data-visible="true"] .segment-reorder-grip {
  opacity: 0.72;
}

.segment-reorder-handle:hover .segment-reorder-grip {
  opacity: 0.9;
}

.segment-reorder-handle[data-visible="false"] {
  pointer-events: none;
}

.segment-reorder-handle[data-visible="false"] .segment-reorder-grip {
  opacity: 0;
}

.segment-block.segment-line-dirty {
  --segment-block-accent-width: 3px;
  --segment-block-accent-color: var(--color-warning);
  background: rgba(245, 158, 11, 0.06);
}

:global(html.dark) .segment-block.segment-line-dirty {
  background: rgba(245, 158, 11, 0.1);
}

.segment-block.segment-line-selected {
  background: rgba(59, 130, 246, 0.12);
}

:global(html.dark) .segment-block.segment-line-selected {
  background: rgba(96, 165, 250, 0.18);
}

.segment-block:is(
    .segment-line-dirty,
    .segment-line-selected,
    .segment-line-editing,
    .segment-line-reorder-source,
    .segment-line-drop-swap
  ):has(
    + .segment-block:is(
      .segment-line-dirty,
      .segment-line-selected,
      .segment-line-editing,
      .segment-line-reorder-source,
      .segment-line-drop-swap
    )
  ) {
  border-bottom-left-radius: 0;
  border-bottom-right-radius: 0;
}

.segment-block:is(
    .segment-line-dirty,
    .segment-line-selected,
    .segment-line-editing,
    .segment-line-reorder-source,
    .segment-line-drop-swap
  )
  + .segment-block:is(
    .segment-line-dirty,
    .segment-line-selected,
    .segment-line-editing,
    .segment-line-reorder-source,
    .segment-line-drop-swap
  ) {
  border-top-left-radius: 0;
  border-top-right-radius: 0;
}

.segment-block.segment-line-playing {
  color: var(--color-accent);
  font-weight: 700;
}

.segment-block.segment-line-reorder-source {
  background: rgba(59, 130, 246, 0.08);
  box-shadow: inset 0 0 0 1px rgba(59, 130, 246, 0.22);
}

:global(html.dark) .segment-block.segment-line-reorder-source {
  background: rgba(96, 165, 250, 0.14);
  box-shadow: inset 0 0 0 1px rgba(96, 165, 250, 0.28);
}

.segment-block.segment-line-drop-swap {
  box-shadow: inset 0 0 0 1px rgba(14, 165, 233, 0.38);
  background: rgba(14, 165, 233, 0.08);
}

.segment-block.segment-line-drop-before {
  box-shadow: inset 0 2px 0 0 rgba(14, 165, 233, 0.8);
  border-top-left-radius: 0;
  border-top-right-radius: 0;
}

.segment-block.segment-line-drop-after {
  box-shadow: inset 0 -2px 0 0 rgba(14, 165, 233, 0.8);
  border-bottom-left-radius: 0;
  border-bottom-right-radius: 0;
}

.pause-boundary-btn {
  box-sizing: border-box;
  display: inline-flex;
  align-items: center;
  gap: 0.25rem;
  height: 19.62px;
  padding-block: 0;
  font-size: 11px;
  line-height: normal;
  vertical-align: baseline;
  cursor: pointer;
  transition:
    background-color 0.15s ease,
    color 0.2s ease,
    border-color 0.15s ease,
    box-shadow 0.15s ease,
    transform 0.1s ease;
}

.pause-boundary-btn:hover {
  background: rgba(59, 130, 246, 0.12);
  border-color: rgba(59, 130, 246, 0.38);
  color: rgb(37 99 235);
}

:global(html.dark) .pause-boundary-btn:hover {
  background: rgba(96, 165, 250, 0.2);
  border-color: rgba(96, 165, 250, 0.45);
  color: rgb(147 197 253);
}

.pause-boundary-btn:active {
  transform: scale(0.94);
  background: rgba(59, 130, 246, 0.22);
}

.pause-boundary-selected {
  background: rgba(59, 130, 246, 0.16);
  border-color: rgba(59, 130, 246, 0.5);
  color: rgb(37 99 235);
  box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.18);
}

:global(html.dark) .pause-boundary-selected {
  background: rgba(96, 165, 250, 0.22);
  border-color: rgba(96, 165, 250, 0.55);
  color: rgb(147 197 253);
  box-shadow: 0 0 0 2px rgba(96, 165, 250, 0.22);
}

.workspace-reorder-ghost {
  position: fixed;
  z-index: 40;
  display: inline-flex;
  max-width: min(520px, calc(100vw - 32px));
  align-items: center;
  gap: 10px;
  border: 1px solid rgba(15, 23, 42, 0.08);
  background: rgba(255, 255, 255, 0.94);
  box-shadow: 0 18px 40px rgba(15, 23, 42, 0.16);
  border-radius: 12px;
  padding: 10px 12px;
  pointer-events: none;
  backdrop-filter: blur(10px);
}

:global(html.dark) .workspace-reorder-ghost {
  border-color: rgba(148, 163, 184, 0.16);
  background: rgba(15, 23, 42, 0.92);
  box-shadow: 0 20px 44px rgba(2, 6, 23, 0.42);
}

.workspace-reorder-ghost-line {
  flex: 0 0 auto;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  color: var(--color-muted-fg);
}

.workspace-reorder-ghost-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-foreground);
}
</style>
