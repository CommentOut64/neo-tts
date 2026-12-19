package bootstrap

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
)

type OfflineUpdateCandidate struct {
	Path           string
	FileName       string
	UpdateKind     string
	ReleaseID      string
	Version        string
	RuntimeVersion string
	ModTime        time.Time
}

type OfflineUpdateSource struct {
	RootDir      string
	ReleaseID    string
	ArchivePath  string
	ExtractedDir string
	Latest       ChannelLatest
	Manifest     ReleaseManifest
	UpdateKind   string
}

type OfflineStartupOptions struct {
	RootDir string
	Current CurrentState
	Extract func(string, string) error
}

type OfflineStartupResult struct {
	Found  bool
	Source OfflineUpdateSource
}

type OfflineSwitchOptions struct {
	SessionID string
	Current   CurrentState
	Source    OfflineUpdateSource
	Manager   *UpdateManager
	Switcher  *Switcher
	Progress  func(StageProgress)
}

var offlineUpdatePackagePattern = regexp.MustCompile(`^NeoTTS-Update-v(\d+)\.(\d+)\.(\d+)\.zip$`)
var offlineRuntimePackagePattern = regexp.MustCompile(`^NeoTTS-Runtime-(py\d+-(?:cu118|cu128)-v\d+)\.zip$`)

func parseOfflineUpdatePackageName(fileName string) (OfflineUpdateCandidate, bool) {
	matches := offlineUpdatePackagePattern.FindStringSubmatch(fileName)
	if matches == nil {
		return OfflineUpdateCandidate{}, false
	}
	version := matches[1] + "." + matches[2] + "." + matches[3]
	return OfflineUpdateCandidate{
		FileName:   fileName,
		UpdateKind: UpdateKindApplication,
		ReleaseID:  "v" + version,
		Version:    version,
	}, true
}

func parseOfflineRuntimePackageName(fileName string) (OfflineUpdateCandidate, bool) {
	matches := offlineRuntimePackagePattern.FindStringSubmatch(fileName)
	if matches == nil {
		return OfflineUpdateCandidate{}, false
	}
	return OfflineUpdateCandidate{
		FileName:       fileName,
		UpdateKind:     UpdateKindRuntime,
		ReleaseID:      "runtime-" + matches[1],
		RuntimeVersion: matches[1],
	}, true
}

func SelectOfflineUpdateCandidate(rootDir string, currentReleaseID string) (OfflineUpdateCandidate, bool, error) {
	return selectOfflineUpdateCandidate(rootDir, CurrentState{ReleaseID: currentReleaseID})
}

func selectOfflineUpdateCandidate(rootDir string, current CurrentState) (OfflineUpdateCandidate, bool, error) {
	candidates, err := listOfflineUpdateCandidates(rootDir, current)
	if err != nil || len(candidates) == 0 {
		return OfflineUpdateCandidate{}, false, err
	}
	return candidates[0], true, nil
}

func listOfflineUpdateCandidates(rootDir string, current CurrentState) ([]OfflineUpdateCandidate, error) {
	retryPendingOfflineArchiveCleanups(rootDir)
	pendingCleanup := loadPendingOfflineArchiveCleanupSet(rootDir)

	type dirEntries struct {
		dir     string
		entries []os.DirEntry
	}
	entries, err := os.ReadDir(rootDir)
	if err != nil {
		return nil, err
	}
	inboxDir := filepath.Join(rootDir, "cache", "offline-update", "inbox")
	inboxEntries, err := os.ReadDir(inboxDir)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}

	var candidates []OfflineUpdateCandidate
	for _, group := range []dirEntries{{dir: rootDir, entries: entries}, {dir: inboxDir, entries: inboxEntries}} {
		for _, entry := range group.entries {
			if entry.IsDir() {
				continue
			}

			candidate, ok := parseOfflineUpdatePackageName(entry.Name())
			if !ok {
				candidate, ok = parseOfflineRuntimePackageName(entry.Name())
			}
			if !ok {
				continue
			}
			if candidate.UpdateKind == UpdateKindApplication && compareSemver(candidate.ReleaseID, current.ReleaseID) <= 0 {
				continue
			}
			if candidate.UpdateKind == UpdateKindRuntime && !isNewerRuntime(current.Packages["runtime"].Version, candidate.RuntimeVersion) {
				continue
			}

			info, err := entry.Info()
			if err != nil {
				return nil, err
			}
			candidate.Path = filepath.Join(group.dir, entry.Name())
			if _, excluded := pendingCleanup[canonicalRootKey(candidate.Path)]; excluded {
				continue
			}
			candidate.ModTime = info.ModTime()
			candidates = append(candidates, candidate)
		}
	}

	sort.SliceStable(candidates, func(i int, j int) bool {
		return compareOfflineCandidate(candidates[i], candidates[j]) > 0
	})
	return candidates, nil
}

