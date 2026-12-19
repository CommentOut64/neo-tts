import { Extension } from "@tiptap/core";
import type { Node as PMNode } from "@tiptap/pm/model";
import { Plugin, PluginKey, type EditorState, type Transaction } from "@tiptap/pm/state";
import { Decoration, DecorationSet } from "@tiptap/pm/view";

import { normalizeEditorPastedText } from "./documentModel";

export const COMPOSITION_PROGRAMMATIC_META = "compositionProgrammatic";
export const COMPOSITION_DECORATION_META = "compositionDecoration";

export interface CompositionDecorationProjection {
  playingUid: string | null;
  selectedUids: ReadonlySet<string>;
  dirtyUids: ReadonlySet<string>;
  dirtyEdgeKeys: ReadonlySet<string>;
  selectedEdgeKey: string | null;
}

export interface PauseBoundaryViewContext {
  dirtyEdgeIds: ReadonlySet<string>;
  selectedEdgeId: string | null;
}

export interface CompositionEdgeTopologyItem {
  paragraphIndex: number;
  leftSegmentId: string | null;
  rightSegmentId: string | null;
  crossBlock: boolean;
}

export interface CompositionDocTopology {
  paragraphCount: number;
  edges: CompositionEdgeTopologyItem[];
}

export interface CompositionSlotRange {
  segmentId: string;
  from: number;
  to: number;
  text: string;
}

export interface CompositionPluginState {
  projection: CompositionDecorationProjection;
  decorations: DecorationSet;
}

export const compositionSandboxPluginKey = new PluginKey<CompositionPluginState>(
  "compositionSandbox",
);

export function createEmptyDecorationProjection(): CompositionDecorationProjection {
  return {
    playingUid: null,
    selectedUids: new Set<string>(),
    dirtyUids: new Set<string>(),
    dirtyEdgeKeys: new Set<string>(),
    selectedEdgeKey: null,
  };
}

/**
 * 提取 PM 文档拓扑：段落数量与有序 pauseBoundary 节点归属。
 */
export function extractDocTopology(doc: PMNode): CompositionDocTopology {
  const edges: CompositionEdgeTopologyItem[] = [];
  let paragraphCount = 0;

  doc.forEach((child, _offset, index) => {
    if (child.type.name === "paragraph") {
      paragraphCount += 1;
      child.descendants((node) => {
        if (node.type.name === "pauseBoundary") {
          edges.push({
            paragraphIndex: index,
            leftSegmentId: typeof node.attrs.leftSegmentId === "string" ? node.attrs.leftSegmentId : null,
            rightSegmentId: typeof node.attrs.rightSegmentId === "string" ? node.attrs.rightSegmentId : null,
            crossBlock: Boolean(node.attrs.crossBlock),
          });
        }
      });
    }
  });

  return { paragraphCount, edges };
}

/**
 * 判断两个 PM 文档是否保持完全相同的段落分块与有序边拓扑。
 */
export function isTopologyPreserved(oldDoc: PMNode, newDoc: PMNode): boolean {
  const prev = extractDocTopology(oldDoc);
  const next = extractDocTopology(newDoc);
  if (prev.paragraphCount !== next.paragraphCount) {
    return false;
  }
  if (prev.edges.length !== next.edges.length) {
    return false;
  }
  for (let i = 0; i < prev.edges.length; i += 1) {
    const a = prev.edges[i];
    const b = next.edges[i];
    if (
      a.paragraphIndex !== b.paragraphIndex ||
      a.leftSegmentId !== b.leftSegmentId ||
      a.rightSegmentId !== b.rightSegmentId ||
      a.crossBlock !== b.crossBlock
    ) {
      return false;
    }
  }
  return true;
}

/**
 * 按顺序槽位遍历 PM 文档，提取每个 segmentId 对应的文本区间（支持空槽位）。
 */
