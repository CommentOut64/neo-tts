import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("electron-builder icon config", () => {
  it("declares a Windows app icon for packaged launchers", () => {
    const filePath = path.join(process.cwd(), "electron-builder.yml");
    const source = readFileSync(filePath, "utf-8");

    expect(source).toMatch(/win:\s*[\s\S]*icon:\s+/);
  });

  it("declares .neo file association and dedicated Windows document icon", () => {
    const builderPath = path.join(process.cwd(), "electron-builder.yml");
    const builderSource = readFileSync(builderPath, "utf-8");
    const issPath = path.join(process.cwd(), "packaging", "installers", "windows-installer.iss");
    const issSource = readFileSync(issPath, "utf-8");
    const neoIconPath = path.join(process.cwd(), "..", "frontend", "public", "neo-file.ico");

    expect(existsSync(neoIconPath)).toBe(true);
    expect(builderSource).toContain("ext: neo");
    expect(builderSource).toContain("neo-file.ico");
    expect(issSource).toContain("ChangesAssociations=yes");
    expect(issSource).toContain("NeoFileIconFile");
    expect(issSource).toContain("NeoTTS.Project\\DefaultIcon");
  });
});
