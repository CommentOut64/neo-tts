import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { Schema } from "@tiptap/pm/model";
import { EditorState } from "@tiptap/pm/state";
import { describe, expect, it, vi } from "vitest";

import {
  COMPOSITION_DECORATION_META,
  COMPOSITION_PROGRAMMATIC_META,
  compositionSandboxPluginKey,
  createCompositionSandboxProseMirrorPlugin,
  extractDocTopology,
  extractSlotRangesFromPMDoc,
  isTopologyPreserved,
  resolveSlotSegmentIdAtPos,
} from "../src/components/workspace/workspace-editor/compositionSandboxPlugin";

const baseDir = dirname(fileURLToPath(import.meta.url));

const testSchema = new Schema({
  nodes: {
    doc: { content: "paragraph+" },
    paragraph: { content: "(text | pauseBoundary)*" },
    text: { inline: true },
    pauseBoundary: {
      inline: true,
      atom: true,
      attrs: {
        edgeId: { default: null },
        leftSegmentId: { default: null },
        rightSegmentId: { default: null },
        pauseDurationSeconds: { default: 0.3 },
        boundaryStrategy: { default: "crossfade" },
        layoutMode: { default: "composition" },
        crossBlock: { default: false },
      },
    },
  },
  marks: {
    segmentAnchor: {
      attrs: { segmentId: { default: null } },
    },
  },
});

function createTwoSegmentState(options: { crossBlock?: boolean; emptySecond?: boolean } = {}) {
  const anchor = testSchema.marks.segmentAnchor;
  const pause = testSchema.nodes.pauseBoundary.create({
    edgeId: "seg-1::seg-2",
    leftSegmentId: "seg-1",
    rightSegmentId: "seg-2",
    crossBlock: Boolean(options.crossBlock),
  });
  const seg1Text = testSchema.text("第一句。", [anchor.create({ segmentId: "seg-1" })]);
  const seg2Text = options.emptySecond
    ? null
    : testSchema.text("第二句。", [anchor.create({ segmentId: "seg-2" })]);

  const doc = options.crossBlock
    ? testSchema.node("doc", null, [
        testSchema.node("paragraph", null, [seg1Text, pause]),
        testSchema.node("paragraph", null, seg2Text ? [seg2Text] : []),
      ])
    : testSchema.node("doc", null, [
        testSchema.node("paragraph", null, seg2Text ? [seg1Text, pause, seg2Text] : [seg1Text, pause]),
      ]);

  const onRejectedTopologyEdit = vi.fn();
  const plugin = createCompositionSandboxProseMirrorPlugin({
    getOrderedSegmentIds: () => ["seg-1", "seg-2"],
    onRejectedTopologyEdit,
  });

  const state = EditorState.create({ doc, plugins: [plugin] });
  return { state, onRejectedTopologyEdit };
}

