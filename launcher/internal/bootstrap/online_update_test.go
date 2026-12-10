package bootstrap

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

func TestHTTPSOnlineUpdateStagesAndCommitsWithoutChangingRuntime(t *testing.T) {
	for _, mode := range []string{"success", "bad-package-hash", "missing-package"} {
		t.Run(mode, func(t *testing.T) {
			root := t.TempDir()
			current := seedCurrentState(t, root, "v0.2.3", "portable")
			current.Packages["runtime"] = PackageState{Version: "py311-cu128-v2"}
			writePackageFixture(t, root, "shell", "v0.2.3")
			writePackageFixture(t, root, "runtime", "py311-cu128-v2")
			store := NewStateStore(root)
			if _, err := store.SaveCurrent(current); err != nil {
				t.Fatal(err)
			}
			payload := mustZipArchive(t, map[string]string{"NeoTTSApp.exe": "new-shell"})
			manifest := ReleaseManifest{SchemaVersion: 1, ReleaseID: "v0.2.4", Channel: "stable", ReleaseKind: "stable", UpdateKind: UpdateKindApplication,
				Requirements: map[string][]string{"runtime": {"py311-cu128-v2", "py311-cu118-v2"}},
				Packages:     map[string]RemotePackage{"shell": {Version: "v0.2.4", URL: "releases/v0.2.4/packages/shell/v0.2.4.zip", SHA256: sha256Hex(payload)}}}
			if mode == "bad-package-hash" {
				remote := manifest.Packages["shell"]
				remote.SHA256 = sha256Hex([]byte("wrong"))
				manifest.Packages["shell"] = remote
			}
			manifestBytes := mustJSON(t, manifest)
			latest := ChannelLatest{SchemaVersion: 1, Channel: "stable", ReleaseID: "v0.2.4", ReleaseKind: "stable", ManifestURL: "releases/v0.2.4/manifest.json", ManifestSHA256: sha256Hex(manifestBytes), MinBootstrapVersion: "0.2.0"}
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/updates/channels/stable/latest.json":
					_ = json.NewEncoder(w).Encode(latest)
				case "/updates/releases/v0.2.4/manifest.json":
					_, _ = w.Write(manifestBytes)
				case "/updates/releases/v0.2.4/packages/shell/v0.2.4.zip":
					if mode == "missing-package" {
						http.NotFound(w, r)
						return
					}
					_, _ = w.Write(payload)
				default:
					http.NotFound(w, r)
				}
			}))
			defer server.Close()
			latestURL := server.URL + "/updates/channels/stable/latest.json"
			gotLatest, gotManifest, err := FetchLatestRelease(context.Background(), server.Client(), latestURL)
			if err != nil {
				t.Fatal(err)
			}
			response := CheckForRelease(gotLatest, gotManifest, UpdateCheckOptions{CurrentState: current, BootstrapVersion: "0.2.0"})
			if response.Status != UpdateStatusUpdateAvailable {
				t.Fatalf("check: %+v", response)
			}
			manager := NewUpdateManager(UpdateManagerOptions{RootDir: root, Store: store, Client: server.Client()})
			session, err := manager.StageRelease(context.Background(), StageReleaseRequest{SessionID: "https-test", ReleaseID: gotManifest.ReleaseID, UpdateKind: UpdateKindApplication, ManifestSHA256: gotLatest.ManifestSHA256, Requirements: gotManifest.Requirements, TargetPackages: response.ChangedPackages, RemotePackages: gotManifest.Packages})
			if mode != "success" {
				if err == nil {
					t.Fatal("expected download/integrity failure")
				}
				unchanged, loadErr := store.LoadCurrent()
				if loadErr != nil {
					t.Fatal(loadErr)
				}
				if unchanged.ReleaseID != current.ReleaseID || !packageStatesEqual(unchanged.Packages, current.Packages) {
					t.Fatal("failed staging changed current state")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			switcher := NewSwitcher(SwitcherOptions{RootDir: root, Store: store})
			candidate, err := switcher.PreparePendingSwitch(current, session)
			if err != nil {
				t.Fatal(err)
			}
			if candidate.Packages["runtime"].Version != "py311-cu128-v2" {
				t.Fatal("runtime changed")
			}
			if err := switcher.CommitPendingSwitch(candidate); err != nil {
				t.Fatal(err)
			}
			committed, err := store.LoadCurrent()
			if err != nil {
				t.Fatal(err)
			}
			if committed.ReleaseID != "v0.2.4" {
				t.Fatalf("release = %s", committed.ReleaseID)
			}
			previous, err := store.LoadPrevious()
			if err != nil {
				t.Fatal(err)
			}
			if previous.ReleaseID != current.ReleaseID {
				t.Fatal("old state not retained")
			}
		})
	}
}

