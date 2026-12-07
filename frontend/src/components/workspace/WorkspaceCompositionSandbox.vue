<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, reactive, ref, watch } from "vue";
import type { JSONContent } from "@tiptap/vue-3";

import { useEditSession } from "@/composables/useEditSession";
import { usePlayback } from "@/composables/usePlayback";
import { useProjectCapability } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useSegmentSelection } from "@/composables/useSegmentSelection";
import { useSegmentStore, type SegmentStoreItem } from "@/composables/useSegmentStore";
import { useWorkspaceAutoplay } from "@/composables/useWorkspaceAutoplay";
import { useWorkspaceProcessing } from "@/composables/useWorkspaceProcessing";
import { buildCompositionLayoutDocument } from "./workspace-editor/buildCompositionLayoutDocument";
import { buildEditorExtensions } from "./workspace-editor/buildEditorExtensions";
import { buildWorkspaceSemanticDocument } from "./workspace-editor/buildWorkspaceSemanticDocument";
import { extractRenderMapFromDoc } from "./workspace-editor/extractRenderMapFromDoc";
import {
  segmentDecorationKey,
  type SegmentDecorationState,
} from "./workspace-editor/segmentDecoration";
import { findCanvasTarget } from "./workspace-editor/workspaceEditorHostModel";

const segmentStore = useSegmentStore();
const editSession = useEditSession();
const segmentSelection = useSegmentSelection();
const { currentCursor, isPlaying, play, seekToSegment } = usePlayback();
const { isAutoPlayEnabled } = useWorkspaceAutoplay();
const runtimeState = useRuntimeState();
const projectCapability = useProjectCapability();
const workspaceProcessing = useWorkspaceProcessing();

const editorRef = ref<{ editor: any } | null>(null);
const sandboxDoc = ref<JSONContent>({ type: "doc", content: [{ type: "paragraph", content: [] }] });
const isApplyingProgrammaticUpdate = ref(false);
const isTypingLocally = ref(false);
let clickPlayTimer: ReturnType<typeof setTimeout> | null = null;

// 与 SegmentDecoration 共享的响应式状态，同时驱动 ProseMirror inline decoration 与 PauseBoundaryNodeView
const decorationState = reactive<SegmentDecorationState>({
  layoutMode: "composition",
  renderMap: null,
  showReorderHandle: false,
  playingId: null,
  playingCursor: null,
  selectedIds: new Set<string>(),
  dirtyIds: new Set<string>(),
  dirtyEdgeIds: new Set<string>(),
  selectedEdgeId: null,
  isEditing: false,
});

const isEditable = computed(
  () =>
    !projectCapability.readOnly.value &&
    projectCapability.canEdit.value &&
    runtimeState.canMutate.value &&
    !workspaceProcessing.isInteractionLocked.value,
);

const customExtensions = buildEditorExtensions({
  onActivateEdge(edgeId) {
    if (edgeId) {
      segmentSelection.selectEdge(edgeId);
    }
  },
});

function buildCurrentCompositionDoc(): JSONContent {
  const ordered = segmentStore.visibleSegments.value;
  const edges = segmentStore.edges.value;

  const semantic = buildWorkspaceSemanticDocument({
    sourceText: editSession.sourceText.value,
    segments: ordered.map((seg, index) => ({
      segmentId: seg.localId,
      orderKey: index,
      text: seg.text,
      renderStatus: seg.audioState === "ready" ? "completed" : "pending",
      isDirty: seg.syncState !== "synced",
    })),
    edges: edges.map((edge) => ({
      edgeId: edge.edgeId ?? `edge:${edge.leftLocalId}->${edge.rightLocalId}`,
      leftSegmentId: edge.leftLocalId,
      rightSegmentId: edge.rightLocalId,
      pauseDurationSeconds: edge.pauseDurationSeconds,
      boundaryStrategy: edge.boundaryStrategy,
    })),
  });
  return buildCompositionLayoutDocument(semantic).doc;
}

const structuralSignature = computed(() => {
  const segs = segmentStore.visibleSegments.value.map((s) => `${s.localId}:${s.text}`).join("\0");
  const edges = segmentStore.edges.value
    .map((e) => `${e.edgeId ?? ""}:${e.leftLocalId}->${e.rightLocalId}`)
    .join("|");
  return `${segs}###${edges}`;
});

const edgeAttrsSignature = computed(() =>
  segmentStore.edges.value
    .map((e) => `${e.edgeId ?? ""}:${e.leftLocalId}:${e.pauseDurationSeconds}:${e.boundaryStrategy}:${e.dirty ? 1 : 0}`)
    .join("|"),
);