describe("compositionSandboxPlugin (Phase 6)", () => {
  it("保留跨输入稿换行分组与 crossBlock 拓扑，不压成一段", () => {
    const { state } = createTwoSegmentState({ crossBlock: true });
    const topo = extractDocTopology(state.doc);
    expect(topo.paragraphCount).toBe(2);
    expect(topo.edges).toHaveLength(1);
    expect(topo.edges[0].crossBlock).toBe(true);
    expect(topo.edges[0].leftSegmentId).toBe("seg-1");
    expect(topo.edges[0].rightSegmentId).toBe("seg-2");
  });

  it("filterTransaction 事前拦截跨边删除/替换，并允许段内合法编辑与 programmatic 重建", () => {
    const { state, onRejectedTopologyEdit } = createTwoSegmentState();

    // 1. 段内插入文本 -> 允许
    const innerTr = state.tr.insertText("补充", 2);
    const nextState = state.apply(innerTr);
    expect(isTopologyPreserved(state.doc, nextState.doc)).toBe(true);
    const slots = extractSlotRangesFromPMDoc(nextState.doc, ["seg-1", "seg-2"]);
    expect(slots[0].text).toBe("第补充一句。");
    expect(slots[1].text).toBe("第二句。");
    expect(onRejectedTopologyEdit).not.toHaveBeenCalled();

    // 2. 跨 pauseBoundary 删除 -> 事前拦截，文档保持不变
    const crossDeleteTr = nextState.tr.delete(2, nextState.doc.content.size - 2);
    const rejectedState = nextState.apply(crossDeleteTr);
    expect(rejectedState.doc.eq(nextState.doc)).toBe(true);
    expect(onRejectedTopologyEdit).toHaveBeenCalledTimes(1);

    // 3. 携带 COMPOSITION_PROGRAMMATIC_META 的事务允许重建拓扑
    const programmaticTr = nextState.tr
      .delete(2, nextState.doc.content.size - 2)
      .setMeta(COMPOSITION_PROGRAMMATIC_META, true);
    const rebuilt = nextState.apply(programmaticTr);
    expect(rebuilt.doc.eq(nextState.doc)).toBe(false);
  });

  it("空槽位输入裸文本时 appendTransaction 自动补齐 segmentAnchor mark 且单步达固定点", () => {
    const { state } = createTwoSegmentState({ emptySecond: true });
    // 在 pauseBoundary 后（空槽位 seg-2）输入无 mark 的裸文本
    const insertPos = state.doc.content.size - 1;
    expect(resolveSlotSegmentIdAtPos(state.doc, insertPos, ["seg-1", "seg-2"])).toBe("seg-2");

    const rawText = testSchema.text("新输入");
    const tr = state.tr.insert(insertPos, rawText);
    const nextState = state.apply(tr);
    const slots = extractSlotRangesFromPMDoc(nextState.doc, ["seg-1", "seg-2"]);
    expect(slots[1].segmentId).toBe("seg-2");
    expect(slots[1].text).toBe("新输入");
  });

  it("单一 StateField 通过 COMPOSITION_DECORATION_META 更新段高亮类名，无需 editor.storage", () => {
    const { state } = createTwoSegmentState();
    const tr = state.tr.setMeta(COMPOSITION_DECORATION_META, {
      playingUid: "seg-1",
      selectedUids: new Set(["seg-2"]),
      dirtyUids: new Set(["seg-2"]),
      dirtyEdgeKeys: new Set(["seg-1::seg-2"]),
      selectedEdgeKey: null,
    });
    const nextState = state.apply(tr);
    const pluginState = compositionSandboxPluginKey.getState(nextState);
    expect(pluginState).toBeTruthy();

    const found = pluginState!.decorations.find();
    expect(found).toHaveLength(2);
    const seg1Class = (found[0] as unknown as { type: { attrs: Record<string, string> } }).type.attrs.class;
    const seg2Class = (found[1] as unknown as { type: { attrs: Record<string, string> } }).type.attrs.class;
    expect(seg1Class).toContain("segment-playing");
    expect(seg2Class).toContain("segment-selected");
    expect(seg2Class).toContain("segment-dirty");
  });

  it("CompositionSandbox 与 PauseBoundaryNodeView 已移除旧重入锁、storage 注入与高频 getJSON", () => {
    const sandboxSrc = readFileSync(
      resolve(baseDir, "../src/components/workspace/WorkspaceCompositionSandbox.vue"),
      "utf8",
    );
    const pauseViewSrc = readFileSync(
      resolve(baseDir, "../src/components/workspace/workspace-editor/PauseBoundaryNodeView.vue"),
      "utf8",
    );
    const hostSrc = readFileSync(
      resolve(baseDir, "../src/components/workspace/WorkspaceEditorHost.vue"),
      "utf8",
    );

    expect(sandboxSrc).not.toContain("isApplyingProgrammaticUpdate");
    expect(sandboxSrc).not.toContain("isTypingLocally");
    expect(sandboxSrc).not.toContain("editor.storage.segmentDecoration");
    expect(sandboxSrc).not.toContain("editor.getJSON()");
    expect(pauseViewSrc).not.toContain("editor.storage");
    expect(pauseViewSrc).toContain("edgeViewState");
    expect(hostSrc).toContain("layoutMode === 'list'");
  });
});
