package bootstrap

import (
	"os"
	"path/filepath"
	"testing"
)

func TestParseOptionsDefaultsToExecutableDirectoryAndStableChannel(t *testing.T) {
	executablePath := filepath.Join(`F:\NeoTTS`, "NeoTTS.exe")

	got, err := ParseOptions(nil, executablePath, `F:\workspace`)
	if err != nil {
		t.Fatalf("ParseOptions returned error: %v", err)
	}

	if got.RootDir != filepath.Dir(executablePath) {
		t.Fatalf("RootDir = %q, want %q", got.RootDir, filepath.Dir(executablePath))
	}
	if got.Channel != "stable" {
		t.Fatalf("Channel = %q, want stable", got.Channel)
	}
	if got.StartupSource != "direct" {
		t.Fatalf("StartupSource = %q, want direct", got.StartupSource)
	}
}

func TestParseOptionsResolvesRelativeRootAgainstWorkingDirectory(t *testing.T) {
	workingDir := filepath.Join(`F:\repo`, "desktop")

	got, err := ParseOptions(
		[]string{"--root", `..\portable`, "--channel", "beta", "--startup-source", "update-agent"},
		filepath.Join(workingDir, "NeoTTS.exe"),
		workingDir,
	)
	if err != nil {
		t.Fatalf("ParseOptions returned error: %v", err)
	}

	wantRoot := filepath.Clean(filepath.Join(workingDir, `..\portable`))
	if got.RootDir != wantRoot {
		t.Fatalf("RootDir = %q, want %q", got.RootDir, wantRoot)
	}
	if got.Channel != "beta" {
		t.Fatalf("Channel = %q, want beta", got.Channel)
	}
	if got.StartupSource != "update-agent" {
		t.Fatalf("StartupSource = %q, want update-agent", got.StartupSource)
	}
}

func TestResolveLatestURLReadsEnabledPortableConfig(t *testing.T) {
	t.Setenv("NEO_TTS_UPDATE_LATEST_URL", "")
	t.Setenv("NEO_TTS_UPDATE_BASE_URL", "")
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "update-service.json"), []byte(`{"enabled":true,"baseUrl":"https://203.0.113.10:8080/updates"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	got, err := ResolveLatestURL(root, "stable")
	if err != nil {
		t.Fatal(err)
	}
	const want = "https://203.0.113.10:8080/updates/channels/stable/latest.json"
	if got != want {
		t.Fatalf("ResolveLatestURL = %q, want %q", got, want)
	}
}

func TestResolveLatestURLHonorsDisabledConfigAndEnvironmentOverrides(t *testing.T) {
	t.Setenv("NEO_TTS_UPDATE_LATEST_URL", "")
	t.Setenv("NEO_TTS_UPDATE_BASE_URL", "")
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "update-service.json"), []byte(`{"enabled":false,"baseUrl":"http://example.test/updates"}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if got, err := ResolveLatestURL(root, "stable"); err != nil || got != "" {
		t.Fatalf("disabled config returned (%q, %v), want empty URL", got, err)
	}
	t.Setenv("NEO_TTS_UPDATE_BASE_URL", "http://127.0.0.1:9090/root/")
	if got, err := ResolveLatestURL(root, "beta"); err != nil || got != "http://127.0.0.1:9090/root/channels/beta/latest.json" {
		t.Fatalf("base override returned (%q, %v)", got, err)
	}
	t.Setenv("NEO_TTS_UPDATE_LATEST_URL", "http://127.0.0.1:9090/latest.json")
	if got, err := ResolveLatestURL(root, "beta"); err != nil || got != "http://127.0.0.1:9090/latest.json" {
		t.Fatalf("exact override returned (%q, %v)", got, err)
	}
}

func TestResolveLatestURLRejectsInvalidEndpoint(t *testing.T) {
	t.Setenv("NEO_TTS_UPDATE_LATEST_URL", "")
	t.Setenv("NEO_TTS_UPDATE_BASE_URL", "")
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "update-service.json"), []byte(`{"enabled":true}`), 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := ResolveLatestURL(root, "stable"); err == nil {
		t.Fatal("expected enabled config without endpoint to fail")
	}
	t.Setenv("NEO_TTS_UPDATE_LATEST_URL", "file:///tmp/latest.json")
	if _, err := ResolveLatestURL(root, "stable"); err == nil {
		t.Fatal("expected non-HTTP endpoint to fail")
	}
}

func TestResolveLatestURLsMigratesLegacyEndpointToPrimaryWithFallback(t *testing.T) {
	t.Setenv("NEO_TTS_UPDATE_LATEST_URL", "")
	t.Setenv("NEO_TTS_UPDATE_BASE_URL", "")
	root := t.TempDir()
	configPath := filepath.Join(root, "update-service.json")
	if err := os.WriteFile(configPath, []byte(`{"enabled":true,"baseUrl":"https://47.96.190.20:58473/updates"}`), 0o600); err != nil {
		t.Fatal(err)
	}

	urls, err := ResolveLatestURLs(root, "stable")
	if err != nil {
		t.Fatalf("ResolveLatestURLs returned error: %v", err)
	}
	if len(urls) != 2 {
		t.Fatalf("len(urls) = %d, want 2 (%v)", len(urls), urls)
	}
	if urls[0] != DefaultPrimaryUpdateBaseURL+"/channels/stable/latest.json" {
		t.Fatalf("primary url = %q, want OSS primary", urls[0])
	}
	if urls[1] != LegacyFallbackUpdateBaseURL+"/channels/stable/latest.json" {
		t.Fatalf("fallback url = %q, want legacy fallback", urls[1])
	}

	// 验证磁盘上的 update-service.json 已被持久化迁移
	migratedBytes, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatal(err)
	}
	migrated := string(migratedBytes)
	if !filepath.IsAbs(configPath) || len(migrated) == 0 {
		t.Fatal("expected migrated config file to be written")
	}
	urlsAgain, err := ResolveLatestURLs(root, "stable")
	if err != nil || len(urlsAgain) != 2 || urlsAgain[0] != urls[0] || urlsAgain[1] != urls[1] {
		t.Fatalf("second ResolveLatestURLs = (%v, %v), want %v", urlsAgain, err, urls)
	}
}
