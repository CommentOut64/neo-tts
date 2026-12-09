import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

function resolveFromTests(relativePath: string) {
  return resolve(dirname(fileURLToPath(import.meta.url)), relativePath);
}

const sendToWorkspaceBarSource = readFileSync(
  resolveFromTests("../src/components/text-input/SendToWorkspaceBar.vue"),
  "utf8",
);
const textInputViewSource = readFileSync(
  resolveFromTests("../src/views/TextInputView.vue"),
  "utf8",
);
const workspaceViewSource = readFileSync(
  resolveFromTests("../src/views/WorkspaceView.vue"),
  "utf8",
);
const globalInitConfigSource = readFileSync(
  resolveFromTests("../src/composables/useGlobalInitConfig.ts"),
  "utf8",
);

describe("线性导航与生命周期收口 (S5-4)", () => {
  it("/text-input 的主按钮为「开始生成」，点击后直达 /workspace 并请求启动首次渲染", () => {
    expect(sendToWorkspaceBarSource).toContain("开始生成");
    expect(sendToWorkspaceBarSource).not.toContain("送入语音合成");
    expect(sendToWorkspaceBarSource).toContain("requestAutoStartGenerate");
    expect(sendToWorkspaceBarSource).toContain('router.push("/workspace")');
    // 「仅进入工作区」次按钮已按需求删除
    expect(sendToWorkspaceBarSource).not.toContain("仅进入工作区");
  });

  it("文本输入页承载与工作区一致的全局配置栏", () => {
    expect(textInputViewSource).toContain("GlobalParameterPanel");
    expect(textInputViewSource).toContain("useGlobalInitConfig");
    expect(textInputViewSource).toContain("hydrateCatalogAndConfig");
  });

  it("工作区收到自动生成标记后直接初始化，不再经过准备就绪页", () => {
    expect(workspaceViewSource).toContain("pendingAutoStartGenerate");
    expect(workspaceViewSource).toContain("consumeAutoStartGenerate");
    expect(workspaceViewSource).toContain("handleInit");
    expect(workspaceViewSource).not.toContain("WorkspaceEmptyState");
    expect(workspaceViewSource).not.toContain("WorkspaceInitForm");
  });

  it("工作区参数栏在未选中段时复用同一套「项目默认配置」面板", () => {
    expect(workspaceViewSource).toContain("GlobalParameterPanel");
    expect(workspaceViewSource).toContain("ParameterPanelHost");
    expect(workspaceViewSource).not.toContain("自定义上传");
  });

  it("全局配置状态单源，且带自动生成的一次性消费标记", () => {
    expect(globalInitConfigSource).toContain("pendingAutoStartGenerate");
    expect(globalInitConfigSource).toContain("requestAutoStartGenerate");
    expect(globalInitConfigSource).toContain("consumeAutoStartGenerate");
    expect(globalInitConfigSource).toContain("canStartGenerate");
  });

  it("残留「会话」文案已收口为项目/文稿语义", () => {
    expect(textInputViewSource).not.toContain("会话");
    expect(sendToWorkspaceBarSource).not.toContain("会话");
  });

  it("线性化后仍不暴露旧链路的分段长度参数", () => {
    expect(workspaceViewSource).not.toContain("chunk_length: 24");
    expect(workspaceViewSource).not.toContain("chunk_length: number");
    expect(textInputViewSource).not.toContain("chunk_length");
    // 旧版按 binding 的参考选择记忆仍用于历史草稿兼容
    expect(workspaceViewSource).toContain("referenceSelectionsByBinding");
  });

  it("handleInit 使用 globalConfig.config 的共享推理参数，且未消费的自动生成标记不会跨入口存活", () => {
    expect(workspaceViewSource).toContain("speed: globalConfig.config.value.speed");
    expect(workspaceViewSource).toContain("temperature: globalConfig.config.value.temperature");
    expect(workspaceViewSource).toContain("topP: globalConfig.config.value.top_p");
    expect(workspaceViewSource).toContain("topK: globalConfig.config.value.top_k");
    expect(workspaceViewSource).toContain("noiseScale: globalConfig.config.value.noise_scale");
    expect(workspaceViewSource).toContain("pauseLength: globalConfig.config.value.pause_length");
    expect(workspaceViewSource.replace(/\r\n/g, "\n")).toContain(
      "globalConfig.consumeAutoStartGenerate()\n    if (status !== 'empty') return",
    );
  });
});
