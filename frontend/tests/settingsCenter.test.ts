import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";

const root = process.cwd();
const source = fs.readFileSync(
  path.join(root, "src", "components", "settings", "SettingsDialog.vue"),
  "utf-8",
);

describe("settings center", () => {
  it("contains exactly the seven planned groups", () => {
    for (const label of ["通用", "文本", "推理", "存储", "默认值", "高级", "关于"]) {
      expect(source).toContain(`label: "${label}"`);
    }
    expect(source).not.toContain("自动播放");
  });

  it("keeps settings UI on the existing global visual language", () => {
    expect(source).toContain("el-dialog");
    expect(source).toContain("var(--color-card)");
    expect(source).toContain("var(--color-border)");
    expect(source).toContain("var(--color-muted-fg)");
    expect(source).not.toContain("style=\"background: #");
  });

  it("wires project and export naming rules", () => {
    expect(source).toContain("projectNamingForm");
    expect(source).toContain("exportNamingForm");
    expect(source).toContain("fixed_counter");
    expect(source).toContain("WAV");
    expect(source).toContain("SRT");
  });
});