export function extractSlotRangesFromPMDoc(
  doc: PMNode,
  orderedSegmentIds: readonly string[],
): CompositionSlotRange[] {
  const textBySegment = new Map<string, { from: number; to: number; text: string }>();

  doc.descendants((node, pos) => {
    if (!node.isText || typeof node.text !== "string") {
      return;
    }
    const anchor = node.marks.find((m) => m.type.name === "segmentAnchor");
    const segId = typeof anchor?.attrs?.segmentId === "string" ? anchor.attrs.segmentId : null;
    if (!segId) {
      return;
    }
    const existing = textBySegment.get(segId);
    if (!existing) {
      textBySegment.set(segId, {
        from: pos,
        to: pos + node.nodeSize,
        text: node.text,
      });
    } else {
      textBySegment.set(segId, {
        from: Math.min(existing.from, pos),
        to: Math.max(existing.to, pos + node.nodeSize),
        text: `${existing.text}${node.text}`,
      });
    }
  });

  return orderedSegmentIds.map((segmentId) => {
    const found = textBySegment.get(segmentId);
    if (found) {
      return { segmentId, ...found };
    }
    return { segmentId, from: -1, to: -1, text: "" };
  });
}

/**
 * 定位 PM 文档中某个文本位置对应的顺序槽位 segmentId（用于空段输入时自动补齐 segmentAnchor）。
 */
export function resolveSlotSegmentIdAtPos(
  doc: PMNode,
  pos: number,
  orderedSegmentIds: readonly string[],
): string | null {
  if (orderedSegmentIds.length === 0) {
    return null;
  }
  let lastBoundaryRight: string | null = null;
  let nextBoundaryLeft: string | null = null;

  doc.descendants((node, nodePos) => {
    if (node.type.name !== "pauseBoundary") {
      return;
    }
    if (nodePos < pos) {
      if (typeof node.attrs.rightSegmentId === "string") {
        lastBoundaryRight = node.attrs.rightSegmentId;
      }
    } else if (nextBoundaryLeft === null && typeof node.attrs.leftSegmentId === "string") {
      nextBoundaryLeft = node.attrs.leftSegmentId;
    }
  });

  if (lastBoundaryRight && orderedSegmentIds.includes(lastBoundaryRight)) {
    return lastBoundaryRight;
  }
  if (nextBoundaryLeft && orderedSegmentIds.includes(nextBoundaryLeft)) {
    return nextBoundaryLeft;
  }
  return orderedSegmentIds[0] ?? null;
}

/**
 * 单一 StateField 直接遍历 state.doc 构建 inline DecorationSet（零 editor.getJSON() 与双份 renderMap）。
 */
export function buildCompositionDecorations(
  doc: PMNode,
  projection: CompositionDecorationProjection,
): DecorationSet {
  const ranges: Array<{ segmentId: string; from: number; to: number }> = [];

  doc.descendants((node, pos) => {
    if (!node.isText || !node.text) {
      return;
    }
    const anchor = node.marks.find((m) => m.type.name === "segmentAnchor");
    const segId = typeof anchor?.attrs?.segmentId === "string" ? anchor.attrs.segmentId : null;
    if (!segId) {
      return;
    }
    ranges.push({
      segmentId: segId,
      from: pos,
      to: pos + node.nodeSize,
    });
  });

  if (ranges.length === 0) {
    return DecorationSet.empty;
  }

  const decorations: Decoration[] = ranges.map((range, index) => {
    const prev = ranges[index - 1];
    const next = ranges[index + 1];
    const joinsPrev = prev?.segmentId === range.segmentId && prev.to === range.from;
    const joinsNext = next?.segmentId === range.segmentId && range.to === next.from;
    const role = !joinsPrev && !joinsNext
      ? "single"
      : !joinsPrev
        ? "start"
        : !joinsNext
          ? "end"
          : "middle";

    const classes = ["segment-fragment", `segment-fragment-${role}`];
    if (projection.dirtyUids.has(range.segmentId)) {
      classes.push("segment-dirty");
    }
    if (projection.playingUid === range.segmentId) {
      classes.push("segment-playing");
    }
    if (projection.selectedUids.has(range.segmentId)) {
      classes.push("segment-selected");
    }

    return Decoration.inline(range.from, range.to, {
      class: classes.join(" "),
      "data-segment-id": range.segmentId,
    });
  });

  return DecorationSet.create(doc, decorations);
}

