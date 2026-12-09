<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from "vue";
import type { JSONContent } from "@tiptap/vue-3";

import { useEditSession } from "@/composables/useEditSession";
import { usePlayback } from "@/composables/usePlayback";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
import { edgePairKey } from "@/utils/workspaceDocKernel";
import { buildCompositionLayoutDocument } from "./workspace-editor/buildCompositionLayoutDocument";
import { buildEditorExtensions } from "./workspace-editor/buildEditorExtensions";
import { buildWorkspaceSemanticDocument } from "./workspace-editor/buildWorkspaceSemanticDocument";
import {
  COMPOSITION_DECORATION_META,
  COMPOSITION_PROGRAMMATIC_META,
  extractSlotRangesFromPMDoc,
  type CompositionDecorationProjection,
  type PauseBoundaryViewContext,
} from "./workspace-editor/compositionSandboxPlugin";

const workspaceEditor = useWorkspaceEditor();
const editSession = useEditSession();
const { currentCursor } = usePlayback();
const runtimeState = useRuntimeState();
const projectCapability = useProjectCapability();
const workspaceProcessing = useWorkspaceProcessing();

const editorRef = ref<{ editor: any } | null>(null);
const sandboxDoc = ref<JSONContent>({ type: "doc", content: [{ type: "paragraph", content: [] }] });
const isCompositionEditing = workspaceEditor.isCompositionEditing;
let isComposingIme = false;
let pendingProjectionAfterIme = false;
let lastTopologyKey = "";

// 响应式只读上下文，驱动 PauseBoundaryNodeView 同步高亮与脏态，不写入 editor.storage
const edgeViewState = reactive<PauseBoundaryViewContext>({
  dirtyEdgeIds: new Set<string>(),
  selectedEdgeId: null,
});

const canEnterEditMode = computed(
  () =>
    workspaceEditor.canWriteLocal.value &&
    !projectCapability.readOnly.value &&
    projectCapability.canEdit.value &&
    runtimeState.canMutate.value &&
    !workspaceProcessing.isInteractionLocked.value,
);

const isEditable = computed(() => isCompositionEditing.value && canEnterEditMode.value);

const customExtensions = buildEditorExtensions({
  onActivateEdge(edgeId) {
    if (edgeId) {
      workspaceEditor.selectEdge(edgeId);
    }
  },
  getOrderedSegmentIds: () => workspaceEditor.segments.value.map((s) => s.uid),
  edgeViewState,
});

function buildCurrentCompositionDoc(): JSONContent {
  const ordered = workspaceEditor.segments.value;
  const edges = workspaceEditor.edges.value;
  const diff = workspaceEditor.derivedDiff.value;

  const semantic = buildWorkspaceSemanticDocument({
    sourceText: editSession.sourceText.value,
    segments: ordered.map((seg, index) => ({
      segmentId: seg.uid,
      orderKey: index,
      text: seg.text,
      renderStatus: seg.audioState === "ready" ? "completed" : "pending",
      isDirty:
        !workspaceEditor.streamingCompletedByUid.value[seg.uid] &&
        diff.syncStateByUid[seg.uid] !== "synced",
    })),
    edges: edges.map((edge) => ({
      edgeId: edgePairKey(edge.leftUid, edge.rightUid),
      leftSegmentId: edge.leftUid,
      rightSegmentId: edge.rightUid,
      pauseDurationSeconds: edge.pauseDurationSeconds,
      boundaryStrategy: edge.boundaryStrategy,
    })),
  });
  return buildCompositionLayoutDocument(semantic).doc;
}

const topologyKey = computed(() => {
  const segIds = workspaceEditor.segments.value.map((s) => s.uid).join(",");
  const edgeIds = workspaceEditor.edges.value
    .map((e) => edgePairKey(e.leftUid, e.rightUid))
    .join(",");
  return `${editSession.sourceText.value ?? ""}|${segIds}|${edgeIds}`;
});

