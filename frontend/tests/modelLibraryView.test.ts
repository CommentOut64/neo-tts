import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

import {
  buildModelDeletionMessage,
  buildPresetUpdatePatch,
  buildRelocatePayload,
  IMPORTED_PRESET_DEFAULTS,
  modelSourceLabel,
  modelSourceTagType,
  referenceLanguageLabel,
  resolveModelRowSummary,
  usesManagedWeights,
  validateModelImportForm,
  type ModelImportFormInput,
} from "../src/features/modelLibrary";
import type { CatalogTreeItem, ModelCatalogModel, ModelPreset } from "../src/api/modelCatalog";

function readSource(relativePath: string): string {
  return readFileSync(path.join(process.cwd(), relativePath), "utf-8");
}

function baseImportForm(overrides: Partial<ModelImportFormInput> = {}): ModelImportFormInput {
  return {
    name: "neuro1",
    copyWeightsIntoProject: true,
    gptFile: new File(["gpt"], "model.ckpt"),
    sovitsFile: new File(["sovits"], "model.pth"),
    gptPath: "",
    sovitsPath: "",
    referenceAudio: new File(["ref"], "ref.wav"),
    referenceText: "参考文本",
    referenceLanguage: "zh",
    ...overrides,
  };
}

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

function makeModel(overrides: Partial<ModelCatalogModel> = {}): ModelCatalogModel {
  return {
    model_id: "model-a",
    model_revision: "rev",
    source: "external",
    gpt_path_hint: "/weights/a.ckpt",
    sovits_path_hint: "/weights/a.pth",
    version_status: "supported",
    ...overrides,
  };
}

describe("modelLibrary · 导入表单校验", () => {
  it("托管导入：名称 + 双权重文件 + 参考三元组齐全才通过", () => {
    expect(validateModelImportForm(baseImportForm())).toEqual({ valid: true, errors: {} });
  });

  it("外部引用导入：双绝对路径齐全才通过", () => {
    const form = baseImportForm({
      copyWeightsIntoProject: false,
      gptFile: null,
      sovitsFile: null,
      gptPath: "/weights/a.ckpt",
      sovitsPath: "/weights/a.pth",
    });
    expect(validateModelImportForm(form).valid).toBe(true);

    for (const missing of [
      { gptPath: "" },
      { sovitsPath: "" },
    ] as const) {
      const result = validateModelImportForm({ ...form, ...missing });
      expect(result.valid).toBe(false);
      expect(result.errors.weights).toBeTruthy();
    }
  });

  it("托管模式缺少任一份权重时明确报错", () => {
    const noGpt = validateModelImportForm(baseImportForm({ gptFile: null }));
    expect(noGpt.errors.weights).toBeTruthy();

    const noSovits = validateModelImportForm(baseImportForm({ sovitsFile: null }));
    expect(noSovits.errors.weights).toBeTruthy();
  });

  it("浏览器拖入两个权重文件时自动走托管导入，无需绝对路径", () => {
    const form = baseImportForm({
      copyWeightsIntoProject: false,
      gptPath: "",
      sovitsPath: "",
    });
    expect(usesManagedWeights(form)).toBe(true);
    expect(validateModelImportForm(form).valid).toBe(true);
  });

  it("只拖入一个权重文件时提示补齐另一个", () => {
    const result = validateModelImportForm(
      baseImportForm({ copyWeightsIntoProject: false, sovitsFile: null, gptPath: "", sovitsPath: "" }),
    );
    expect(result.valid).toBe(false);
    expect(result.errors.weights).toContain("同时提供");
  });

  it("模型名称拒绝空值与路径分隔符", () => {
    expect(validateModelImportForm(baseImportForm({ name: "  " })).errors.name).toBeTruthy();
    expect(validateModelImportForm(baseImportForm({ name: "a/b" })).errors.name).toBeTruthy();
    expect(validateModelImportForm(baseImportForm({ name: "a\\b" })).errors.name).toBeTruthy();
  });

  it("参考音频、文本、语言缺失时逐项报错", () => {
    const result = validateModelImportForm(
      baseImportForm({ referenceAudio: null, referenceText: " ", referenceLanguage: "" }),
    );
    expect(result.valid).toBe(false);
    expect(result.errors.referenceAudio).toBeTruthy();
    expect(result.errors.referenceText).toBeTruthy();
    expect(result.errors.referenceLanguage).toBeTruthy();
  });
});

