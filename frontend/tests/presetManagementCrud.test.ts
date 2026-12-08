import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

import {
  formatPresetDuration,
  REFERENCE_LANGUAGE_OPTIONS,
  resolvePresetDeletionGuard,
  validatePresetTriplet,
} from "../src/features/modelPresetTree";
import type { ModelPreset } from "../src/api/modelCatalog";

function resolveFromTests(relativePath: string) {
  return resolve(dirname(fileURLToPath(import.meta.url)), relativePath);
}

const thisFile = fileURLToPath(import.meta.url);
const projectRoot = resolve(dirname(thisFile), "..");

const presetEditorDialogSource = readFileSync(
  resolveFromTests("../src/components/workspace/parameter-panel/PresetEditorDialog.vue"),
  "utf8",
);
const modelPresetSelectorSource = readFileSync(
  resolveFromTests("../src/components/workspace/parameter-panel/ModelPresetSelector.vue"),
  "utf8",
);
const sharedPanelSource = readFileSync(
  resolveFromTests("../src/components/workspace/parameter-panel/SharedParameterScopePanel.vue"),
  "utf8",
);
const textInputViewSource = readFileSync(
  resolveFromTests("../src/views/TextInputView.vue"),
  "utf8",
);
const ttsStudioSource = readFileSync(
  resolveFromTests("../src/views/TtsStudioView.vue"),
  "utf8",
);

function makePreset(overrides: Partial<ModelPreset> & { model_id: string; preset_id: string }): ModelPreset {
  return {
    preset_revision: "rev",
    name: overrides.preset_id,
    speaker_reference_text: "参考文本",
    speaker_reference_language: "zh",
    speaker_audio_duration_ms: 4000,
    status: "ready",
    ...overrides,
  };
}

describe("presetManagementCrud · 三元组必填校验", () => {
  it("音频 + 文本 + 语言三元组齐全且名称非空才通过", () => {
    const ok = validatePresetTriplet({
      audioFile: new File(["x"], "speaker.wav"),
      audioPath: null,
      referenceText: "这是一段参考文本",
      referenceLanguage: "zh",
      name: "温柔女声",
    });
    expect(ok.valid).toBe(true);
    expect(ok.errors).toEqual({});
  });

  it("缺少音频时明确报错", () => {
    const result = validatePresetTriplet({
      audioFile: null,
      audioPath: null,
      referenceText: "参考文本",
      referenceLanguage: "zh",
      name: "预设",
    });
    expect(result.valid).toBe(false);
    expect(result.errors.audio).toBeTruthy();
  });

  it("缺少参考文本或语言时报错", () => {
    const noText = validatePresetTriplet({
      audioFile: new File(["x"], "s.wav"),
      audioPath: null,
      referenceText: "   ",
      referenceLanguage: "zh",
      name: "预设",
    });
    expect(noText.errors.referenceText).toBeTruthy();

    const noLang = validatePresetTriplet({
      audioFile: new File(["x"], "s.wav"),
      audioPath: null,
      referenceText: "参考文本",
      referenceLanguage: "",
      name: "预设",
    });
    expect(noLang.errors.referenceLanguage).toBeTruthy();
  });

  it("编辑态已有音频路径时无需重新选择文件", () => {
    const result = validatePresetTriplet({
      audioFile: null,
      audioPath: "models/model-a/presets/p1/speaker.wav",
      referenceText: "参考文本",
      referenceLanguage: "auto",
      name: "预设",
    });
    expect(result.valid).toBe(true);
  });

  it("不支持的语言被拒绝", () => {
    const result = validatePresetTriplet({
      audioFile: new File(["x"], "s.wav"),
      audioPath: null,
      referenceText: "参考文本",
      referenceLanguage: "fr",
      name: "预设",
    });
    expect(result.valid).toBe(false);
    expect(result.errors.referenceLanguage).toBeTruthy();
  });

  it("预设编辑弹窗与校验器共用完整参考语言列表", () => {
    const values = REFERENCE_LANGUAGE_OPTIONS.map((opt) => opt.value);
    expect(values).toEqual([
      "auto",
      "zh",
      "en",
      "ja",
      "yue",
      "ko",
      "all_zh",
      "all_ja",
      "all_yue",
      "all_ko",
    ]);
    for (const lang of values) {
      const result = validatePresetTriplet({
        audioFile: new File(["x"], "s.wav"),
        audioPath: null,
        referenceText: "参考文本",
        referenceLanguage: lang,
        name: "预设",
      });
      expect(result.valid).toBe(true);
    }
    expect(presetEditorDialogSource).toContain("REFERENCE_LANGUAGE_OPTIONS");
  });
});

