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

describe("shared parameter scope panel", () => {
  it("现有选择器委托完整catalog身份选择，不再局部拼接legacy模型标识", () => {
    expect(sharedParameterScopePanelSource).toContain("await panel.selectVoice(voiceId)");
    expect(sharedParameterScopePanelSource).not.toContain("DEFAULT_REFERENCE_BINDING_MODEL_KEY");
  });
});
