import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("layered release scripts", () => {
  it("adds a dedicated layered release builder and manifest writer for the seven update packages", () => {
    const buildScriptPath = path.join(process.cwd(), "scripts", "build-layered-release.ps1");
    const manifestWriterPath = path.join(process.cwd(), "scripts", "write-update-manifest.ps1");
    const policyPath = path.join(process.cwd(), "packaging", "update-package-policy.json");

    expect(existsSync(buildScriptPath)).toBe(true);
    expect(existsSync(manifestWriterPath)).toBe(true);
    expect(existsSync(policyPath)).toBe(true);

    const buildScript = readFileSync(buildScriptPath, "utf-8");
    expect(buildScript).toContain("update-package-policy.json");
    expect(buildScript).toContain("write-update-manifest.ps1");
    expect(buildScript).toContain('"bootstrap"');
    expect(buildScript).toContain('"update-agent"');
    expect(buildScript).toContain('"shell"');
    expect(buildScript).toContain('"app-core"');
    expect(buildScript).toContain('"runtime"');
    expect(buildScript).toContain('"models"');
    expect(buildScript).toContain('"pretrained-models"');
    expect(buildScript).toContain('Copy-RuntimeSourcePackage -SourcePath (Join-Path $projectRoot "runtime")');
  });

  it("includes runtime source in app-core archives and excludes Python bytecode", () => {
    const tempRoot = mkdtempSync(path.join(os.tmpdir(), "neotts-app-core-runtime-"));
    try {
      const sourceRoot = path.join(tempRoot, "source-runtime");
      mkdirSync(path.join(sourceRoot, "gsv"), { recursive: true });
      mkdirSync(path.join(sourceRoot, "gsv", "__pycache__"), { recursive: true });
      writeFileSync(path.join(sourceRoot, "gsv", "text.py"), "runtime source");
      writeFileSync(path.join(sourceRoot, "gsv", "__pycache__", "text.cpython-311.pyc"), "bytecode");
      const script = path.join(tempRoot, "archive-runtime.ps1");
      const buildScriptPath = path.join(process.cwd(), "scripts", "build-layered-release.ps1");
      writeFileSync(script, `
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.IO.Compression.FileSystem
$scriptPath = '${buildScriptPath.replace(/'/g, "''")}'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($scriptPath, [ref]$tokens, [ref]$errors)
foreach ($statement in $ast.EndBlock.Statements) {
  if ($statement -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $statement.Name -in @('Ensure-Directory','Copy-RuntimeSourcePackage')) {
    . ([scriptblock]::Create($statement.Extent.Text))
  }
}
$destination = Join-Path '${tempRoot.replace(/'/g, "''")}' 'app-core/runtime'
Copy-RuntimeSourcePackage -SourcePath '${sourceRoot.replace(/'/g, "''")}' -DestinationPath $destination
[System.IO.Compression.ZipFile]::CreateFromDirectory((Join-Path '${tempRoot.replace(/'/g, "''")}' 'app-core'), (Join-Path '${tempRoot.replace(/'/g, "''")}' 'app-core.zip'))
$zip = [System.IO.Compression.ZipFile]::OpenRead((Join-Path '${tempRoot.replace(/'/g, "''")}' 'app-core.zip'))
try { $zip.Entries | ForEach-Object { $_.FullName } } finally { $zip.Dispose() }
`);
      const archiveEntries = execFileSync(
        "powershell",
        ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script],
        { encoding: "utf-8" },
      );
      expect(archiveEntries.replaceAll("\\", "/")).toContain("runtime/gsv/text.py");
      expect(archiveEntries).not.toContain("__pycache__");
      expect(archiveEntries).not.toContain(".pyc");
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  it("renames the packaged Electron executable to NeoTTSApp.exe while integrated packaging still prepares NeoTTS.exe launcher entrypoints", () => {
    const electronBuilderPath = path.join(process.cwd(), "electron-builder.yml");
    const integratedPackagePath = path.join(process.cwd(), "scripts", "build-integrated-package.ps1");
    const portableAssemblyPath = path.join(process.cwd(), "scripts", "assemble-portable.ps1");
    const bootstrapBuildPath = path.join(process.cwd(), "..", "launcher", "build-bootstrap.ps1");
    const launcherBuildPath = path.join(process.cwd(), "..", "launcher", "build.ps1");

    const electronBuilder = readFileSync(electronBuilderPath, "utf-8");
    const integratedPackage = readFileSync(integratedPackagePath, "utf-8");
    const portableAssembly = readFileSync(portableAssemblyPath, "utf-8");
    const bootstrapBuild = readFileSync(bootstrapBuildPath, "utf-8");
    const launcherBuild = readFileSync(launcherBuildPath, "utf-8");

    expect(electronBuilder).toMatch(/executableName:\s*NeoTTSApp/);
    expect(integratedPackage).toContain("build-bootstrap.ps1");
    expect(integratedPackage).toContain("NeoTTSApp.exe");
    expect(integratedPackage).toContain("NeoTTSUpdateAgent.exe");
    expect(integratedPackage).toContain("NeoTTS.exe");
    expect(portableAssembly).toContain("NeoTTSApp.exe");
    expect(portableAssembly).toContain("NeoTTS.exe");
    expect(bootstrapBuild).toContain("-H windowsgui");
    expect(launcherBuild).toContain("-H windowsgui");
  });

  it("records staged layer-package mapping metadata and version hints for reusable layered artifacts", () => {
    const stageRuntimePath = path.join(process.cwd(), "scripts", "stage-runtime.ps1");
    const integratedPackagePath = path.join(process.cwd(), "scripts", "build-integrated-package.ps1");
    const manifestPath = path.join(process.cwd(), "packaging", "manifests", "base.v1.json");
    const profilePath = path.join(process.cwd(), "packaging", "profiles", "default.v1.json");

    const stageRuntime = readFileSync(stageRuntimePath, "utf-8");
    const integratedPackage = readFileSync(integratedPackagePath, "utf-8");
    const manifest = readFileSync(manifestPath, "utf-8");
    const profile = readFileSync(profilePath, "utf-8");

    expect(stageRuntime).toContain("layerPackage");
    expect(stageRuntime).toContain('"app-core"');
    expect(stageRuntime).toContain('"runtime"');
    expect(stageRuntime).toContain('"models"');
    expect(stageRuntime).toContain('"pretrained-models"');

    expect(integratedPackage).toContain("build-layered-release.ps1");

    expect(manifest).toContain('"layerPackage": "app-core"');
    expect(manifest).toContain('"layerPackage": "models"');
    expect(manifest).toContain('"layerPackage": "pretrained-models"');

    expect(profile).toContain('"layeredPackages"');
    expect(profile).toContain('"runtimeVersion"');
    expect(profile).toContain('"runtimeVersion": "py311-cu128-v2"');
    expect(profile).toContain('"modelsVersion"');
    expect(profile).toContain('"pretrainedModelsVersion"');
    expect(stageRuntime).toContain("https://download.pytorch.org/whl/cu128");
    expect(stageRuntime).not.toContain("https://download.pytorch.org/whl/cu124");
  });

  it("adds a manually-triggered portable offline update package builder", () => {
    const offlineScriptPath = path.join(process.cwd(), "scripts", "build-offline-update-package.ps1");
    const integratedPackagePath = path.join(process.cwd(), "scripts", "build-integrated-package.ps1");
    const packageJsonPath = path.join(process.cwd(), "package.json");

    expect(existsSync(offlineScriptPath)).toBe(true);
    const offlineScript = readFileSync(offlineScriptPath, "utf-8");
    expect(offlineScript).toContain('"NeoTTS-Update-$ReleaseId.zip"');
    expect(offlineScript).toContain('"NeoTTS-Runtime-$RuntimeVersion.zip"');
    expect(offlineScript).toContain('ValidateSet("application", "runtime")');
    expect(offlineScript).toContain("channels");
    expect(offlineScript).toContain("releases");
    expect(offlineScript).toContain("packages");
    expect(offlineScript).toContain('ValidateSet("portable")');
    expect(offlineScript).toContain("Load-JsonFile");
    expect(offlineScript).toContain("Get-FileSha256");
    expect(offlineScript).toContain("$verifiedLatest.releaseId");
    expect(offlineScript).toContain("sourceManifest.releaseId");
    expect(offlineScript).toContain("manifestSha256");
    expect(offlineScript).toContain("PSObject.Properties");
    expect(offlineScript).toContain("BaselinePortableRoot");
    expect(offlineScript).toContain("Write-Utf8NoBomFile");
    expect(offlineScript).toContain("NoCompression");
    expect(offlineScript).not.toContain('Copy-Item -LiteralPath (Join-Path $layeredRootPath "channels")');
    expect(offlineScript).not.toContain('Copy-Item -LiteralPath (Join-Path $layeredRootPath "releases")');
    expect(offlineScript).not.toContain("Copy-Item -LiteralPath $packagesPath");

    const integratedPackage = readFileSync(integratedPackagePath, "utf-8");
    expect(integratedPackage).not.toContain("build-offline-update-package.ps1");

    const packageJson = readFileSync(packageJsonPath, "utf-8");
    expect(packageJson).toContain("package:update:offline");
    expect(packageJson).toContain("package:runtime:offline");
  });

  it("builds a baseline-diff portable offline update package with generated UTF-8 latest metadata", () => {
    const tempRoot = mkdtempSync(path.join(os.tmpdir(), "neotts-offline-fixture-"));
    try {
      const layeredRoot = path.join(tempRoot, "release");
      const baselineRoot = path.join(tempRoot, "baseline");
      const outputRoot = path.join(tempRoot, "output");
      mkdirSync(path.join(layeredRoot, "releases", "v0.0.2"), { recursive: true });
      mkdirSync(path.join(layeredRoot, "packages", "bootstrap"), { recursive: true });
      mkdirSync(path.join(layeredRoot, "packages", "runtime"), { recursive: true });
      mkdirSync(path.join(baselineRoot, "state"), { recursive: true });
      mkdirSync(outputRoot, { recursive: true });

      const bootstrapPayload = "bootstrap-package";
      const bootstrapHash = createHash("sha256").update(bootstrapPayload).digest("hex");
      writeFileSync(path.join(layeredRoot, "packages", "bootstrap", "0.0.2.zip"), bootstrapPayload);
      writeFileSync(path.join(layeredRoot, "packages", "runtime", "py311-cu128-v1.zip"), "runtime-package");
      const manifestPayload = JSON.stringify({
        schemaVersion: 1,
        releaseId: "v0.0.2",
        channel: "stable",
        releaseKind: "stable",
        packages: {
          bootstrap: { version: "0.0.2", sha256: bootstrapHash, sizeBytes: Buffer.byteLength(bootstrapPayload) },
          runtime: { version: "py311-cu128-v1", sha256: "runtime", sizeBytes: 15 },
        },
      });
      const latestBytes = Buffer.concat([
        Buffer.from([0xef, 0xbb, 0xbf]),
        Buffer.from(JSON.stringify({
          schemaVersion: 1,
          channel: "stable",
          releaseId: "v0.0.2",
          releaseKind: "stable",
          manifestUrl: "releases/v0.0.2/manifest.json",
          manifestSha256: createHash("sha256").update(manifestPayload).digest("hex"),
          minBootstrapVersion: "0.0.0",
          publishedAt: "2026-04-27T00:00:00.000Z",
        })),
      ]);
      writeFileSync(
        path.join(layeredRoot, "releases", "v0.0.2", "manifest.json"),
        manifestPayload,
      );
      mkdirSync(path.join(layeredRoot, "channels", "stable"), { recursive: true });
      writeFileSync(
        path.join(layeredRoot, "channels", "stable", "latest.json"),
        latestBytes,
      );
      writeFileSync(
        path.join(baselineRoot, "state", "current.json"),
        JSON.stringify({
          schemaVersion: 1,
          distributionKind: "portable",
          releaseId: "v0.0.1",
          packages: {
            bootstrap: { version: "0.0.1" },
            runtime: { version: "py311-cu128-v1" },
          },
        }),
      );

      execFileSync(
        "powershell",
        [
          "-NoProfile",
          "-ExecutionPolicy",
          "Bypass",
          "-File",
          path.join(process.cwd(), "scripts", "build-offline-update-package.ps1"),
          "-LayeredReleaseRoot",
          layeredRoot,
          "-ReleaseId",
          "v0.0.2",
          "-BaselinePortableRoot",
          baselineRoot,
          "-OutputRoot",
          outputRoot,
        ],
        { stdio: "pipe" },
      );

      const zipPath = path.join(outputRoot, "NeoTTS-Update-v0.0.2.zip");
      expect(existsSync(zipPath)).toBe(true);
      const inspection = execFileSync(
        "powershell",
        [
          "-NoProfile",
          "-Command",
          [
            "Add-Type -AssemblyName System.IO.Compression.FileSystem;",
            `$zip=[System.IO.Compression.ZipFile]::OpenRead('${zipPath.replace(/'/g, "''")}');`,
            "try {",
            "$zip.Entries | ForEach-Object { $_.FullName };",
            "$latest=$zip.GetEntry('channels/stable/latest.json');",
            "$stream=$latest.Open();",
            "try { $buffer=New-Object byte[] 3; $read=$stream.Read($buffer,0,3); \"LATEST_PREFIX=$([System.BitConverter]::ToString($buffer,0,$read))\" } finally { $stream.Dispose() }",
            "} finally { $zip.Dispose() }",
          ].join(" "),
        ],
        { encoding: "utf-8" },
      );

      expect(inspection).toContain("packages/bootstrap/0.0.2.zip");
      expect(inspection).not.toContain("packages/runtime/py311-cu128-v1.zip");
      expect(inspection).toContain("LATEST_PREFIX=7B");
      expect(inspection).not.toContain("LATEST_PREFIX=EF-BB-BF");

      const manifestPayloadFromZip = execFileSync(
        "powershell",
        ["-NoProfile", "-Command", [
          "Add-Type -AssemblyName System.IO.Compression.FileSystem;",
          `$zip=[System.IO.Compression.ZipFile]::OpenRead('${zipPath.replace(/'/g, "''")}');`,
          "try { $entry=$zip.GetEntry('releases/v0.0.2/manifest.json'); $reader=New-Object System.IO.StreamReader($entry.Open()); try { $reader.ReadToEnd() } finally { $reader.Dispose() } } finally { $zip.Dispose() }",
        ].join(" ")],
        { encoding: "utf-8" },
      );
      const offlineManifest = JSON.parse(manifestPayloadFromZip);
      expect(offlineManifest.updateKind).toBe("application");
      expect(Object.keys(offlineManifest.packages)).toEqual(["bootstrap"]);
      expect(offlineManifest.requirements.runtime).toEqual(["py311-cu128-v1", "py311-cu118-v1"]);
      expect(offlineManifest.packages.bootstrap.sha256).toBe(bootstrapHash);
      expect(offlineManifest.packages.bootstrap.sizeBytes).toBe(Buffer.byteLength(bootstrapPayload));
      expect(readFileSync(path.join(layeredRoot, "channels", "stable", "latest.json"))).toEqual(latestBytes);
      expect(readFileSync(path.join(layeredRoot, "releases", "v0.0.2", "manifest.json"), "utf-8")).toBe(manifestPayload);
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  it("rejects an altered component before publishing any offline archive", () => {
    const tempRoot = mkdtempSync(path.join(os.tmpdir(), "neotts-offline-bad-hash-"));
    try {
      const layeredRoot = path.join(tempRoot, "release");
      const outputRoot = path.join(tempRoot, "output");
      mkdirSync(path.join(layeredRoot, "releases", "v0.0.2"), { recursive: true });
      mkdirSync(path.join(layeredRoot, "packages", "shell"), { recursive: true });
      writeFileSync(path.join(layeredRoot, "packages", "shell", "v0.0.2.zip"), "altered-zip");
      writeFileSync(path.join(layeredRoot, "releases", "v0.0.2", "manifest.json"), JSON.stringify({
        schemaVersion: 1,
        releaseId: "v0.0.2",
        releaseKind: "stable",
        packages: {
          shell: { version: "v0.0.2", sha256: createHash("sha256").update("original-zip").digest("hex") },
        },
      }));
      expect(() => execFileSync("powershell", [
        "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
        path.join(process.cwd(), "scripts", "build-offline-update-package.ps1"),
        "-LayeredReleaseRoot", layeredRoot,
        "-ReleaseId", "v0.0.2",
        "-OutputRoot", outputRoot,
      ], { stdio: "pipe" })).toThrow();
      expect(existsSync(path.join(outputRoot, "NeoTTS-Update-v0.0.2.zip"))).toBe(false);
      expect(existsSync(path.join(outputRoot, "NeoTTS-Update-v0.0.2.zip.tmp"))).toBe(false);
      expect(existsSync(path.join(layeredRoot, "channels", "stable", "latest.json"))).toBe(false);
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  it("builds a standalone runtime package with its own variant and application compatibility bounds", () => {
    const tempRoot = mkdtempSync(path.join(os.tmpdir(), "neotts-runtime-offline-fixture-"));
    try {
      const layeredRoot = path.join(tempRoot, "release");
      const outputRoot = path.join(tempRoot, "output");
      const runtimePayload = "runtime-py311-cu128-v3";
      const runtimeHash = createHash("sha256").update(runtimePayload).digest("hex");
      mkdirSync(path.join(layeredRoot, "packages", "runtime"), { recursive: true });
      writeFileSync(path.join(layeredRoot, "packages", "runtime", "py311-cu128-v3.zip"), runtimePayload);

      execFileSync(
        "powershell",
        [
          "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
          path.join(process.cwd(), "scripts", "build-offline-update-package.ps1"),
          "-LayeredReleaseRoot", layeredRoot,
          "-UpdateKind", "runtime",
          "-RuntimeVersion", "py311-cu128-v3",
          "-MinAppVersion", "v0.2.3",
          "-MaxAppVersion", "v0.2.9",
          "-OutputRoot", outputRoot,
        ],
        { stdio: "pipe" },
      );

      const zipPath = path.join(outputRoot, "NeoTTS-Runtime-py311-cu128-v3.zip");
      expect(existsSync(zipPath)).toBe(true);
      const inspection = execFileSync("powershell", [
        "-NoProfile", "-Command", [
          "Add-Type -AssemblyName System.IO.Compression.FileSystem;",
          `$zip=[System.IO.Compression.ZipFile]::OpenRead('${zipPath.replace(/'/g, "''")}');`,
          "try { $zip.Entries | ForEach-Object { $_.FullName }; $entry=$zip.GetEntry('releases/runtime-py311-cu128-v3/manifest.json'); $reader=New-Object System.IO.StreamReader($entry.Open()); try { 'MANIFEST=' + $reader.ReadToEnd() } finally { $reader.Dispose() } } finally { $zip.Dispose() }",
        ].join(" "),
      ], { encoding: "utf-8" });

      expect(inspection).toContain("packages/runtime/py311-cu128-v3.zip");
      const manifestMatch = inspection.match(/MANIFEST=(\{[\s\S]+\})/);
      expect(manifestMatch).not.toBeNull();
      const runtimeManifest = JSON.parse(manifestMatch![1]);
      expect(runtimeManifest.releaseId).toBe("runtime-py311-cu128-v3");
      expect(runtimeManifest.updateKind).toBe("runtime");
      expect(runtimeManifest.runtimeVariant).toBe("cu128");
      expect(runtimeManifest.minAppVersion).toBe("v0.2.3");
      expect(runtimeManifest.maxAppVersion).toBe("v0.2.9");
      expect(runtimeManifest.packages.runtime.sha256).toBe(runtimeHash);
      expect(Object.keys(runtimeManifest.packages)).toEqual(["runtime"]);
    } finally {
      rmSync(tempRoot, { recursive: true, force: true });
    }
  });

  it("adds an automated real portable offline update acceptance test entrypoint", () => {
    const acceptanceScriptPath = path.join(process.cwd(), "scripts", "test-portable-offline-update.ps1");
    const packageJsonPath = path.join(process.cwd(), "package.json");

    expect(existsSync(acceptanceScriptPath)).toBe(true);

    const acceptanceScript = readFileSync(acceptanceScriptPath, "utf-8");
    expect(acceptanceScript).toContain("BaselinePortableRoot");
    expect(acceptanceScript).toContain("LayeredReleaseRoot");
    expect(acceptanceScript).toContain("build-offline-update-package.ps1");
    expect(acceptanceScript).toContain("-BaselinePortableRoot $baselinePortablePath");
    expect(acceptanceScript).toContain('"NeoTTS-Update-$ReleaseId.zip"');
    expect(acceptanceScript).toContain("pending-switch.json");
    expect(acceptanceScript).toContain("last-known-good.json");
    expect(acceptanceScript).toContain("cache\\offline-update\\inbox");
    expect(acceptanceScript).toContain("data\\logs");
    expect(acceptanceScript).toContain("Start-Process");

    const packageJson = readFileSync(packageJsonPath, "utf-8");
    expect(packageJson).toContain("test:portable-offline-update");
    expect(packageJson).toContain("test-portable-offline-update.ps1");
  });
});