export interface CompositionSandboxPluginOptions {
  getOrderedSegmentIds: () => readonly string[];
  onRejectedTopologyEdit?: () => void;
}

export function createCompositionSandboxProseMirrorPlugin(
  options: CompositionSandboxPluginOptions,
): Plugin<CompositionPluginState> {
  return new Plugin<CompositionPluginState>({
    key: compositionSandboxPluginKey,

    state: {
      init(_config, instance) {
        const projection = createEmptyDecorationProjection();
        return {
          projection,
          decorations: buildCompositionDecorations(instance.doc, projection),
        };
      },

      apply(tr, pluginState, _oldState, newState) {
        const nextProjection =
          (tr.getMeta(COMPOSITION_DECORATION_META) as CompositionDecorationProjection | undefined) ??
          pluginState.projection;
        const shouldRebuild =
          tr.docChanged || tr.getMeta(COMPOSITION_DECORATION_META) !== undefined;
        if (!shouldRebuild) {
          return pluginState;
        }
        return {
          projection: nextProjection,
          decorations: buildCompositionDecorations(newState.doc, nextProjection),
        };
      },
    },

    filterTransaction(tr: Transaction, state: EditorState) {
      if (!tr.docChanged || tr.getMeta(COMPOSITION_PROGRAMMATIC_META)) {
        return true;
      }
      // 无论是否处于 IME 组合期间，均严格拦截段落数或 pauseBoundary 拓扑破坏
      const preserved = isTopologyPreserved(state.doc, tr.doc);
      if (!preserved) {
        options.onRejectedTopologyEdit?.();
      }
      return preserved;
    },

    appendTransaction(transactions, _oldState, newState) {
      if (!transactions.some((tr) => tr.docChanged)) {
        return null;
      }
      const anchorMarkType = newState.schema.marks.segmentAnchor;
      if (!anchorMarkType) {
        return null;
      }
      const orderedIds = options.getOrderedSegmentIds();
      if (orderedIds.length === 0) {
        return null;
      }

      let tr: Transaction | null = null;
      newState.doc.descendants((node, pos) => {
        if (!node.isText || !node.text) {
          return;
        }
        const hasValidAnchor = node.marks.some(
          (m) => m.type === anchorMarkType && typeof m.attrs.segmentId === "string" && m.attrs.segmentId.length > 0,
        );
        if (hasValidAnchor) {
          return;
        }
        const targetSegId = resolveSlotSegmentIdAtPos(newState.doc, pos, orderedIds);
        if (!targetSegId) {
          return;
        }
        if (!tr) {
          tr = newState.tr.setMeta(COMPOSITION_PROGRAMMATIC_META, true);
        }
        tr.addMark(pos, pos + node.nodeSize, anchorMarkType.create({ segmentId: targetSegId }));
      });

      return tr;
    },

    props: {
      decorations(state) {
        return compositionSandboxPluginKey.getState(state)?.decorations ?? DecorationSet.empty;
      },

      handleKeyDown(_view, event) {
        // 组合视图禁用 Enter / Shift+Enter 拆段（结构变更请切回列表视图）
        if (event.key === "Enter" && !event.isComposing) {
          event.preventDefault();
          return true;
        }
        return false;
      },

      handlePaste(view, event) {
        const raw = event.clipboardData?.getData("text/plain");
        if (typeof raw !== "string") {
          return false;
        }
        const normalized = normalizeEditorPastedText(raw);
        if (normalized === raw) {
          return false;
        }
        event.preventDefault();
        const { from, to } = view.state.selection;
        view.dispatch(view.state.tr.insertText(normalized, from, to));
        return true;
      },
    },
  });
}

export const CompositionSandboxExtension = Extension.create<CompositionSandboxPluginOptions>({
  name: "compositionSandbox",

  addOptions() {
    return {
      getOrderedSegmentIds: () => [],
    };
  },

  addProseMirrorPlugins() {
    return [createCompositionSandboxProseMirrorPlugin(this.options)];
  },
});