describe("modelLibrary · 来源与行摘要", () => {
  it("来源标签覆盖内置/外部/托管与未知", () => {
    expect(modelSourceLabel("builtin")).toBe("内置");
    expect(modelSourceLabel("external")).toBe("外部引用");
    expect(modelSourceLabel("managed")).toBe("托管");
    expect(modelSourceLabel(undefined)).toBe("未知来源");
  });

  it("语言标签走共享选项表，未知值原样展示", () => {
    expect(referenceLanguageLabel("zh")).toBe("中文");
    expect(referenceLanguageLabel("auto")).toBe("自动");
    expect(referenceLanguageLabel("xx")).toBe("xx");
    expect(referenceLanguageLabel(null)).toBe("");
  });

  it("来源标签配色语义化：内置不再用灰色 info", () => {
    expect(modelSourceTagType("builtin")).toBe("primary");
    expect(modelSourceTagType("managed")).toBe("success");
    expect(modelSourceTagType("external")).toBe("warning");
    expect(modelSourceTagType(undefined)).toBe("info");
  });

  it("行摘要用默认预设回填语言/参考文本/预设数", () => {
    const item: CatalogTreeItem = {
      model: makeModel(),
      presets: [
        makePreset({ model_id: "model-a", preset_id: "a:default", is_default: true }),
        makePreset({ model_id: "model-a", preset_id: "a-soft", speaker_reference_text: "另一段文本" }),
      ],
    };
    const summary = resolveModelRowSummary(item);
    expect(summary.presetCount).toBe(2);
    expect(summary.languageLabel).toBe("中文");
    expect(summary.referenceSummary).toBe("参考文本");
    expect(summary.defaultPresetName).toBe("a:default");
  });

  it("没有预设的模型摘要为空而不是报错", () => {
    const summary = resolveModelRowSummary({ model: makeModel(), presets: [] });
    expect(summary.presetCount).toBe(0);
    expect(summary.languageLabel).toBe("");
    expect(resolveModelRowSummary(null).presetCount).toBe(0);
  });
});

describe("modelLibrary · 编辑补丁与重定位", () => {
  it("字段未变化时返回 null，避免无意义重算 revision", () => {
    const preset = makePreset({ model_id: "model-a", preset_id: "a:default" });
    expect(
      buildPresetUpdatePatch(preset, {
        audioFile: null,
        referenceText: "参考文本",
        referenceLanguage: "zh",
      }),
    ).toBeNull();
  });

  it("仅发送真正变化的参考字段与音频文件", () => {
    const preset = makePreset({ model_id: "model-a", preset_id: "a:default" });
    const patch = buildPresetUpdatePatch(preset, {
      audioFile: null,
      referenceText: "新的参考文本",
      referenceLanguage: "en",
    });
    expect(patch).toEqual({
      speaker_reference_text: "新的参考文本",
      speaker_reference_language: "en",
    });

    const withAudio = buildPresetUpdatePatch(preset, {
      audioFile: new File(["ref"], "new.wav"),
      referenceText: "参考文本",
      referenceLanguage: "zh",
    });
    expect(withAudio?.audio_file).toBeInstanceOf(File);
  });

  it("没有预设时不生成补丁", () => {
    expect(
      buildPresetUpdatePatch(null, { audioFile: null, referenceText: "x", referenceLanguage: "zh" }),
    ).toBeNull();
  });

  it("外部模型可重定位，未填路径回填当前 hint，内容一致则不提交", () => {
    const model = makeModel();
    expect(buildRelocatePayload(model, "/weights/b.ckpt", "")).toEqual({
      gpt_path: "/weights/b.ckpt",
      sovits_path: "/weights/a.pth",
    });
    expect(buildRelocatePayload(model, "", "")).toBeNull();
    expect(buildRelocatePayload(model, "/weights/a.ckpt", "/weights/a.pth")).toBeNull();
  });

  it("内置/托管模型不允许通过该入口重定位权重", () => {
    expect(buildRelocatePayload(makeModel({ source: "builtin" }), "/x.ckpt", "/x.pth")).toBeNull();
    expect(buildRelocatePayload(makeModel({ source: "managed" }), "/x.ckpt", "/x.pth")).toBeNull();
  });
});

