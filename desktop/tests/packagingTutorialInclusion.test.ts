import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("packaging tutorial inclusion", () => {
  it("treats 使用教程.txt as optional after deprecation", () => {
    const filePath = path.join(process.cwd(), "scripts", "build-integrated-package.ps1");
    const source = readFileSync(filePath, "utf-8");

    expect(source).toContain('if (Test-Path -LiteralPath $tutorialSourcePath)');
    expect(source).not.toContain('Integrated package validation failed after tutorial copy');
  });
});