function resolveActiveLocalSegmentId(): string | null {
  const cursor = currentCursor.value;
  if (!cursor || cursor.kind !== "segment") {
    return null;
  }
  const match = segmentStore.visibleSegments.value.find(
    (seg) => seg.localId === cursor.segmentId || seg.serverId === cursor.segmentId,
  );
  return match?.localId ?? null;
}

function attachSharedDecorationStorage(editor: any) {
  const storage = editor?.storage as
    | { segmentDecoration?: { state: SegmentDecorationState | null } }
    | undefined;
  if (storage?.segmentDecoration) {
    storage.segmentDecoration.state = decorationState;
  }
}

function syncDecorationState() {
  const editor = editorRef.value?.editor;
  if (!editor) {
    return;
  }
  attachSharedDecorationStorage(editor);

  const orderedLocalIds = segmentStore.visibleSegments.value.map((s) => s.localId);
  const activeLocalId = resolveActiveLocalSegmentId();
  const selectedIds = new Set(
    segmentStore.visibleSegments.value
      .filter(
        (seg) =>
          segmentSelection.isSelected(seg.localId) ||
          (seg.serverId !== null && segmentSelection.isSelected(seg.serverId)),
      )
      .map((seg) => seg.localId),
  );
  const dirtyIds = new Set(
    segmentStore.visibleSegments.value
      .filter((s) => s.syncState !== "synced" || s.audioState === "pending" || s.audioState === "failed")
      .map((s) => s.localId),
  );
  const dirtyEdgeIds = new Set(
    segmentStore.edges.value
      .filter((e) => e.dirty)
      .map((e) => e.edgeId ?? `edge:${e.leftLocalId}->${e.rightLocalId}`),
  );

  const liveJson = editor.getJSON() as JSONContent;
  decorationState.layoutMode = "composition";
  decorationState.renderMap = extractRenderMapFromDoc(liveJson, orderedLocalIds, "composition");
  decorationState.showReorderHandle = false;
  decorationState.playingId = activeLocalId;
  decorationState.playingCursor =
    activeLocalId && currentCursor.value && currentCursor.value.kind === "segment"
      ? { ...currentCursor.value, segmentId: activeLocalId }
      : currentCursor.value;
  decorationState.selectedIds = selectedIds;
  decorationState.dirtyIds = dirtyIds;
  decorationState.dirtyEdgeIds = dirtyEdgeIds;
  decorationState.selectedEdgeId = segmentSelection.selectedEdgeId.value;
  decorationState.isEditing = false;

  editor.view.dispatch(
    editor.state.tr.setMeta(segmentDecorationKey, { updatedAt: Date.now() }),
  );
}

function syncPauseBoundaryAttrs() {
  const editor = editorRef.value?.editor;
  if (!editor) {
    return;
  }
  const edgeByLeft = new Map(
    segmentStore.edges.value.map((edge) => [edge.leftLocalId, edge]),
  );
  const tr = editor.state.tr;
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
    const nextEdgeId = edge.edgeId ?? `edge:${edge.leftLocalId}->${edge.rightLocalId}`;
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
    isApplyingProgrammaticUpdate.value = true;
    try {
      editor.view.dispatch(tr);
    } finally {
      isApplyingProgrammaticUpdate.value = false;
    }
  }
}

watch(
  structuralSignature,
  () => {
    if (isTypingLocally.value) {
      return;
    }
    isApplyingProgrammaticUpdate.value = true;
    try {
      sandboxDoc.value = buildCurrentCompositionDoc();
      if (editorRef.value?.editor) {
        editorRef.value.editor.commands.setContent(sandboxDoc.value, false);
        void nextTick(syncDecorationState);
      }
    } finally {
      isApplyingProgrammaticUpdate.value = false;
    }
  },
  { immediate: true },
);

watch(edgeAttrsSignature, () => {
  syncPauseBoundaryAttrs();
  syncDecorationState();
});

watch(
  [
    () => currentCursor.value,
    () => segmentSelection.selectedSegmentIds.value,
    () => segmentSelection.selectedEdgeId.value,
    () => segmentStore.visibleSegments.value,
    () => segmentStore.edges.value,
    isEditable,
  ],
  () => {
    void nextTick(() => {
      syncDecorationState();
      if (editorRef.value?.editor) {
        editorRef.value.editor.setEditable(isEditable.value);
      }
    });
  },
  { deep: true },
);

