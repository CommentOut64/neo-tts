import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";

describe("portable offline acceptance", () => {
  it("checks changed pointers and preservation of omitted packages", () => {
    const temp = mkdtempSync(path.join(os.tmpdir(), "neotts-acceptance-"));
    try {
      const entry = path.join(process.cwd(), "scripts/test-portable-offline-update.ps1");
      const text = readFileSync(entry, "utf8");
      expect(text).not.toContain("Ensure-ChannelLatest");
      expect(text).toContain("-WindowStyle Hidden");
      const harness = path.join(temp, "check.ps1");
      writeFileSync(harness, `
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile('${entry.replaceAll("'", "''")}', [ref]$tokens, [ref]$errors)
if ($errors.Count) { throw 'parse failed' }
foreach ($statement in $ast.EndBlock.Statements) {
  if ($statement -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $statement.Name -in @('Test-UpdatedState','Load-JsonFile')) { . ([scriptblock]::Create($statement.Extent.Text)) }
}
$root = '${temp.replaceAll("'", "''")}'
$baseline = '{"releaseId":"v0.2.3","packages":{"runtime":{"version":"py311-cu128-v2"},"shell":{"version":"v0.2.3"}}}' | ConvertFrom-Json
$manifest = '{"releaseId":"runtime-py311-cu128-v3","packages":{"runtime":{"version":"py311-cu128-v3"}}}' | ConvertFrom-Json
$current = '{"releaseId":"v0.2.3","packages":{"runtime":{"version":"py311-cu128-v3"},"shell":{"version":"v0.2.3"}}}' | ConvertFrom-Json
New-Item -ItemType Directory -Force -Path (Join-Path $root 'state'), (Join-Path $root 'packages/runtime/py311-cu128-v3'), (Join-Path $root 'cache/staging/runtime-py311-cu128-v3') | Out-Null
$baseline | ConvertTo-Json -Depth 10 | Set-Content (Join-Path $root 'state/previous.json')
$current | ConvertTo-Json -Depth 10 | Set-Content (Join-Path $root 'state/current.json')
$current | ConvertTo-Json -Depth 10 | Set-Content (Join-Path $root 'state/last-known-good.json')
'{"status":"applied"}' | Set-Content (Join-Path $root 'cache/staging/runtime-py311-cu128-v3/session.json')
$argsForCheck = @{ PortableRoot=$root; TargetReleaseId='v0.2.3'; Manifest=$manifest; BaselineState=$baseline; OfflineZipName='NeoTTS-Runtime-py311-cu128-v3.zip' }
if (-not (Test-UpdatedState @argsForCheck)) { throw 'valid runtime commit rejected' }
$current.packages.shell.version = 'v0.2.4'
$current | ConvertTo-Json -Depth 10 | Set-Content (Join-Path $root 'state/current.json')
if (Test-UpdatedState @argsForCheck) { throw 'omitted package mutation accepted' }
$current.packages.shell.version = 'v0.2.3'
$current.packages.runtime.version = 'py311-cu128-v2'
$current | ConvertTo-Json -Depth 10 | Set-Content (Join-Path $root 'state/current.json')
if (Test-UpdatedState @argsForCheck) { throw 'old runtime pointer accepted merely because directory exists' }
Write-Output 'acceptance predicates passed'
`);
      expect(execFileSync("powershell", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", harness], { encoding: "utf8" })).toContain("acceptance predicates passed");
    } finally { rmSync(temp, { recursive: true, force: true }); }
  });
});
