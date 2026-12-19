import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

import { resolveMainActionButtonState } from "../src/components/workspace/mainActionButtonState";

const mainActionButtonSource = readFileSync(
  resolve(
    dirname(fileURLToPath(import.meta.url)),
    "../src/components/workspace/MainActionButton.vue",
  ),
  "utf8",
);

describe("resolveMainActionButtonState", () => {
  it("空会话且初始化参数齐全时应显示开始生成", () => {
    expect(
      resolveMainActionButtonState({
        sessionStatus: "empty",
        dirtyCount: 0,
        hasReorderDraft: false,
        canRandomDraw: false,
        canInitialize: true,
        canMutate: true,
      }),
    ).toEqual({
      mode: "init",
      label: "开始生成",
      disabled: false,
    });
  });

  it("空会话但初始化参数不完整时应禁用开始生成", () => {
    expect(
      resolveMainActionButtonState({
        sessionStatus: "empty",
        dirtyCount: 0,
        hasReorderDraft: false,
        canRandomDraw: false,
        canInitialize: false,
        canMutate: true,
      }),
    ).toEqual({
      mode: "init",
      label: "开始生成",
      disabled: true,
    });
  });

  it("ready 态无脏段时应显示禁用的重推理(0)", () => {
    expect(
      resolveMainActionButtonState({
        sessionStatus: "ready",
        dirtyCount: 0,
        hasReorderDraft: false,
        canRandomDraw: false,
        canInitialize: true,
        canMutate: true,
      }),
    ).toEqual({
      mode: "rerender",
      label: "重推理(0)",
      disabled: true,
    });
  });

  it("ready 态无脏段且选中单段时应显示可用的重新抽卡", () => {
    expect(
      resolveMainActionButtonState({
        sessionStatus: "ready",
        dirtyCount: 0,
        hasReorderDraft: false,
        canRandomDraw: true,
        canInitialize: true,
        canMutate: true,
      }),
    ).toEqual({
      mode: "random_draw",
      label: "重新抽卡",
      disabled: false,
    });
  });

  it("ready 态有脏段时应显示可用的重推理(n)", () => {
    expect(
      resolveMainActionButtonState({
        sessionStatus: "ready",
        dirtyCount: 3,
        hasReorderDraft: false,
        canRandomDraw: true,
        canInitialize: true,
        canMutate: true,
      }),
    ).toEqual({
      mode: "rerender",
      label: "重推理(3)",
      disabled: false,
    });
  });

  it("运行中时应保留重推理文案但禁用按钮", () => {
    expect(
      resolveMainActionButtonState({
        sessionStatus: "ready",
        dirtyCount: 2,
        hasReorderDraft: false,
        canRandomDraw: false,
        canInitialize: true,
        canMutate: false,
      }),
    ).toEqual({
      mode: "rerender",
      label: "重推理(2)",
      disabled: true,
    });
  });

  it("存在重排草稿时主按钮应切换为应用重排", () => {
    expect(
      resolveMainActionButtonState({
        sessionStatus: "ready",
        dirtyCount: 3,
        hasReorderDraft: true,
        canRandomDraw: true,
        canInitialize: true,
        canMutate: true,
      }),
    ).toEqual({
      mode: "apply_reorder",
      label: "应用重排",
      disabled: false,
    });
  });

  it("主按钮接入 useWorkspaceEditor 单步提交与抽卡，不再直接发起裸请求", () => {
    expect(mainActionButtonSource).toContain("useWorkspaceEditor");
    expect(mainActionButtonSource).toContain("editor.submitApplyChanges");
    expect(mainActionButtonSource).toContain("editor.randomDraw");
    expect(mainActionButtonSource).not.toContain("applyChanges(");
    expect(mainActionButtonSource).not.toContain("rerenderSegment(");
    expect(mainActionButtonSource).not.toContain("请先提交或放弃暂存的参数配置");
  });

  it("主按钮应从单段选择解析重新抽卡目标，并用独立处理路径触发", () => {
    expect(mainActionButtonSource).toContain("editor.selection.value");
    expect(mainActionButtonSource).toContain("randomDrawSegmentId");
    expect(mainActionButtonSource).toContain('buttonState.value.mode === "random_draw"');
  });
});