function extractAnchorTextsFromDoc(doc: JSONContent): Array<[string, string]> | null {
  const expectedOrder = segmentStore.visibleSegments.value.map((s) => s.localId);
  const grouped = new Map<string, string>();
  const seenOrder: string[] = [];

  function walk(node: JSONContent | undefined) {
    if (!node) {
      return;
    }
    if (node.type === "text" && typeof node.text === "string") {
      const anchorMark = node.marks?.find((m) => m.type === "segmentAnchor");
      const segId =
        typeof anchorMark?.attrs?.segmentId === "string"
          ? anchorMark.attrs.segmentId
          : null;
      if (segId) {
        if (!grouped.has(segId)) {
          seenOrder.push(segId);
          grouped.set(segId, node.text);
        } else {
          grouped.set(segId, `${grouped.get(segId)}${node.text}`);
        }
      }
    }
    for (const child of node.content ?? []) {
      walk(child);
    }
  }

  walk(doc);
  if (
    seenOrder.length !== expectedOrder.length ||
    seenOrder.some((id, idx) => id !== expectedOrder[idx])
  ) {
    return null;
  }
  return seenOrder.map((id) => [id, grouped.get(id) ?? ""]);
}

function onDocUpdate(nextDoc: JSONContent) {
  if (isApplyingProgrammaticUpdate.value) {
    return;
  }
  const extracted = extractAnchorTextsFromDoc(nextDoc);
  if (!extracted) {
    // 组合视图沙箱禁止跨段结构破坏，立即单向回滚自 Store 投影
    isApplyingProgrammaticUpdate.value = true;
    try {
      const canonical = buildCurrentCompositionDoc();
      sandboxDoc.value = canonical;
      editorRef.value?.editor?.commands.setContent(canonical, false);
      syncDecorationState();
    } finally {
      isApplyingProgrammaticUpdate.value = false;
    }
    return;
  }

  isTypingLocally.value = true;
  try {
    for (const [localId, text] of extracted) {
      segmentStore.updateSegmentText(localId, text);
    }
  } finally {
    isTypingLocally.value = false;
  }
  void nextTick(syncDecorationState);
}

function scheduleSegmentAutoPlay(seg: SegmentStoreItem) {
  if (
    !isAutoPlayEnabled.value ||
    !seg.serverId ||
    seg.audioState !== "ready" ||
    seg.syncState !== "synced"
  ) {
    return;
  }
  if (clickPlayTimer !== null) {
    clearTimeout(clickPlayTimer);
    clickPlayTimer = null;
  }
  const serverId = seg.serverId;
  clickPlayTimer = setTimeout(() => {
    clickPlayTimer = null;
    if (!isAutoPlayEnabled.value) {
      return;
    }
    void (async () => {
      await seekToSegment(serverId);
      if (!isPlaying.value) {
        await play();
      }
    })();
  }, 200);
}

function onCanvasClick(event: MouseEvent) {
  const target = findCanvasTarget(event.target instanceof Element ? event.target : null);
  if (!target) {
    segmentSelection.clearSelection();
    return;
  }

  if (target.type === "edge" && target.edgeId) {
    segmentSelection.selectEdge(target.edgeId);
    return;
  }

  if (target.type !== "segment" || !target.segmentId) {
    segmentSelection.clearSelection();
    return;
  }

  const seg = segmentStore.visibleSegments.value.find((s) => s.localId === target.segmentId);
  if (!seg) {
    return;
  }

  const selectionKey = seg.serverId ?? seg.localId;
  const allKeys = segmentStore.visibleSegments.value.map((s) => s.serverId ?? s.localId);
  if (event.shiftKey) {
    segmentSelection.rangeSelect(selectionKey, allKeys);
  } else if (event.ctrlKey || event.metaKey) {
    segmentSelection.toggleSelect(selectionKey);
  } else {
    segmentSelection.select(selectionKey);
    scheduleSegmentAutoPlay(seg);
  }
}

function onEditorCreate() {
  if (editorRef.value?.editor) {
    editorRef.value.editor.setEditable(isEditable.value);
    syncDecorationState();
  }
}

onBeforeUnmount(() => {
  if (clickPlayTimer !== null) {
    clearTimeout(clickPlayTimer);
    clickPlayTimer = null;
  }
  segmentStore.flushTypingHistory();
});
</script>

<template>
  <div
    class="editor-layout-composition flex-1 overflow-y-auto overflow-x-hidden w-full scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent"
    data-workspace-composition-sandbox=""
    @click="onCanvasClick"
  >
    <UEditor
      ref="editorRef"
      :model-value="sandboxDoc"
      content-type="json"
      :on-create="onEditorCreate"
      :extensions="customExtensions"
      :starter-kit="{ heading: false, horizontalRule: false, blockquote: false, codeBlock: false }"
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