const contentSignature = computed(() =>
  workspaceEditor.segments.value.map((s) => `${s.uid}:${s.text}`).join("\0"),
);

const edgeAttrsSignature = computed(() => {
  const diff = workspaceEditor.derivedDiff.value;
  return workspaceEditor.edges.value
    .map((e) => {
      const key = edgePairKey(e.leftUid, e.rightUid);
      return `${key}:${e.pauseDurationSeconds}:${e.boundaryStrategy}:${diff.edgeDirtyByKey[key] ? 1 : 0}`;
    })
    .join("|");
});

function resolveActiveLocalSegmentId(): string | null {
  const cursor = currentCursor.value;
  if (!cursor || cursor.kind !== "segment") {
    return null;
  }
  const match = workspaceEditor.segments.value.find(
    (seg) => seg.uid === cursor.segmentId || seg.serverId === cursor.segmentId,
  );
  return match?.uid ?? null;
}

function dispatchDecorationProjection() {
  const editor = editorRef.value?.editor;
  const sel = workspaceEditor.selection.value;
  const diff = workspaceEditor.derivedDiff.value;
  const selectedUids = new Set(sel.kind === "segments" ? sel.uids : []);
  const dirtyUids = new Set(
    workspaceEditor.segments.value
      .filter((s) => diff.syncStateByUid[s.uid] !== "synced" || s.audioState === "pending" || s.audioState === "failed")
      .map((s) => s.uid),
  );
  const dirtyEdgeKeys = new Set(diff.dirtyEdgeKeys);
  const selectedEdgeKey = sel.kind === "edge" ? sel.edgeKey : null;

  edgeViewState.dirtyEdgeIds = dirtyEdgeKeys;
  edgeViewState.selectedEdgeId = selectedEdgeKey;

  if (!editor) {
    return;
  }
  const projection: CompositionDecorationProjection = {
    playingUid: resolveActiveLocalSegmentId(),
    selectedUids,
    dirtyUids,
    dirtyEdgeKeys,
    selectedEdgeKey,
  };
  editor.view.dispatch(
    editor.state.tr
      .setMeta(COMPOSITION_PROGRAMMATIC_META, true)
      .setMeta(COMPOSITION_DECORATION_META, projection),
  );
}

function syncPauseBoundaryAttrs() {
  const editor = editorRef.value?.editor;
  if (!editor) {
    return;
  }
  const edgeByLeft = new Map(
    workspaceEditor.edges.value.map((edge) => [edge.leftUid, edge]),
  );
  const tr = editor.state.tr
    .setMeta(COMPOSITION_PROGRAMMATIC_META, true)
    .setMeta("addToHistory", false);
  let mutated = false;

  editor.state.doc.descendants((node: any, pos: number) => {
    if (node.type?.name !== "pauseBoundary") {
      return;
    }
    const leftId = node.attrs?.leftSegmentId;
    const edge = typeof leftId === "string" ? edgeByLeft.get(leftId) : undefined;
    if (!edge) {
      return;
    }
    const nextEdgeId = edgePairKey(edge.leftUid, edge.rightUid);
    if (
      node.attrs.edgeId !== nextEdgeId ||
      node.attrs.pauseDurationSeconds !== edge.pauseDurationSeconds ||
      node.attrs.boundaryStrategy !== edge.boundaryStrategy
    ) {
      tr.setNodeMarkup(pos, undefined, {
        ...node.attrs,
        edgeId: nextEdgeId,
        pauseDurationSeconds: edge.pauseDurationSeconds,
        boundaryStrategy: edge.boundaryStrategy,
      });
      mutated = true;
    }
  });

  if (mutated) {
    editor.view.dispatch(tr);
  }
}

/**
 * working -> PM 投影：拓扑未变时仅局部替换变化槽位，不跳光标；拓扑变更才整篇重建。
 */
