package bootstrap

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

// This integration exercises the real ZIP source, hash validation, extraction,
// staging and descriptor transaction. Only the hardware-dependent Python probe
// is injected; this is not a real CUDA runtime acceptance claim.
func TestOfflineRuntimeArchiveTransactionBothVariants(t *testing.T) {
	for _, variant := range []string{"cu118", "cu128"} {
		for _, rollback := range []bool{false, true} {
			name := variant + "/commit"
			if rollback {
				name = variant + "/rollback"
			}
			t.Run(name, func(t *testing.T) {
				root := t.TempDir()
				store := NewStateStore(root)
				oldVersion := "py311-" + variant + "-v2"
				newVersion := "py311-" + variant + "-v3"
				updateID := "runtime-" + newVersion
				current := CurrentState{SchemaVersion: 1, DistributionKind: "portable", ReleaseID: "v0.2.3", Packages: map[string]PackageState{
					"app-core": {Version: "v0.2.3"}, "shell": {Version: "v0.2.3"}, "runtime": {Version: oldVersion},
				}}
				for id, state := range current.Packages {
					writePackageFixture(t, root, id, state.Version)
				}
				if _, err := store.SaveCurrent(current); err != nil {
					t.Fatal(err)
				}
				writeFile(t, filepath.Join(root, "portable.flag"), nil)
				runtimeZIP := mustZipArchive(t, map[string]string{"runtime/python/python.exe": "new-python"})
				manifest := ReleaseManifest{SchemaVersion: 1, UpdateKind: UpdateKindRuntime, ReleaseID: updateID, RuntimeVariant: variant, MinAppVersion: "v0.2.0", Packages: map[string]RemotePackage{
					"runtime": {Version: newVersion, SHA256: sha256Hex(runtimeZIP)},
				}}
				manifestBytes := mustJSON(t, manifest)
				latest := ChannelLatest{SchemaVersion: 1, Channel: "stable", ReleaseID: updateID, ManifestSHA256: sha256Hex(manifestBytes)}
				outer := mustZipArchive(t, map[string]string{
					"channels/stable/latest.json":             string(mustJSON(t, latest)),
					"releases/" + updateID + "/manifest.json": string(manifestBytes),
					"packages/runtime/" + newVersion + ".zip": string(runtimeZIP),
				})
				writeFile(t, filepath.Join(root, "NeoTTS-Runtime-"+newVersion+".zip"), outer)
				prepared, err := PrepareOfflineUpdateForStartup(context.Background(), OfflineStartupOptions{RootDir: root, Current: current})
				if err != nil || !prepared.Found {
					t.Fatalf("prepare source found=%v err=%v", prepared.Found, err)
				}
				probeCalls := 0
				switcher := NewSwitcher(SwitcherOptions{RootDir: root, Store: store, RuntimeProbe: func(_ string, candidate CurrentState) error {
					probeCalls++
					if candidate.Packages["runtime"].Version != newVersion {
						t.Fatal("probe saw wrong runtime")
					}
					return nil
				}})
				candidate, err := StageOfflineUpdateAndPrepareSwitch(context.Background(), OfflineSwitchOptions{SessionID: "runtime-zip", Current: current, Source: prepared.Source, Manager: NewUpdateManager(UpdateManagerOptions{RootDir: root, Store: store}), Switcher: switcher})
				if err != nil {
					t.Fatal(err)
				}
				if probeCalls != 1 || candidate.ReleaseID != current.ReleaseID || candidate.Packages["app-core"] != current.Packages["app-core"] {
					t.Fatalf("unexpected candidate or probe: %+v calls=%d", candidate, probeCalls)
				}
				pending, err := store.LoadPendingSwitch()
				if err != nil || pending.UpdateID != updateID {
					t.Fatalf("pending=%+v err=%v", pending, err)
				}
				if rollback {
					err = switcher.RollbackPendingSwitch(ErrCodeSwitchFailed, "candidate startup failed")
				} else {
					err = switcher.CommitPendingSwitch(candidate)
				}
				if err != nil {
					t.Fatal(err)
				}
				installed, err := store.LoadCurrent()
				if err != nil {
					t.Fatal(err)
				}
				wantVersion, wantStatus := newVersion, StageSessionStatusApplied
				if rollback {
					wantVersion, wantStatus = oldVersion, StageSessionStatusFailed
				}
				if installed.ReleaseID != current.ReleaseID || installed.Packages["runtime"].Version != wantVersion {
					t.Fatalf("unexpected installed state: %+v", installed)
				}
				session, err := store.LoadStageSession(updateID)
				if err != nil || session.Status != wantStatus {
					t.Fatalf("session=%+v err=%v", session, err)
				}
				if !rollback {
					previous, err := store.LoadPrevious()
					if err != nil || previous.Packages["runtime"].Version != oldVersion {
						t.Fatalf("previous=%+v err=%v", previous, err)
					}
				}
				if _, err := os.Stat(prepared.Source.ArchivePath); !os.IsNotExist(err) {
					t.Fatalf("inbox archive remains: %v", err)
				}
				if pending, err := store.LoadPendingSwitch(); err != nil || pending.ReleaseID != "" {
					t.Fatalf("pending remains=%+v err=%v", pending, err)
				}
			})
		}
	}
}
