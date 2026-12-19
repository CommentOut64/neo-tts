import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

function resolveFromTests(relativePath: string) {
  return resolve(dirname(fileURLToPath(import.meta.url)), relativePath);
}

const sharedParameterScopePanelSource = readFileSync(
  resolveFromTests("../src/components/workspace/parameter-panel/SharedParameterScopePanel.vue"),
  "utf8",
);
const modelPresetSelectorSource = readFileSync(
  resolveFromTests("../src/components/workspace/parameter-panel/ModelPresetSelector.vue"),
  "utf8",
);

describe("shared parameter scope panel (S5-4 模型 → 预设两级树)", () => {
  it("作用域面板委托统一的模型 → 预设选择器，不再局部拼接 legacy 模型标识", () => {
    expect(sharedParameterScopePanelSource).toContain("GlobalParameterPanel");
    expect(sharedParameterScopePanelSource).toContain("selectModelPreset");
    expect(sharedParameterScopePanelSource).not.toContain("DEFAULT_REFERENCE_BINDING_MODEL_KEY");
  });

  it("两级选择器一级选模型、二级仅展示该模型归属预设", () => {
    expect(modelPresetSelectorSource).toContain("resolvePresetsForModel");
    expect(modelPresetSelectorSource).toContain('update:model');
    expect(modelPresetSelectorSource).toContain('update:preset');
    // 预设条目展示情绪标签、参考文本摘要、时长与内联试听
    expect(modelPresetSelectorSource).toContain("emotion_label");
    expect(modelPresetSelectorSource).toContain("presetReferenceSummary");
    expect(modelPresetSelectorSource).toContain("formatPresetDuration");
    expect(modelPresetSelectorSource).toContain("togglePreview");
  });

  it("作用于当前模型下的新建/编辑/删除入口存在且受删除保护约束", () => {
    expect(modelPresetSelectorSource).toContain("requestCreate");
    expect(modelPresetSelectorSource).toContain("requestEdit");
    expect(modelPresetSelectorSource).toContain("resolvePresetDeletionGuard");
  });

  it("切换模型优先选择默认自有预设，创建预设等待目录刷新后再自动选中，统计自定义段传入 baseline", () => {
    expect(sharedParameterScopePanelSource).toContain("pickDefaultPreset");
    expect(sharedParameterScopePanelSource).toContain("await refreshTree()");
    expect(sharedParameterScopePanelSource).toContain(
      "countCustomizedSegments(editor.working.value, editor.baseline.value)",
    );
  });
});