function projectWorkingToPM() {
  if (isComposingIme) {
    pendingProjectionAfterIme = true;
    return;
  }
  const nextTopologyKey = topologyKey.value;
  const editor = editorRef.value?.editor;

  if (!editor || nextTopologyKey !== lastTopologyKey) {
    lastTopologyKey = nextTopologyKey;
    sandboxDoc.value = buildCurrentCompositionDoc();
    if (editor) {
      const nextPmDoc = editor.schema.nodeFromJSON(sandboxDoc.value);
      const tr = editor.state.tr
        .replaceWith(0, editor.state.doc.content.size, nextPmDoc.content)
        .setMeta(COMPOSITION_PROGRAMMATIC_META, true)
        .setMeta("addToHistory", false);
      editor.view.dispatch(tr);
      dispatchDecorationProjection();
    }
    return;
  }

  // 拓扑相同：按槽位局部 diff，全等不派发，避免光标跳动
  const ordered = workspaceEditor.segments.value;
  const currentSlots = extractSlotRangesFromPMDoc(
    editor.state.doc,
    ordered.map((s) => s.uid),
  );
  const anchorMarkType = editor.state.schema.marks.segmentAnchor;
  const tr = editor.state.tr
    .setMeta(COMPOSITION_PROGRAMMATIC_META, true)
    .setMeta("addToHistory", false);
  let mutated = false;

  // 从后向前替换，避免位置偏移
  for (let i = ordered.length - 1; i >= 0; i -= 1) {
    const seg = ordered[i];
    const slot = currentSlots[i];
    if (!slot || slot.text === seg.text) {
      continue;
    }
    if (slot.from >= 0 && slot.to >= slot.from) {
      if (seg.text.length > 0 && anchorMarkType) {
        const textNode = editor.state.schema.text(seg.text, [
          anchorMarkType.create({ segmentId: seg.uid }),
        ]);
        tr.replaceWith(slot.from, slot.to, textNode);
      } else {
        tr.delete(slot.from, slot.to);
      }
      mutated = true;
    } else {
      // 原为空槽位且现在有文本，需要整篇重建以精准落位
      lastTopologyKey = "";
      projectWorkingToPM();
      return;
    }
  }

  if (mutated) {
    editor.view.dispatch(tr);
  }
  syncPauseBoundaryAttrs();
  dispatchDecorationProjection();
}

watch(
  [topologyKey, contentSignature],
  () => {
    projectWorkingToPM();
  },
  { immediate: true },
);

watch(edgeAttrsSignature, () => {
  if (!isComposingIme) {
    syncPauseBoundaryAttrs();
  }
  dispatchDecorationProjection();
});

watch(
  [
    () => currentCursor.value,
    () => workspaceEditor.selection.value,
    () => workspaceEditor.derivedDiff.value,
    isEditable,
  ],
  () => {
    void nextTick(() => {
      dispatchDecorationProjection();
      if (editorRef.value?.editor) {
        editorRef.value.editor.setEditable(isEditable.value);
      }
    });
  },
);

function onDocUpdate() {
  const editor = editorRef.value?.editor;
  if (!editor) {
    return;
  }
  const ordered = workspaceEditor.segments.value;
  const slots = extractSlotRangesFromPMDoc(
    editor.state.doc,
    ordered.map((s) => s.uid),
  );
  const changedUpdates: Array<{ idOrUid: string; text: string }> = [];
  for (let i = 0; i < ordered.length; i += 1) {
    const seg = ordered[i];
    const slot = slots[i];
    if (slot && slot.text !== seg.text) {
      changedUpdates.push({ idOrUid: seg.uid, text: slot.text });
    }
  }
  if (changedUpdates.length > 0) {
    workspaceEditor.updateMultipleSegmentsText(changedUpdates);
  }
}

