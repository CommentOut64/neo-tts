import { describe, expect, it } from "vitest";

import {
  buildPresetTree,
  findPreset,
  hasUsablePreset,
  isModelRenderable,
  isModelSelectable,
  modelVersionLabel,
  pickDefaultPreset,
  pickDefaultSelectableModel,
  resolveModelSwitchTarget,
  resolvePresetsForModel,
} from "../src/features/modelPresetTree";
import type { CatalogTreeItem, ModelPreset } from "../src/api/modelCatalog";

function makePreset(overrides: Partial<ModelPreset> & { model_id: string; preset_id: string }): ModelPreset {
  return {
    preset_revision: `rev-${overrides.preset_id}`,
    is_default: false,
    name: overrides.preset_id,
    speaker_reference_text: "参考文本",
    speaker_reference_language: "zh",
    speaker_audio_duration_ms: 5000,
    defaults: {},
    status: "ready",
    ...overrides,
  };
}

const tree: CatalogTreeItem[] = [
  {
    model: {
      model_id: "model-a",
      model_revision: "ra",
      gpt_path_hint: "a/gpt.ckpt",
      sovits_path_hint: "a/sovits.pth",
      version_status: "supported",
    },
    presets: [
      makePreset({ model_id: "model-a", preset_id: "a-default", is_default: true }),
      makePreset({ model_id: "model-a", preset_id: "a-soft", emotion_label: "温柔" }),
    ],
  },
  {
    model: {
      model_id: "model-b",
      model_revision: "rb",
      gpt_path_hint: "b/gpt.ckpt",
      sovits_path_hint: "b/sovits.pth",
      version_status: "supported",
    },
    presets: [makePreset({ model_id: "model-b", preset_id: "b-only", is_default: true })],
  },
  {
    model: {
      model_id: "model-c",
      model_revision: "rc",
      gpt_path_hint: "c/gpt.ckpt",
      sovits_path_hint: "c/sovits.pth",
      version_status: "incompatible",
    },
    presets: [],
  },
];

describe("modelPresetTree · 模型间预设隔离", () => {
  it("只返回归属于指定模型的预设，绝不串到其他模型", () => {
    expect(resolvePresetsForModel(tree, "model-a").map((p) => p.preset_id)).toEqual([
      "a-default",
      "a-soft",
    ]);
    expect(resolvePresetsForModel(tree, "model-b").map((p) => p.preset_id)).toEqual(["b-only"]);
    expect(resolvePresetsForModel(tree, "model-c")).toEqual([]);
    expect(resolvePresetsForModel(tree, "model-unknown")).toEqual([]);
  });

  it("跨模型查找预设时返回 null，避免带错模型的 preset 被绑定", () => {
    expect(findPreset(tree, "model-a", "b-only")).toBeNull();
    expect(findPreset(tree, "model-b", "a-default")).toBeNull();
    expect(findPreset(tree, "model-b", "b-only")?.preset_id).toBe("b-only");
  });

  it("buildPresetTree 对每个模型只保留其自有预设", () => {
    const nodes = buildPresetTree(tree);
    expect(nodes).toHaveLength(3);
    for (const node of nodes) {
      for (const preset of node.presets) {
        expect(preset.model_id).toBe(node.model.model_id);
      }
    }
  });

  it("无预设或仅物理缺失预设的模型不算可用", () => {
    expect(hasUsablePreset(tree, "model-a")).toBe(true);
    expect(hasUsablePreset(tree, "model-c")).toBe(false);
    const broken: CatalogTreeItem[] = [
      {
        model: tree[1].model,
        presets: [makePreset({ model_id: "model-b", preset_id: "b-missing", status: "missing" })],
      },
    ];
    expect(hasUsablePreset(broken, "model-b")).toBe(false);
  });
});

describe("modelPresetTree · 切换联动", () => {
  it("切模型时联动切到该模型自己的默认预设", () => {
    const target = resolveModelSwitchTarget(tree, "model-a");
    expect(target?.model.model_id).toBe("model-a");
    expect(target?.preset?.preset_id).toBe("a-default");

    const targetB = resolveModelSwitchTarget(tree, "model-b");
    expect(targetB?.preset?.preset_id).toBe("b-only");
  });

  it("切到没有预设的模型时 preset 为 null，不会残留上一个模型的预设", () => {
    const target = resolveModelSwitchTarget(tree, "model-c");
    expect(target?.model.model_id).toBe("model-c");
    expect(target?.preset).toBeNull();
  });

  it("pickDefaultPreset 忽略不属于该模型的预设", () => {
    const mixed = [
      makePreset({ model_id: "model-other", preset_id: "foreign", is_default: true }),
      makePreset({ model_id: "model-a", preset_id: "a-soft" }),
    ];
    expect(pickDefaultPreset("model-a", mixed)?.preset_id).toBe("a-soft");
    expect(pickDefaultPreset("model-b", mixed)).toBeNull();
  });

  it("默认选择模型跳过不兼容模型", () => {
    expect(pickDefaultSelectableModel(tree)?.model.model_id).toBe("model-a");
    expect(isModelSelectable(tree[2].model)).toBe(false);
    expect(isModelRenderable(tree[0].model)).toBe(true);
  });

  it("模型状态展示为可读文案", () => {
    expect(modelVersionLabel(tree[0].model)).toBe("可用");
    expect(modelVersionLabel(tree[2].model)).toBe("不兼容");
  });
});