func compareOfflineCandidate(left OfflineUpdateCandidate, right OfflineUpdateCandidate) int {
	if left.UpdateKind != right.UpdateKind {
		// Apply runtime first. An application package, if present beside it,
		// remains in the portable root for the next restart.
		if left.UpdateKind == UpdateKindRuntime {
			return 1
		}
		return -1
	}
	if left.UpdateKind == UpdateKindRuntime {
		return compareRuntimeVersion(left.RuntimeVersion, right.RuntimeVersion)
	}
	if result := compareSemver(left.ReleaseID, right.ReleaseID); result != 0 {
		return result
	}
	if left.ModTime.After(right.ModTime) {
		return 1
	}
	if left.ModTime.Before(right.ModTime) {
		return -1
	}
	return strings.Compare(left.Path, right.Path)
}

func PrepareOfflineUpdateSource(rootDir string, candidate OfflineUpdateCandidate, extract func(string, string) error) (OfflineUpdateSource, error) {
	if extract == nil {
		extract = ExtractZip
	}
	inboxDir := filepath.Join(rootDir, "cache", "offline-update", "inbox")
	extractedDir := filepath.Join(rootDir, "cache", "offline-update", "extracted", candidate.ReleaseID)
	if err := os.MkdirAll(inboxDir, 0o755); err != nil {
		return OfflineUpdateSource{}, err
	}

	archivePath := filepath.Join(inboxDir, filepath.Base(candidate.Path))
	if filepath.Clean(candidate.Path) != filepath.Clean(archivePath) {
		if err := os.Rename(candidate.Path, archivePath); err != nil {
			return OfflineUpdateSource{}, err
		}
	}
	if err := os.RemoveAll(extractedDir); err != nil {
		_ = quarantineOfflineArchive(rootDir, archivePath, "failed")
		return OfflineUpdateSource{}, err
	}
	if err := extract(archivePath, extractedDir); err != nil {
		_ = quarantineOfflineArchive(rootDir, archivePath, "failed")
		_ = os.RemoveAll(extractedDir)
		return OfflineUpdateSource{}, err
	}

	source, err := loadAndValidateOfflineSource(rootDir, candidate.ReleaseID, archivePath, extractedDir)
	if err != nil {
		return OfflineUpdateSource{}, err
	}
	if candidate.UpdateKind != "" && source.UpdateKind != candidate.UpdateKind {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, NewBootstrapError(ErrCodeManifestFetchFailed, "offline update type does not match archive name", nil, nil)
	}
	return source, nil
}

func PrepareOfflineUpdateForStartup(_ context.Context, options OfflineStartupOptions) (OfflineStartupResult, error) {
	if options.Current.DistributionKind != "portable" {
		return OfflineStartupResult{}, nil
	}
	if !offlinePathExists(filepath.Join(options.RootDir, "portable.flag")) {
		return OfflineStartupResult{}, nil
	}
	candidates, err := listOfflineUpdateCandidates(options.RootDir, options.Current)
	if err != nil || len(candidates) == 0 {
		return OfflineStartupResult{}, err
	}
	var lastErr error
	for _, candidate := range candidates {
		source, err := PrepareOfflineUpdateSource(options.RootDir, candidate, options.Extract)
		if err != nil {
			lastErr = err
			continue
		}
		if err := validateReleaseForCurrent(options.Current, source.Manifest); err != nil {
			// Keep structurally valid archives with missing prerequisites discoverable
			// so a prerequisite archive in the same batch can be applied first.
			_ = os.RemoveAll(source.ExtractedDir)
			lastErr = err
			continue
		}
		return OfflineStartupResult{Found: true, Source: source}, nil
	}
	return OfflineStartupResult{}, lastErr
}