describe("modelLibrary · 删除确认文案", () => {
  it("级联删除预设时给出数量提示", () => {
    const message = buildModelDeletionMessage(makeModel(), 3);
    expect(message).toContain("model-a");
    expect(message).toContain("3 个预设");
    expect(message).toContain("不可恢复");
  });

  it("内置模型提示可能被启动扫描重新投影", () => {
    const message = buildModelDeletionMessage(makeModel({ source: "builtin" }), 1);
    expect(message).toContain("重新出现");
  });

  it("外部引用删除只解除引用，明确不删除原始权重文件", () => {
    const message = buildModelDeletionMessage(makeModel({ source: "external" }), 2);
    expect(message).toContain("只解除模型库中的引用");
    expect(message).toContain("权重文件不会被删除");
    expect(message).not.toContain("托管");
  });

  it("托管模型删除会一并删除复制的权重", () => {
    const message = buildModelDeletionMessage(makeModel({ source: "managed" }), 2);
    expect(message).toContain("复制托管的权重文件会被一并删除");
  });
});

describe("modelLibrary · 页面与导航接线", () => {
  const viewSource = readSource("src/views/ModelLibraryView.vue");
  const routerSource = readSource("src/router/index.ts");
  const navbarSource = readSource("src/components/AppNavbar.vue");

  it("新页面只使用新的模型目录 API，不碰旧 /v1/voices 与 voices 路由", () => {
    for (const api of [
      "getModelCatalogTree",
      "importExternalModel",
      "importManagedModel",
      "relocateExternalModel",
      "deleteModel",
      "createModelPreset",
      "updateModelPreset",
    ]) {
      expect(viewSource).toContain(api);
    }
    expect(viewSource).not.toContain("@/api/voices");
    expect(viewSource).not.toContain("uploadVoice");
    expect(viewSource).not.toContain("fetchVoices");
    expect(viewSource).not.toContain("/v1/voices");
  });

  it("沿用全局卡片列表样式：卡片容器、上传器、启动预加载、详情抽屉", () => {
    expect(viewSource).toContain("FileUploader");
    expect(viewSource).toContain("ModelLoadingPreferences");
    expect(viewSource).not.toContain("el-table");
    expect(viewSource).toContain("bg-card rounded-card border border-border");
    expect(viewSource).toContain("el-drawer");
    expect(viewSource).toContain("REFERENCE_LANGUAGE_OPTIONS");
    expect(viewSource).toContain("rounded-card");
  });

  it("外部路径支持手动粘贴，并在权重缺失时给出可见告警", () => {
    expect(viewSource).toContain('v-model="importForm.gptPath"');
    expect(viewSource).toContain('v-model="importForm.sovitsPath"');
    expect(viewSource).toContain("可直接粘贴绝对路径");
    expect(viewSource).toContain("missingModels");
    expect(viewSource).toContain("权重文件已不在原路径");
  });

  it("默认选择托管复制，外部引用降级为带风险提示的高级选项", () => {
    // 表单默认值：复制权重到模型库
    expect(viewSource).toContain("copyWeightsIntoProject: true");
    expect(viewSource).toContain("复制权重到模型库（推荐，可移植）");
    // 取消勾选后必须出现外部引用的失效风险提示
    expect(viewSource).toContain('v-if="!importForm.copyWeightsIntoProject"');
    expect(viewSource).toContain("外部引用不会复制文件");
    expect(viewSource).toContain("缺少权重");
  });

  it("导入后为该模型创建默认预设，并沿用旧默认参数", () => {
    expect(viewSource).toContain(":default");
    expect(viewSource).toContain("IMPORTED_PRESET_DEFAULTS");
    expect(IMPORTED_PRESET_DEFAULTS).toEqual({
      speed: 1.0,
      top_k: 15,
      top_p: 1.0,
      temperature: 1.0,
      noise_scale: 0.35,
      pause_length: 0.3,
    });
  });

  it("注册 /models 路由与顶栏「模型库」入口", () => {
    expect(routerSource).toContain("path: '/models'");
    expect(routerSource).toContain("ModelLibraryView.vue");
    expect(navbarSource).toContain("path: '/models', label: '模型库'");
    expect(navbarSource).not.toContain("path: '/voices'");
  });
});
