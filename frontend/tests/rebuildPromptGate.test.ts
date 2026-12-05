import { describe, expect, it } from "vitest";
import { createRebuildPromptGate } from "../src/components/workspace/rebuildPromptGate";

describe("重建确认门禁", () => {
  it("同一确认未结束时重复 watcher 不能再打开弹窗", () => {
    const gate = createRebuildPromptGate();
    const ticket = gate.begin("doc-1:revision-2")!;
    expect(gate.begin("doc-1:revision-2")).toBeNull();
    expect(gate.begin("doc-1:revision-3")).toBeNull();
    expect(gate.isCurrent(ticket, "doc-1:revision-2")).toBe(true);
  });

  it("切工程、切输入稿及卸载后，旧确认不能重建新上下文", () => {
    const gate = createRebuildPromptGate();
    const stale = gate.begin("doc-1:revision-2")!;
    expect(gate.isCurrent(stale, "doc-2:revision-2")).toBe(false);
    expect(gate.isCurrent(stale, "doc-1:revision-3")).toBe(false);
    gate.invalidate();
    const current = gate.begin("doc-1:revision-2")!;
    expect(gate.isCurrent(stale, "doc-1:revision-2")).toBe(false);
    expect(gate.isCurrent(current, "doc-1:revision-2")).toBe(true);
  });
});
