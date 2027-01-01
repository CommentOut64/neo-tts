import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";

const script = path.join(process.cwd(), "scripts", "prepare-online-update.ps1");
const sha = (value: string | Buffer) => createHash("sha256").update(value).digest("hex");

function fixture() {
  const root = mkdtempSync(path.join(os.tmpdir(), "neotts-online-"));
  const source = path.join(root, "source");
  const output = path.join(root, "online");
  mkdirSync(path.join(source, "releases", "v0.2.4"), { recursive: true });
  mkdirSync(path.join(source, "packages", "app-core"), { recursive: true });
  writeFileSync(path.join(source, "packages", "app-core", "v0.2.4.zip"), "application zip fixture");
  const manifest = {
    schemaVersion: 1,
    releaseId: "v0.2.4",
    channel: "stable",
    updateKind: "application",
    notesUrl: "",
    packages: {
      "app-core": { version: "v0.2.4", sha256: sha("application zip fixture"), url: "https://old.invalid/app.zip" },
      runtime: { version: "py311-cu128-v3", sha256: "unused", url: "https://old.invalid/runtime.zip" },
    },
  };
  const manifestPath = path.join(source, "releases", "v0.2.4", "manifest.json");
  const save = () => writeFileSync(manifestPath, JSON.stringify(manifest));
  save();
  const run = () => execFileSync("powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script,
    "-LayeredReleaseRoot", source, "-ReleaseId", "v0.2.4", "-OutputRoot", output], { encoding: "utf8", stdio: "pipe" });
  return { root, source, output, manifest, manifestPath, save, run };
}

describe("online release snapshots", () => {
  it("creates immutable package URLs, a hashed manifest and latest metadata without changing sources", () => {
    const f = fixture();
    try {
      const original = readFileSync(f.manifestPath);
      f.run();
      const latest = JSON.parse(readFileSync(path.join(f.output, "channels/stable/latest.json"), "utf8"));
      const manifestBytes = readFileSync(path.join(f.output, latest.manifestUrl));
      const manifest = JSON.parse(manifestBytes.toString());
      expect(latest.manifestUrl).toBe("releases/v0.2.4/manifest.json");
      expect(latest.manifestSha256).toBe(sha(manifestBytes));
      expect(latest.minBootstrapVersion).toBe(JSON.parse(readFileSync("package.json", "utf8")).version);
      expect(manifest.packages["app-core"].url).toBe("releases/v0.2.4/packages/app-core/v0.2.4.zip");
      expect(sha(readFileSync(path.join(f.output, manifest.packages["app-core"].url)))).toBe(manifest.packages["app-core"].sha256);
      expect(manifest.packages.runtime).toBeUndefined();
      expect(manifest.requirements.runtime).toEqual(["py311-cu128-v3", "py311-cu118-v3"]);
      expect(manifest.notesUrl).toBeUndefined();
      expect(readFileSync(f.manifestPath)).toEqual(original);
      expect(existsSync(path.join(f.source, "channels"))).toBe(false);
      const oldLatest = readFileSync(path.join(f.output, "channels/stable/latest.json"));
      expect(f.run).toThrow();
      expect(readFileSync(path.join(f.output, "channels/stable/latest.json"))).toEqual(oldLatest);
    } finally { rmSync(f.root, { recursive: true, force: true }); }
  });

  it("rejects corrupt source packages without creating a partial publish directory", () => {
    const f = fixture();
    try {
      f.manifest.packages["app-core"].sha256 = "0".repeat(64);
      f.save();
      expect(f.run).toThrow();
      expect(existsSync(f.output)).toBe(false);
      expect(readdirSync(f.root).filter(name => name.startsWith(".online-"))).toEqual([]);
    } finally { rmSync(f.root, { recursive: true, force: true }); }
  });

  it("copies explicitly supplied local release notes into the immutable snapshot", () => {
    const f = fixture();
    try {
      mkdirSync(path.join(f.source, "release-notes"));
      writeFileSync(path.join(f.source, "release-notes", "v0.2.4.md"), "更新说明");
      f.manifest.notesUrl = "release-notes/v0.2.4.md";
      f.save();
      f.run();
      const manifest = JSON.parse(readFileSync(path.join(f.output, "releases/v0.2.4/manifest.json"), "utf8"));
      const serviceBase = JSON.parse(readFileSync(path.join(process.cwd(), "packaging/update-service.json"), "utf8")).baseUrl.replace(/\/+$/, "");
      expect(manifest.notesUrl).toBe(`${serviceBase}/releases/v0.2.4/release-notes/v0.2.4.md`);
      expect(readFileSync(path.join(f.output, "releases/v0.2.4/release-notes/v0.2.4.md"), "utf8")).toBe("更新说明");
    } finally { rmSync(f.root, { recursive: true, force: true }); }
  });

  it("rejects missing release notes and refuses publication without a runtime contract", () => {
    const f = fixture();
    try {
      f.manifest.notesUrl = "release-notes/missing.md";
      f.save();
      expect(f.run).toThrow();
      expect(existsSync(f.output)).toBe(false);
      f.manifest.notesUrl = "";
      delete (f.manifest.packages as Record<string, unknown>).runtime;
      f.save();
      expect(f.run).toThrow();
      expect(existsSync(f.output)).toBe(false);
    } finally { rmSync(f.root, { recursive: true, force: true }); }
  });

  it("derives the release base URL from the portable update service instead of an example host", () => {
    const policy = JSON.parse(readFileSync("packaging/update-package-policy.json", "utf8"));
    const build = readFileSync("scripts/build-layered-release.ps1", "utf8");
    expect(policy.baseUrl).toBeUndefined();
    expect(policy.notesUrlTemplate).toBe("");
    expect(build).toContain("update-service.json");
    expect(build).not.toContain("cdn.example.com");
    expect(build).toContain("package:update:online");
  });

  it("rejects inverted application compatibility bounds", () => {
    const f = fixture();
    try {
      Object.assign(f.manifest, { minAppVersion: "v0.2.5", maxAppVersion: "v0.2.3" });
      f.save();
      expect(f.run).toThrow();
      expect(existsSync(f.output)).toBe(false);
    } finally { rmSync(f.root, { recursive: true, force: true }); }
  });
});