func StageOfflineUpdateAndPrepareSwitch(ctx context.Context, options OfflineSwitchOptions) (CurrentState, error) {
	if options.Manager == nil {
		return CurrentState{}, NewBootstrapError(ErrCodeStageFailed, "update manager is required", nil, nil)
	}
	if options.Switcher == nil {
		return CurrentState{}, NewBootstrapError(ErrCodeSwitchFailed, "switcher is required", nil, nil)
	}
	adapter := OfflineReleaseSourceAdapter{Source: options.Source}
	manifest := adapter.Manifest()
	targetPackages := CalculateChangedPackages(options.Current, manifest, DefaultPackageOrder())
	if len(targetPackages) == 0 {
		_ = quarantineOfflineArchive(options.Source.RootDir, options.Source.ArchivePath, "failed")
		return CurrentState{}, NewBootstrapError(ErrCodeStageFailed, "offline update has no changed packages", map[string]any{"releaseId": manifest.ReleaseID}, nil)
	}

	stageSession, err := options.Manager.StageRelease(ctx, StageReleaseRequest{
		SessionID: options.SessionID,
		ReleaseID: manifest.ReleaseID,
		TargetReleaseID: func() string {
			if manifest.UpdateKind == UpdateKindRuntime {
				return options.Current.ReleaseID
			}
			return manifest.ReleaseID
		}(),
		UpdateKind:             manifest.UpdateKind,
		ManifestSHA256:         adapter.Latest().ManifestSHA256,
		NotesURL:               manifest.NotesURL,
		Requirements:           manifest.Requirements,
		OfflineArchivePath:     options.Source.ArchivePath,
		TargetPackages:         targetPackages,
		RemotePackages:         manifest.Packages,
		PackageArchiveResolver: adapter.ResolvePackageArchive,
		Progress:               options.Progress,
	})
	if err != nil {
		_ = quarantineOfflineArchive(options.Source.RootDir, options.Source.ArchivePath, "failed")
		return CurrentState{}, err
	}
	candidate, err := options.Switcher.PreparePendingSwitch(options.Current, stageSession)
	if err != nil {
		stageSession.Status = StageSessionStatusFailed
		stageSession.UpdatedAt = options.Manager.now().UTC()
		_, _ = options.Manager.store.SaveStageSession(stageSession.ReleaseID, stageSession)
		_ = quarantineOfflineArchive(options.Source.RootDir, options.Source.ArchivePath, "failed")
		return CurrentState{}, err
	}
	return candidate, nil
}

func FinishOfflineUpdateSource(source OfflineUpdateSource) error {
	return deletePathIfExists(source.ArchivePath)
}

func FinishOfflineUpdateRelease(rootDir string, releaseID string) error {
	trimmedReleaseID := strings.TrimSpace(releaseID)
	if trimmedReleaseID == "" {
		return nil
	}
	return deletePathIfExists(filepath.Join(rootDir, "cache", "offline-update", "inbox", "NeoTTS-Update-"+trimmedReleaseID+".zip"))
}

func FailOfflineUpdateSource(source OfflineUpdateSource) error {
	return quarantineOfflineArchive(source.RootDir, source.ArchivePath, "failed")
}

func CalculateChangedPackages(current CurrentState, manifest ReleaseManifest, order []string) []string {
	if len(order) == 0 {
		order = DefaultPackageOrder()
	}
	changed := make([]string, 0, len(order))
	for _, packageID := range order {
		remotePackage, ok := manifest.Packages[packageID]
		if !ok {
			continue
		}
		currentPackage, ok := current.Packages[packageID]
		if ok && currentPackage.Version == remotePackage.Version {
			continue
		}
		changed = append(changed, packageID)
	}
	return changed
}

