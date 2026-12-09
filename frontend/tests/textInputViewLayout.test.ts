import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

function resolveFromTests(relativePath: string) {
  return resolve(dirname(fileURLToPath(import.meta.url)), relativePath);
}

const textInputViewSource = readFileSync(
  resolveFromTests("../src/views/TextInputView.vue"),
  "utf8",
);
const textInputAreaSource = readFileSync(
  resolveFromTests("../src/components/text-input/TextInputArea.vue"),
  "utf8",
);
const fileImportZoneSource = readFileSync(
  resolveFromTests("../src/components/text-input/FileImportZone.vue"),
  "utf8",
);
const sendBarSource = readFileSync(
  resolveFromTests("../src/components/text-input/SendToWorkspaceBar.vue"),
  "utf8",
);
const workspaceViewSource = readFileSync(
  resolveFromTests("../src/views/WorkspaceView.vue"),
  "utf8",
);

describe("text input view layout", () => {
  it("文本输入左栏与语音合成左栏样式完全一致（含滚动条覆盖）", () => {
    for (const cls of [
      "md:w-[35%]",
      "lg:w-[30%]",
      "md:max-h-[calc(100vh-6.5rem)]",
      "md:overflow-y-auto",
      "space-y-5",
      "scrollbar-thin",
      "scrollbar-thumb-border",
      "scrollbar-track-transparent",
    ]) {
      expect(textInputViewSource).toContain(cls);
      expect(workspaceViewSource).toContain(cls);
    }
    expect(textInputViewSource).toContain("<aside");
    expect(textInputViewSource).toContain("GlobalParameterPanel");
  });

  it("不再有文本统计卡片与独立文本语言卡片", () => {
    expect(textInputViewSource).not.toContain("文本统计");
    expect(textInputViewSource).not.toContain("总字符数");
    expect(textInputViewSource).not.toContain("非标点字符");
    expect(textInputViewSource).not.toContain("参数调整");
    // 文本语言已迁入「开始生成」卡片
    expect(textInputViewSource).not.toContain("文本语言");
    expect(sendBarSource).toContain("文本语言");
    expect(textInputViewSource).toContain(":text-language=\"textLanguage\"");
  });

  it("切分预览会复用父层 preview 状态，而不是组件内自发请求", () => {
    expect(textInputViewSource).toContain(":segments=\"segments\"");
    expect(textInputViewSource).toContain(":total-segments=\"totalSegments\"");
  });

  it("文件导入入口已从顶栏卡片迁到输入文本卡片顶部按钮，浮窗内展示拖曳框", () => {
    expect(textInputViewSource).not.toContain("文件导入");
    expect(textInputViewSource).not.toContain("FileImportZone");
    expect(textInputAreaSource).toContain("导入文件");
    expect(textInputAreaSource).toContain("FileImportZone");
    expect(textInputAreaSource).toContain("el-dialog");
    expect(textInputAreaSource).toContain("importDialogVisible");
    // 浮窗必须 append-to-body，避免被父容器 transform 限制成内联浮层
    expect(textInputAreaSource).toContain("append-to-body");
  });

  it("导入成功后自动关闭浮窗并覆写文本输入框", () => {
    expect(textInputAreaSource).toContain("@imported=\"handleImported\"");
    expect(textInputAreaSource).toContain("handleImported");
    expect(fileImportZoneSource).toContain("emit('imported'");
    expect(fileImportZoneSource).toContain("draft.setText(content)");
  });
});