function findCanvasTarget(
  target: Element | null,
): { type: "edge"; edgeId: string | null } | { type: "segment"; segmentId: string | null } | null {
  const edgeTarget = target?.closest("[data-edge-id]");
  if (edgeTarget) {
    return { type: "edge", edgeId: edgeTarget.getAttribute("data-edge-id") };
  }
  const segmentTarget = target?.closest("[data-segment-id]");
  if (segmentTarget) {
    return { type: "segment", segmentId: segmentTarget.getAttribute("data-segment-id") };
  }
  return null;
}

function onCanvasClick(event: MouseEvent) {
  const target = findCanvasTarget(event.target instanceof Element ? event.target : null);
  if (!target) {
    if (isCompositionEditing.value) {
      boundDom?.blur();
      workspaceEditor.setCompositionEditing(false);
    }
    workspaceEditor.clearSelection();
    return;
  }
  if (target.type === "edge" && target.edgeId) {
    if (isCompositionEditing.value) {
      boundDom?.blur();
      workspaceEditor.setCompositionEditing(false);
    }
    workspaceEditor.selectEdge(target.edgeId);
    return;
  }
  // 组合编辑态下点击正文用于移动光标，不触发自动播放或覆写段选区（F8）
  if (isCompositionEditing.value) {
    return;
  }
  if (target.type !== "segment" || !target.segmentId) {
    workspaceEditor.clearSelection();
    return;
  }
  const seg = workspaceEditor.segments.value.find((s) => s.uid === target.segmentId);
  if (!seg) {
    return;
  }
  if (event.shiftKey) {
    workspaceEditor.rangeSelectSegment(seg.uid);
  } else if (event.ctrlKey || event.metaKey) {
    workspaceEditor.toggleSelectSegment(seg.uid);
  } else {
    workspaceEditor.selectSegment(seg.uid, { autoPlay: true });
  }
}

watch(canEnterEditMode, (allowed) => {
  if (!allowed && isCompositionEditing.value) {
    workspaceEditor.setCompositionEditing(false);
  }
});

function onCanvasMouseDown(event: MouseEvent) {
  if (!isCompositionEditing.value && event.detail > 1) {
    // 展示态下阻止双击触发浏览器原生框选/选词
    event.preventDefault();
  }
}

function onCanvasDblClick(event: MouseEvent) {
  workspaceEditor.cancelAutoPlayTimer();
  if (!canEnterEditMode.value) {
    return;
  }
  const target = findCanvasTarget(event.target instanceof Element ? event.target : null);
  if (target?.type === "edge") {
    return;
  }
  const editor = editorRef.value?.editor;
  if (!editor) {
    return;
  }
  event.preventDefault();
  window.getSelection()?.removeAllRanges();
  workspaceEditor.setCompositionEditing(true);
  editor.setEditable(true);
  const posAtCoords = editor.view?.posAtCoords?.({ left: event.clientX, top: event.clientY });
  if (posAtCoords && typeof posAtCoords.pos === "number") {
    const targetPos = posAtCoords.pos;
    editor.chain().focus().setTextSelection(targetPos).run();
    void nextTick(() => {
      if (!editor.isDestroyed && isCompositionEditing.value) {
        editor.chain().focus().setTextSelection(targetPos).run();
      }
    });
  } else {
    editor.commands.focus();
  }
}

function handleEditorBlur() {
  if (!isCompositionEditing.value) {
    return;
  }
  workspaceEditor.setCompositionEditing(false);
  workspaceEditor.flushAllPendingHistory();
  if (editorRef.value?.editor) {
    editorRef.value.editor.setEditable(false);
  }
}

function handleEditorKeyDown(event: KeyboardEvent) {
  if (event.key === "Escape" && !event.isComposing && isCompositionEditing.value) {
    event.preventDefault();
    boundDom?.blur();
  }
}

function handleCompositionStart() {
  isComposingIme = true;
}

function handleCompositionEnd() {
  isComposingIme = false;
  if (pendingProjectionAfterIme) {
    pendingProjectionAfterIme = false;
    projectWorkingToPM();
  }
}

