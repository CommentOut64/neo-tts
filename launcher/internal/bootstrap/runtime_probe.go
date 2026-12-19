package bootstrap

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"
)

const runtimeProbeTimeout = 2 * time.Minute

const runtimeProbeCode = `import os
from pathlib import Path
import numpy
import torch
import pyopenjtalk
import backend.app.cli
import backend.app.main
import runtime.gsv.text

dictionary = Path(os.environ["OPEN_JTALK_DICT_DIR"])
required = ("sys.dic", "COPYING")
missing = [name for name in required if not (dictionary / name).is_file()]
if missing:
    raise RuntimeError(f"Open JTalk dictionary is incomplete: {missing}")
pyopenjtalk.g2p("テスト")
require_cuda = bool(getattr(torch.version, "cuda", None)) or os.environ.get("NEO_TTS_PROBE_REQUIRE_CUDA") == "1"
if require_cuda:
    if not torch.cuda.is_available():
        raise RuntimeError(f"CUDA is unavailable for CUDA runtime (torch.version.cuda={getattr(torch.version, 'cuda', None)})")
    value = torch.ones((1,), device="cuda")
    torch.cuda.synchronize()
    if value.item() != 1:
        raise RuntimeError("CUDA smoke test returned an invalid value")
print(f"runtime-probe-ok torch={torch.__version__} numpy={numpy.__version__} cuda={torch.cuda.is_available()}")
`

// ProbeRuntimeCandidate executes the candidate runtime's own interpreter before
// the current pointer is changed. The probe deliberately uses only packaged
// Python and model paths so host Python packages cannot make a broken runtime
// appear valid.
func ProbeRuntimeCandidate(rootDir string, candidate CurrentState) error {
	packageState, ok := candidate.Packages["runtime"]
	if !ok {
		return fmt.Errorf("candidate runtime package is missing")
	}
	runtimeRoot, err := ResolvePackageRoot(rootDir, candidate, "runtime")
	if err != nil {
		return err
	}
	pythonRoot := filepath.Join(runtimeRoot, "runtime", "python")
	pythonExe := filepath.Join(pythonRoot, "python.exe")
	if _, err := os.Stat(pythonExe); err != nil {
		return fmt.Errorf("candidate runtime %s has no Python interpreter: %w", packageState.Version, err)
	}
	dictionaryRoot := filepath.Join(pythonRoot, "Lib", "site-packages", "pyopenjtalk", "open_jtalk_dic_utf_8-1.11")
	if _, err := os.Stat(filepath.Join(dictionaryRoot, "sys.dic")); err != nil {
		return fmt.Errorf("candidate runtime %s has no Open JTalk dictionary: %w", packageState.Version, err)
	}
	appCoreRoot, err := ResolvePackageRoot(rootDir, candidate, "app-core")
	if err != nil {
		return fmt.Errorf("resolve candidate app-core for runtime probe: %w", err)
	}
	probeData, err := os.MkdirTemp("", "neotts-runtime-probe-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(probeData)
	torchLib := filepath.Join(pythonRoot, "Lib", "site-packages", "torch", "lib")
	systemRoot := os.Getenv("SystemRoot")
	pathEntries := []string{pythonRoot, filepath.Join(pythonRoot, "Scripts"), torchLib}
	if systemRoot != "" {
		pathEntries = append(pathEntries, filepath.Join(systemRoot, "System32"))
	}
	environment := []string{
		"PYTHONNOUSERSITE=1",
		"PYTHONDONTWRITEBYTECODE=1",
		"PYTHONPATH=" + appCoreRoot,
		"NEO_TTS_PROJECT_ROOT=" + probeData,
		"NEO_TTS_USER_DATA_ROOT=" + probeData,
		"NEO_TTS_LOGS_ROOT=" + filepath.Join(probeData, "logs"),
		"NEO_TTS_APP_CORE_ROOT=" + appCoreRoot,
		"NEO_TTS_RESOURCES_ROOT=" + appCoreRoot,
		"NEO_TTS_RUNTIME_ROOT=" + runtimeRoot,
		"NEO_TTS_DISABLE_FILE_ASSOC=1",
		"NEO_TTS_PRELOAD_ON_START=0",
		"OPEN_JTALK_DICT_DIR=" + dictionaryRoot,
		"PATH=" + strings.Join(pathEntries, string(os.PathListSeparator)),
	}
	if strings.Contains(strings.ToLower(packageState.Version), "-cu") {
		environment = append(environment, "NEO_TTS_PROBE_REQUIRE_CUDA=1")
	}
	if systemRoot != "" {
		environment = append(environment, "SystemRoot="+systemRoot, "WINDIR="+systemRoot)
	}
	if value := os.Getenv("TEMP"); value != "" {
		environment = append(environment, "TEMP="+value)
	}
	if value := os.Getenv("TMP"); value != "" {
		environment = append(environment, "TMP="+value)
	}
	ctx, cancel := context.WithTimeout(context.Background(), runtimeProbeTimeout)
	defer cancel()
	command := exec.CommandContext(ctx, pythonExe, "-B", "-c", runtimeProbeCode)
	command.Dir = appCoreRoot
	command.Env = environment
	configureHiddenCommand(command)
	output, err := command.CombinedOutput()
	if ctx.Err() != nil {
		return fmt.Errorf("candidate runtime probe timed out after %s: %s", runtimeProbeTimeout, strings.TrimSpace(string(output)))
	}
	if err != nil {
		return fmt.Errorf("candidate runtime probe failed: %w: %s", err, strings.TrimSpace(string(output)))
	}
	if !strings.Contains(string(output), "runtime-probe-ok") {
		return fmt.Errorf("candidate runtime probe did not report success: %s", strings.TrimSpace(string(output)))
	}
	return nil
}