describe("presetManagementCrud · 默认预设删除保护", () => {
  const presets: ModelPreset[] = [
    makePreset({ model_id: "model-a", preset_id: "a-default", is_default: true }),
    makePreset({ model_id: "model-a", preset_id: "a-soft" }),
  ];

  it("默认预设不可删除，并给出可操作的原因", () => {
    const guard = resolvePresetDeletionGuard({
      modelId: "model-a",
      presetId: "a-default",
      presets,
    });
    expect(guard.allowed).toBe(false);
    expect(guard.reason).toContain("默认预设不可删除");
  });

  it("非默认预设可删除", () => {
    const guard = resolvePresetDeletionGuard({
      modelId: "model-a",
      presetId: "a-soft",
      presets,
    });
    expect(guard.allowed).toBe(true);
    expect(guard.reason).toBeNull();
  });

  it("唯一预设不可删除", () => {
    const guard = resolvePresetDeletionGuard({
      modelId: "model-a",
      presetId: "a-soft",
      presets: [makePreset({ model_id: "model-a", preset_id: "a-soft" })],
    });
    expect(guard.allowed).toBe(false);
        expect(guard.reason).toContain("仅剩一个预设");
  });

  it("跨模型的预设不可删除", () => {
    const guard = resolvePresetDeletionGuard({
      modelId: "model-a",
      presetId: "b-only",
      presets: [...presets, makePreset({ model_id: "model-b", preset_id: "b-only" })],
    });
    expect(guard.allowed).toBe(false);
  });
});

describe("presetManagementCrud · 试听与展示", () => {
  it("试听 URL 由模型与预设组合生成", () => {
    expect(modelPresetSelectorSource).toContain("getPresetAudioUrl");
    expect(modelPresetSelectorSource).toContain("togglePreview");
    // 过期试听回调不覆盖当前试听状态，且预设选择使用原生可聚焦按钮
    expect(modelPresetSelectorSource).toContain("if (previewAudio !== audio) return;");
    expect(modelPresetSelectorSource).toContain("<button");
    expect(modelPresetSelectorSource).toContain('aria-pressed="preset.preset_id === presetId && !mixedPreset"');
  });

  it("时长格式化可用", () => {
    expect(formatPresetDuration(5000)).toBe("5.0s");
    expect(formatPresetDuration(15000)).toBe("15s");
    expect(formatPresetDuration(null)).toBe("—");
    expect(formatPresetDuration(0)).toBe("—");
  });
});

describe("presetManagementCrud · 废止自定义上传双轨", () => {
  it("新建/编辑弹窗只提交三元组，不提供 custom 单选", () => {
    expect(presetEditorDialogSource).not.toContain('"custom"');
    expect(presetEditorDialogSource).not.toContain("el-radio");
    expect(presetEditorDialogSource).toContain("validatePresetTriplet");
    expect(presetEditorDialogSource).toContain("createModelPreset");
    expect(presetEditorDialogSource).toContain("updateModelPreset");
  });

  it("预设弹窗布局稳定：append-to-body、结构化的字段与三列网格", () => {
    // 浮窗挂到 body，避免被父容器 transform 限制
    expect(presetEditorDialogSource).toContain("append-to-body");
    expect(presetEditorDialogSource).toContain('class="preset-editor-dialog"');
    // 使用显式 flex 字段与三列网格，避免依赖 Tailwind 造成的换行/重叠
    expect(presetEditorDialogSource).toContain("preset-form");
    expect(presetEditorDialogSource).toContain("preset-field");
    expect(presetEditorDialogSource).toContain("preset-grid");
    // 复用与模型导入一致的 FileUploader 拖拽窗，且默认语速默认值为 1
    expect(presetEditorDialogSource).toContain("FileUploader");
    expect(presetEditorDialogSource).toContain("ref<number | null>(1)");
  });

  it("工作区作用域面板不再出现自定义上传路径", () => {
    expect(sharedPanelSource).not.toContain("自定义上传");
    expect(sharedPanelSource).not.toContain("uploadEditSessionReferenceAudio");
    expect(sharedPanelSource).not.toContain("refSource");
  });

  it("文本输入页与旧版试听页也不再提供 custom 临时上传", () => {
    expect(textInputViewSource).not.toContain("自定义上传");
    expect(ttsStudioSource).not.toContain("自定义上传");
    expect(ttsStudioSource).not.toContain("customRefFile");
  });

  it("已删除的准备就绪页与初始化表单文件不再存在", () => {
    for (const relative of [
      "src/components/workspace/WorkspaceEmptyState.vue",
      "src/components/workspace/WorkspaceInitForm.vue",
    ]) {
      expect(() => readFileSync(resolve(projectRoot, relative), "utf8")).toThrow();
    }
  });
});