let boundDom: HTMLElement | null = null;

function onEditorCreate() {
  const editor = editorRef.value?.editor;
  if (!editor) {
    return;
  }
  editor.setEditable(isEditable.value);
  boundDom = editor.view?.dom ?? null;
  boundDom?.addEventListener("compositionstart", handleCompositionStart);
  boundDom?.addEventListener("compositionend", handleCompositionEnd);
  boundDom?.addEventListener("blur", handleEditorBlur);
  boundDom?.addEventListener("keydown", handleEditorKeyDown);
  lastTopologyKey = "";
  projectWorkingToPM();
}

onBeforeUnmount(() => {
  boundDom?.removeEventListener("compositionstart", handleCompositionStart);
  boundDom?.removeEventListener("compositionend", handleCompositionEnd);
  boundDom?.removeEventListener("blur", handleEditorBlur);
  boundDom?.removeEventListener("keydown", handleEditorKeyDown);
  boundDom = null;
  workspaceEditor.setCompositionEditing(false);
  workspaceEditor.cancelAutoPlayTimer();
  workspaceEditor.flushAllPendingHistory();
});
</script>

<template>
  <div
    class="editor-layout-composition flex-1 overflow-y-auto overflow-x-hidden w-full scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent"
    data-workspace-composition-sandbox=""
    @mousedown="onCanvasMouseDown"
    @click="onCanvasClick"
    @dblclick="onCanvasDblClick"
  >
    <UEditor
      ref="editorRef"
      :model-value="sandboxDoc"
      content-type="json"
      :on-create="onEditorCreate"
      :extensions="customExtensions"
      :starter-kit="{ heading: false, horizontalRule: false, blockquote: false, codeBlock: false, undoRedo: false }"
      :ui="{ base: 'px-3 py-2 min-h-full' }"
      class="min-h-full w-full"
      @update:model-value="onDocUpdate"
    />
  </div>
</template>

<style scoped>
:deep(.ProseMirror) {
  min-height: 100%;
  color: var(--color-foreground);
  font-family: inherit;
  font-size: 0.9375rem;
  line-height: 1.75;
  outline: none;
}

:deep(.ProseMirror[contenteditable="false"]) {
  cursor: default;
  user-select: none;
  -webkit-user-select: none;
}

:deep(.ProseMirror[contenteditable="true"]) {
  user-select: text;
  -webkit-user-select: text;
}

:deep([data-pause-boundary]) {
  user-select: none;
  -webkit-user-select: none;
}

:deep(.ProseMirror ::selection) {
  background: rgba(59, 130, 246, 0.25);
}

:global(html.dark) :deep(.ProseMirror ::selection) {
  background: rgba(96, 165, 250, 0.35);
}

:deep(.ProseMirror > *) {
  margin-top: 0;
  margin-bottom: 0;
}

:deep(.ProseMirror p) {
  margin: 0;
  padding: 6px 10px;
}

:deep(.segment-fragment) {
  --segment-fragment-shadow-color: transparent;
  --segment-fragment-left-shadow: 0 0 0 transparent;
  --segment-fragment-right-shadow: 0 0 0 transparent;
  border-radius: 0;
  box-shadow:
    inset 0 1px 0 var(--segment-fragment-shadow-color),
    inset 0 -1px 0 var(--segment-fragment-shadow-color),
    var(--segment-fragment-left-shadow),
    var(--segment-fragment-right-shadow);
  margin: 0;
  padding: 1px 0;
  transition:
    background-color 0.15s ease,
    color 0.3s ease,
    box-shadow 0.15s ease;
}

:deep(.segment-fragment:hover) {
  background: rgba(148, 163, 184, 0.12);
}

:global(html.dark) :deep(.segment-fragment:hover) {
  background: rgba(148, 163, 184, 0.16);
}