func TestHTTPSUpdateRejectsInsecureReferencesAndRedirects(t *testing.T) {
	for _, reference := range []string{"http://example.test/package.zip", "file:///package.zip", "https://user:secret@example.test/package.zip", "%zz"} {
		if _, err := resolveUpdateURLReference("https://example.test/updates/channels/stable/latest.json", "stable", reference); err == nil {
			t.Fatalf("accepted %q", reference)
		}
	}
	hits := 0
	insecure := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { hits++; _, _ = w.Write([]byte("bad")) }))
	defer insecure.Close()
	secure := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { http.Redirect(w, r, insecure.URL, http.StatusFound) }))
	defer secure.Close()
	if _, _, err := FetchLatestRelease(context.Background(), secure.Client(), secure.URL+"/latest.json"); err == nil {
		t.Fatal("accepted metadata downgrade redirect")
	}
	target := filepath.Join(t.TempDir(), "package.zip")
	if err := DownloadFile(context.Background(), secure.Client(), secure.URL+"/package.zip", target); err == nil {
		t.Fatal("accepted package downgrade redirect")
	}
	if hits != 0 {
		t.Fatalf("insecure endpoint received %d requests", hits)
	}
	if _, err := os.Stat(target); !os.IsNotExist(err) {
		t.Fatal("redirect failure wrote package")
	}
}

func TestCheckForReleaseRejectsMismatchedIdentityAndDowngrade(t *testing.T) {
	manifest := ReleaseManifest{SchemaVersion: 1, ReleaseID: "v0.2.4", Channel: "stable", Packages: map[string]RemotePackage{"shell": {Version: "v0.2.4", URL: "https://example.test/shell.zip", SHA256: "abc"}}}
	current := CurrentState{ReleaseID: "v0.2.3"}
	latest := ChannelLatest{ReleaseID: "v0.2.5", Channel: "stable"}
	if got := CheckForRelease(latest, manifest, UpdateCheckOptions{CurrentState: current}); got.Status != UpdateStatusError {
		t.Fatalf("mismatched latest accepted: %+v", got)
	}
	latest.ReleaseID = manifest.ReleaseID
	current.ReleaseID = "v0.2.5"
	if err := ValidateOnlineRelease(current, latest, manifest); err == nil {
		t.Fatal("downgrade accepted by download validation")
	}
	if got := CheckForRelease(latest, manifest, UpdateCheckOptions{CurrentState: current}); got.Status != UpdateStatusUpToDate {
		t.Fatalf("downgrade advertised: %+v", got)
	}
}

func TestFetchLatestReleaseRejectsBadPackageURLAndMismatchedManifest(t *testing.T) {
	for _, mode := range []string{"malformed-url", "http-url", "wrong-release", "wrong-channel"} {
		t.Run(mode, func(t *testing.T) {
			manifest := ReleaseManifest{SchemaVersion: 1, ReleaseID: "v0.2.4", Channel: "stable", Packages: map[string]RemotePackage{"shell": {Version: "v0.2.4", URL: "releases/v0.2.4/shell.zip", SHA256: "abc"}}}
			switch mode {
			case "malformed-url":
				remote := manifest.Packages["shell"]
				remote.URL = "%zz"
				manifest.Packages["shell"] = remote
			case "http-url":
				remote := manifest.Packages["shell"]
				remote.URL = "http://example.test/shell.zip"
				manifest.Packages["shell"] = remote
			case "wrong-release":
				manifest.ReleaseID = "v0.2.5"
			case "wrong-channel":
				manifest.Channel = "beta"
			}
			payload := mustJSON(t, manifest)
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path == "/updates/channels/stable/latest.json" {
					_ = json.NewEncoder(w).Encode(ChannelLatest{SchemaVersion: 1, Channel: "stable", ReleaseID: "v0.2.4", ManifestURL: "releases/v0.2.4/manifest.json", ManifestSHA256: sha256Hex(payload)})
					return
				}
				_, _ = w.Write(payload)
			}))
			defer server.Close()
			if _, _, err := FetchLatestRelease(context.Background(), server.Client(), server.URL+"/updates/channels/stable/latest.json"); err == nil {
				t.Fatal("invalid snapshot accepted")
			}
		})
	}
}