func loadAndValidateOfflineSource(rootDir string, releaseID string, archivePath string, extractedDir string) (OfflineUpdateSource, error) {
	latestPath := filepath.Join(extractedDir, "channels", "stable", "latest.json")
	latest, _, err := loadOfflineJSON[ChannelLatest](latestPath)
	if err != nil {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, err
	}
	if latest.ReleaseID != releaseID {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, NewBootstrapError(ErrCodeManifestFetchFailed, "offline latest release id does not match package name", map[string]any{"releaseId": releaseID, "latestReleaseId": latest.ReleaseID}, nil)
	}

	manifestPath := filepath.Join(extractedDir, "releases", releaseID, "manifest.json")
	manifest, manifestPayload, err := loadOfflineJSON[ReleaseManifest](manifestPath)
	if err != nil {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, err
	}
	if manifest.ReleaseID != releaseID {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, NewBootstrapError(ErrCodeManifestFetchFailed, "offline manifest release id does not match package name", map[string]any{"releaseId": releaseID, "manifestReleaseId": manifest.ReleaseID}, nil)
	}
	if manifest.UpdateKind == "" {
		manifest.UpdateKind = UpdateKindApplication
	}
	if err := validateReleaseManifest(manifest); err != nil {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, NewBootstrapError(ErrCodeManifestFetchFailed, "offline manifest is invalid", map[string]any{"releaseId": releaseID}, err)
	}
	expected := strings.ToLower(strings.TrimSpace(latest.ManifestSHA256))
	if expected == "" {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, NewBootstrapError(ErrCodeManifestIntegrityFailed, "offline manifest sha256 is required", map[string]any{"releaseId": releaseID}, nil)
	}
	if sha256HexString(manifestPayload) != expected {
		_ = rejectInvalidOfflineArchive(rootDir, archivePath, extractedDir)
		return OfflineUpdateSource{}, NewBootstrapError(ErrCodeManifestIntegrityFailed, "offline manifest sha256 mismatch", map[string]any{"releaseId": releaseID}, nil)
	}

	return OfflineUpdateSource{
		RootDir:      rootDir,
		ReleaseID:    releaseID,
		ArchivePath:  archivePath,
		ExtractedDir: extractedDir,
		Latest:       latest,
		Manifest:     manifest,
		UpdateKind:   manifest.UpdateKind,
	}, nil
}

func isNewerRuntime(currentVersion string, candidateVersion string) bool {
	current := runtimeVersionPattern.FindStringSubmatch(currentVersion)
	candidate := runtimeVersionPattern.FindStringSubmatch(candidateVersion)
	if len(current) == 0 || len(candidate) == 0 || current[1] != candidate[1] || current[2] != candidate[2] {
		return false
	}
	return compareRuntimeVersion(candidateVersion, currentVersion) > 0
}

func compareRuntimeVersion(left string, right string) int {
	leftParts := runtimeVersionPattern.FindStringSubmatch(left)
	rightParts := runtimeVersionPattern.FindStringSubmatch(right)
	if len(leftParts) == 0 || len(rightParts) == 0 {
		return strings.Compare(left, right)
	}
	leftRevision, _ := strconv.Atoi(leftParts[3])
	rightRevision, _ := strconv.Atoi(rightParts[3])
	if leftParts[1] == rightParts[1] && leftParts[2] == rightParts[2] {
		if leftRevision < rightRevision {
			return -1
		}
		if leftRevision > rightRevision {
			return 1
		}
		return 0
	}
	return strings.Compare(left, right)
}

func loadOfflineJSON[T any](path string) (T, []byte, error) {
	var value T
	file, err := os.Open(path)
	if err != nil {
		return value, nil, err
	}
	defer file.Close()

	payload, err := io.ReadAll(file)
	if err != nil {
		return value, nil, err
	}
	decoder := json.NewDecoder(strings.NewReader(string(payload)))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&value); err != nil {
		return value, nil, fmt.Errorf("decode %s: %w", path, err)
	}
	return value, payload, nil
}

func rejectInvalidOfflineArchive(rootDir string, archivePath string, extractedDir string) error {
	quarantineErr := quarantineOfflineArchive(rootDir, archivePath, "invalid")
	removeErr := os.RemoveAll(extractedDir)
	return errors.Join(quarantineErr, removeErr)
}

func quarantineOfflineArchive(rootDir string, archivePath string, bucket string) error {
	if archivePath == "" || !offlinePathExists(archivePath) {
		return nil
	}
	targetDir := filepath.Join(rootDir, "cache", "offline-update", bucket)
	if err := os.MkdirAll(targetDir, 0o755); err != nil {
		return err
	}
	targetPath := filepath.Join(targetDir, filepath.Base(archivePath))
	_ = os.Remove(targetPath)
	return os.Rename(archivePath, targetPath)
}

func offlinePathExists(path string) bool {
	_, err := os.Stat(path)
	return err == nil
}