:deep(.segment-fragment-single) {
  --segment-fragment-left-shadow: inset 1px 0 0 var(--segment-fragment-shadow-color);
  --segment-fragment-right-shadow: inset -1px 0 0 var(--segment-fragment-shadow-color);
  border-radius: 4px;
  margin: 0 -2px;
  padding: 1px 2px;
}

:deep(.segment-fragment-start) {
  --segment-fragment-left-shadow: inset 1px 0 0 var(--segment-fragment-shadow-color);
  border-top-left-radius: 4px;
  border-bottom-left-radius: 4px;
  margin-left: -2px;
  padding-left: 2px;
}

:deep(.segment-fragment-end) {
  --segment-fragment-right-shadow: inset -1px 0 0 var(--segment-fragment-shadow-color);
  border-top-right-radius: 4px;
  border-bottom-right-radius: 4px;
  margin-right: -2px;
  padding-right: 2px;
}

:deep(.segment-dirty) {
  --segment-fragment-shadow-color: rgba(245, 158, 11, 0.32);
  background: rgba(245, 158, 11, 0.14);
}

:global(html.dark) :deep(.segment-dirty) {
  --segment-fragment-shadow-color: rgba(251, 191, 36, 0.36);
  background: rgba(245, 158, 11, 0.2);
}

:deep(.segment-playing) {
  color: var(--color-accent);
  font-weight: 700;
}

:deep(.segment-editing-playing) {
  --segment-fragment-shadow-color: color-mix(in srgb, var(--color-accent) 32%, transparent);
  background: color-mix(in srgb, var(--color-accent) 18%, transparent);
}

:global(html.dark) :deep(.segment-editing-playing) {
  --segment-fragment-shadow-color: color-mix(in srgb, var(--color-accent) 38%, transparent);
  background: color-mix(in srgb, var(--color-accent) 24%, transparent);
}

:deep(.segment-selected) {
  background: rgba(59, 130, 246, 0.12);
}

:global(html.dark) :deep(.segment-selected) {
  background: rgba(96, 165, 250, 0.18);
}

:deep(.ProseMirror [data-pause-boundary]) {
  display: inline-block;
  vertical-align: baseline;
}

:deep(.ProseMirror [data-pause-boundary] button) {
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

:deep(.ProseMirror [data-pause-boundary] button:hover) {
  background: rgba(59, 130, 246, 0.12);
  border-color: rgba(59, 130, 246, 0.38);
  color: rgb(37 99 235);
}

:global(html.dark) :deep(.ProseMirror [data-pause-boundary] button:hover) {
  background: rgba(96, 165, 250, 0.2);
  border-color: rgba(96, 165, 250, 0.45);
  color: rgb(147 197 253);
}

:deep(.ProseMirror [data-pause-boundary] button:active) {
  transform: scale(0.94);
  background: rgba(59, 130, 246, 0.22);
}

:deep(.ProseMirror .pause-boundary-dirty) {
  background: rgba(245, 158, 11, 0.12);
  border-color: rgba(245, 158, 11, 0.35);
  box-shadow: inset 0 0 0 1px rgba(245, 158, 11, 0.15);
  color: rgb(217 119 6);
}

:global(html.dark) :deep(.ProseMirror .pause-boundary-dirty) {
  background: rgba(245, 158, 11, 0.16);
  border-color: rgba(245, 158, 11, 0.4);
  color: rgb(251 191 36);
}

:deep(.ProseMirror .pause-boundary-selected) {
  background: rgba(59, 130, 246, 0.16);
  border-color: rgba(59, 130, 246, 0.5);
  color: rgb(37 99 235);
  box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.18);
}

:global(html.dark) :deep(.ProseMirror .pause-boundary-selected) {
  background: rgba(96, 165, 250, 0.22);
  border-color: rgba(96, 165, 250, 0.55);
  color: rgb(147 197 253);
  box-shadow: 0 0 0 2px rgba(96, 165, 250, 0.22);
}
</style>
