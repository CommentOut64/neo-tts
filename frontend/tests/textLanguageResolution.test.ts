import { describe, expect, it } from "vitest";

import { buildTextLanguageResolutionDialogModel } from "../src/utils/textLanguageResolution";

describe("text language resolution dialog model", () => {
  it("会为 auto 生成按段自动识别的说明文案", () => {
    const model = buildTextLanguageResolutionDialogModel("zh", "auto");

    expect(model.title).toBe("检测到文本语言设置不一致");
    expect(model.nextOption.actionLabel).toBe("统一按自动检测处理");
    expect(model.nextOption.description).toContain("按段识别 zh / ja / en");
  });

  it("会为显式中文或日文生成对应说明文案，且不包含韩文选项", () => {
    const zhModel = buildTextLanguageResolutionDialogModel("auto", "zh");
    expect(zhModel.nextOption.actionLabel).toBe("统一按中文处理");

    const jaModel = buildTextLanguageResolutionDialogModel("zh", "ja");
    expect(jaModel.nextOption.actionLabel).toBe("统一按日文处理");
    expect(jaModel.nextOption.description).toContain("以日文规则为主");
  });
});
