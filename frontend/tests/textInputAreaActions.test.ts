import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

const textInputAreaSource = readFileSync(
  resolve(
    dirname(fileURLToPath(import.meta.url)),
    "../src/components/text-input/TextInputArea.vue",
  ),
  "utf8",
);
const fileImportZoneSource = readFileSync(
  resolve(
    dirname(fileURLToPath(import.meta.url)),
    "../src/components/text-input/FileImportZone.vue",
  ),
  "utf8",
);

describe("text input area actions", () => {
  it("起稿态清空仅重置输入草稿，不再调用结束会话或保留旧会话恢复入口", () => {
    expect(textInputAreaSource).toContain("draft.resetDraft()");
    expect(textInputAreaSource).not.toContain("endSession");
    expect(textInputAreaSource).not.toContain("恢复最初版本");
    expect(textInputAreaSource).not.toContain("清空输入与会话");
  });

  it("关闭或取消导入弹窗时中止或失效未完成的 FileReader 读取", () => {
    expect(textInputAreaSource).toContain("cancelPendingRead");
    expect(textInputAreaSource).toContain('@close="handleImportDialogClose"');
    expect(textInputAreaSource).toContain("cancelImportDialog");
    expect(fileImportZoneSource).toContain("activeReader.abort()");
    expect(fileImportZoneSource).toContain("readToken !== activeReadToken");
    expect(fileImportZoneSource).toContain("onBeforeUnmount(cancelPendingRead)");
  });
});
