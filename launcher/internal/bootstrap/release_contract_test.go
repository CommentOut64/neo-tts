package bootstrap

import "testing"

func TestValidateReleaseRequirementsRequiresExactInstalledVersion(t *testing.T) {
	current := CurrentState{Packages: map[string]PackageState{
		"app-core": {Version: "v0.2.3"},
	}}
	if err := ValidateReleaseRequirements(current, map[string][]string{"app-core": {"v0.2.3", "v0.2.4"}}); err != nil {
		t.Fatalf("expected installed version to satisfy requirement, got %v", err)
	}
	if err := ValidateReleaseRequirements(current, map[string][]string{"runtime": {"py311-cu128-v3"}}); err == nil {
		t.Fatal("expected missing runtime requirement to fail")
	}
}

func TestValidateOfflineRuntimeReleaseChecksVariantAndRevision(t *testing.T) {
	current := CurrentState{
		ReleaseID: "v0.2.3",
		Packages: map[string]PackageState{
			"runtime": {Version: "py311-cu128-v2"},
		},
	}
	base := ReleaseManifest{
		SchemaVersion:  1,
		UpdateKind:     UpdateKindRuntime,
		ReleaseID:      "runtime-py311-cu128-v3",
		RuntimeVariant: "cu128",
		MinAppVersion:  "v0.2.0",
		Packages: map[string]RemotePackage{
			"runtime": {Version: "py311-cu128-v3"},
		},
	}
	if err := validateReleaseForCurrent(current, base); err != nil {
		t.Fatalf("expected matching newer runtime to pass, got %v", err)
	}

	wrongVariant := base
	wrongVariant.RuntimeVariant = "cu118"
	if err := validateReleaseForCurrent(current, wrongVariant); err == nil {
		t.Fatal("expected runtime variant mismatch to fail")
	}

	tooOld := base
	tooOld.Packages = map[string]RemotePackage{"runtime": {Version: "py311-cu128-v2"}}
	tooOld.ReleaseID = "runtime-py311-cu128-v2"
	if err := validateReleaseForCurrent(current, tooOld); err == nil {
		t.Fatal("expected non-newer runtime revision to fail")
	}
}

func TestValidateOfflineApplicationReleaseEnforcesBoundsAndRequirements(t *testing.T) {
	current := CurrentState{
		ReleaseID: "v0.2.3",
		Packages: map[string]PackageState{
			"app-core": {Version: "v0.2.3"},
			"runtime":  {Version: "py311-cu128-v3"},
		},
	}
	manifest := ReleaseManifest{
		SchemaVersion: 1,
		UpdateKind:    UpdateKindApplication,
		ReleaseID:     "v0.2.4",
		MinAppVersion: "v0.2.0",
		MaxAppVersion: "v0.2.5",
		Requirements:  map[string][]string{"runtime": {"py311-cu128-v3"}},
		Packages:      map[string]RemotePackage{"app-core": {Version: "v0.2.4"}},
	}
	if err := validateReleaseForCurrent(current, manifest); err != nil {
		t.Fatalf("expected compatible application release to pass, got %v", err)
	}

	manifest.Requirements["runtime"] = []string{"py311-cu118-v3"}
	if err := validateReleaseForCurrent(current, manifest); err == nil {
		t.Fatal("expected unmet runtime requirement to fail")
	}
	manifest.Requirements = nil
	manifest.MinAppVersion = "v0.2.4"
	if err := validateReleaseForCurrent(current, manifest); err == nil {
		t.Fatal("expected application lower bound to fail")
	}
}

func TestValidateOnlineReleaseRejectsRuntimeReplacement(t *testing.T) {
	current := CurrentState{
		ReleaseID: "v0.2.3",
		Packages:  map[string]PackageState{"runtime": {Version: "py311-cu128-v2"}},
	}
	manifest := ReleaseManifest{
		SchemaVersion: 1,
		UpdateKind:    UpdateKindApplication,
		ReleaseID:     "v0.2.4",
		Packages: map[string]RemotePackage{
			"app-core": {Version: "v0.2.4", URL: "https://example.test/app.zip", SHA256: "abc"},
			"runtime":  {Version: "py311-cu128-v3", URL: "https://example.test/runtime.zip", SHA256: "def"},
		},
	}
	latest := ChannelLatest{ReleaseID: "v0.2.4"}
	if err := ValidateOnlineRelease(current, latest, manifest); err == nil {
		t.Fatal("expected online runtime replacement to be rejected")
	}
}
