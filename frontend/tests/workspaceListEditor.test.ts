import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { buildCompositionLayoutDocument } from "../src/components/workspace/workspace-editor/buildCompositionLayoutDocument";
import { buildWorkspaceSemanticDocument } from "../src/components/workspace/workspace-editor/buildWorkspaceSemanticDocument";
import { normalizeEditorPastedText } from "../src/components/workspace/workspace-editor/documentModel";

const baseDir = dirname(fileURLToPath(import.meta.url));

function readSrc(relPath: string) {
  return readFileSync(resolve(baseDir, relPath), "utf8");
}

describe("WorkspaceListEditor & WorkspaceCompositionSandbox (S5-3)", () => {
  it("纯 Vue List 编辑器使用原生自适应 textarea 与 SegmentStore 直接交互，不依赖 TipTap 胶囊", () => {
    const listSrc = readSrc("../src/components/workspace/WorkspaceListEditor.vue");
    expect(listSrc).toContain("<textarea");
    expect(listSrc).toContain("useSegmentStore");
    expect(listSrc).toContain("useWorkspaceListReorder");
    expect(listSrc).toContain("SegmentContextMenu");
    expect(listSrc).toContain("segmentStore.splitSegment");
    expect(listSrc).toContain("segmentStore.mergeWithPrev");
    expect(listSrc).toContain("+ 添加新段");
    expect(listSrc).not.toContain("data-segment-play-btn");
    expect(listSrc).not.toContain("data-segment-rerender-btn");
    expect(listSrc).not.toContain("data-insert-after-btn");
    expect(listSrc).not.toContain("TerminalCapsuleMark");
    expect(listSrc).not.toContain("terminalRegionModel");
  });

  it("组合视图沙箱按需从 SegmentStore 单向生成投影并在结构异常时回滚，不允许破坏段结构", () => {
    const sandboxSrc = readSrc("../src/components/workspace/WorkspaceCompositionSandbox.vue");
    const hostSrc = readSrc("../src/components/workspace/WorkspaceEditorHost.vue");

    expect(hostSrc).toContain('<WorkspaceListEditor v-if="layoutMode === \'list\'" />');
    expect(hostSrc).toContain("<WorkspaceCompositionSandbox v-else />");
    expect(sandboxSrc).toContain("extractAnchorTextsFromDoc");
    expect(sandboxSrc).toContain("segmentStore.updateSegmentText(localId, text)");
    expect(sandboxSrc).toContain("buildCurrentCompositionDoc()");
  });

  it("buildCompositionLayoutDocument 直接从扁平 text 构建 segmentAnchor 节点，无胶囊标记", () => {
    const semantic = buildWorkspaceSemanticDocument({
      sourceText: "第一句。第二句。\n第三句。",
      segments: [
        { segmentId: "seg-1", orderKey: 0, text: "第一句。", renderStatus: "completed", isDirty: false },
        { segmentId: "seg-2", orderKey: 1, text: "第二句。", renderStatus: "pending", isDirty: true },
        { segmentId: "seg-3", orderKey: 2, text: "第三句。", renderStatus: "completed", isDirty: false },
      ],
      edges: [
        {
          edgeId: "edge-1",
          leftSegmentId: "seg-1",
          rightSegmentId: "seg-2",
          pauseDurationSeconds: 0.3,
          boundaryStrategy: "crossfade_only",
        },
        {
          edgeId: "edge-2",
          leftSegmentId: "seg-2",
          rightSegmentId: "seg-3",
          pauseDurationSeconds: 0.5,
          boundaryStrategy: "crossfade_only",
        },
      ],
    });

    const plan = buildCompositionLayoutDocument(semantic);
    expect(plan.layoutMode).toBe("composition");
    const serialized = JSON.stringify(plan.doc);
    expect(serialized).toContain("第一句。");
    expect(serialized).toContain("第二句。");
    expect(serialized).toContain("segmentAnchor");
    expect(serialized).not.toContain("terminalCapsule");
    expect(normalizeEditorPastedText("第一行 \r\n 第二行")).toBe("第一行 第二行");
  });
});
