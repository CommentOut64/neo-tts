package bootstrap

import (
	"fmt"
	"os"
	"path/filepath"
	"time"
)

type SwitcherOptions struct {
	RootDir      string
	Store        StateStore
	Now          func() time.Time
	RuntimeProbe func(string, CurrentState) error
}

type Switcher struct {
	rootDir      string
	store        StateStore
	now          func() time.Time
	runtimeProbe func(string, CurrentState) error
}

func NewSwitcher(options SwitcherOptions) *Switcher {
	rootDir := filepath.Clean(options.RootDir)
	store := options.Store
	if store.rootDir == "" {
		store = NewStateStore(rootDir)
	}
	now := options.Now
	if now == nil {
		now = time.Now
	}
	runtimeProbe := options.RuntimeProbe
	if runtimeProbe == nil {
		runtimeProbe = ProbeRuntimeCandidate
	}
	return &Switcher{
		rootDir:      rootDir,
		store:        store,
		now:          now,
		runtimeProbe: runtimeProbe,
	}
}

func (switcher *Switcher) PreparePendingSwitch(current CurrentState, session StageSessionState) (CurrentState, error) {
	candidate, err := switcher.BuildCandidateState(current, session)
	if err != nil {
		return CurrentState{}, err
	}
	if err := ValidateReleaseRequirements(current, session.Requirements); err != nil {
		return CurrentState{}, err
	}
	if runtimeChanged(current, candidate) {
		if err := switcher.runtimeProbe(switcher.rootDir, candidate); err != nil {
			return CurrentState{}, NewBootstrapError(ErrCodeStageFailed, "candidate runtime failed validation", map[string]any{"releaseId": session.ReleaseID}, err)
		}
	}

	if _, err := switcher.store.SaveLastKnownGood(current); err != nil {
		return CurrentState{}, err
	}

	pending := PendingSwitchState{
		SchemaVersion:      candidate.SchemaVersion,
		DistributionKind:   candidate.DistributionKind,
		Channel:            candidate.Channel,
		ReleaseID:          candidate.ReleaseID,
		UpdateID:           sessionUpdateID(session),
		OfflineArchivePath: session.OfflineArchivePath,
		Packages:           clonePackageStates(candidate.Packages),
		Paths:              candidate.Paths,
		CreatedAt:          switcher.now().UTC(),
	}
	if _, err := switcher.store.SavePendingSwitch(pending); err != nil {
		return CurrentState{}, err
	}
	if _, err := switcher.store.SaveCurrent(candidate); err != nil {
		return CurrentState{}, err
	}
	return candidate, nil
}

func (switcher *Switcher) CommitPendingSwitch(candidate CurrentState) error {
	pending, err := switcher.store.LoadPendingSwitch()
	if err != nil {
		return err
	}
	if pending.ReleaseID == "" {
		return fmt.Errorf("pending switch state is missing")
	}
	if candidate.ReleaseID != pending.ReleaseID || !packageStatesEqual(candidate.Packages, pending.Packages) {
		return fmt.Errorf("candidate state does not match pending switch")
	}
	lastKnownGood, err := switcher.store.LoadLastKnownGood()
	if err != nil {
		return err
	}
	if !pending.CommitConfirmed {
		if _, err := switcher.store.SavePrevious(lastKnownGood); err != nil {
			return err
		}
		pending.CommitConfirmed = true
		if _, err := switcher.store.SavePendingSwitch(pending); err != nil {
			return err
		}
	}
	if _, err := switcher.store.SaveLastKnownGood(candidate); err != nil {
		return err
	}
	if updateID := pendingUpdateID(pending); updateID != "" {
		session, err := switcher.store.LoadStageSession(updateID)
		if err != nil {
			return err
		}
		if session.ReleaseID != "" {
			session.Status = StageSessionStatusApplied
			session.UpdatedAt = switcher.now().UTC()
			if _, err := switcher.store.SaveStageSession(updateID, session); err != nil {
				return err
			}
		}
	}
	finishOfflineArchiveOrDefer(switcher.rootDir, pending.OfflineArchivePath, "")
	if err := finishOfflineArtifacts(switcher.rootDir, pending.UpdateID); err != nil {
		return err
	}
	if err := switcher.store.DeleteFailedRelease(); err != nil {
		return err
	}
	if err := switcher.store.DeletePendingSwitch(); err != nil {
		return err
	}
	return nil
}

func packageStatesEqual(left map[string]PackageState, right map[string]PackageState) bool {
	if len(left) != len(right) {
		return false
	}
	for packageID, leftState := range left {
		if rightState, ok := right[packageID]; !ok || leftState != rightState {
			return false
		}
	}
	return true
}

func (switcher *Switcher) RollbackPendingSwitch(code string, message string) error {
	pending, err := switcher.store.LoadPendingSwitch()
	if err != nil {
		return err
	}
	if pending.ReleaseID == "" {
		return fmt.Errorf("pending switch state is missing")
	}

	lastKnownGood, err := switcher.store.LoadLastKnownGood()
	if err != nil {
		return err
	}
	if lastKnownGood.ReleaseID == "" {
		return NewBootstrapError(ErrCodeRollbackFailed, "last-known-good release is missing", nil, nil)
	}
	if _, err := switcher.store.SaveCurrent(lastKnownGood); err != nil {
		return err
	}
	if _, err := switcher.store.SaveFailedRelease(FailedReleaseState{
		SchemaVersion: 1,
		ReleaseID:     pendingUpdateID(pending),
		Code:          code,
		Message:       message,
		FailedAt:      switcher.now().UTC(),
	}); err != nil {
		return err
	}
	if updateID := pendingUpdateID(pending); updateID != "" {
		session, err := switcher.store.LoadStageSession(updateID)
		if err != nil {
			return err
		}
		if session.ReleaseID != "" {
			session.Status = StageSessionStatusFailed
			session.UpdatedAt = switcher.now().UTC()
			if _, err := switcher.store.SaveStageSession(updateID, session); err != nil {
				return err
			}
		}
	}
	finishOfflineArchiveOrDefer(switcher.rootDir, pending.OfflineArchivePath, "failed")
	if err := finishOfflineArtifacts(switcher.rootDir, pending.UpdateID); err != nil {
		return err
	}
	return switcher.store.DeletePendingSwitch()
}

func (switcher *Switcher) BuildCandidateState(current CurrentState, session StageSessionState) (CurrentState, error) {
	if !isSafePathSegment(session.ReleaseID) {
		return CurrentState{}, fmt.Errorf("stage session release id is required")
	}
	if session.Status != StageSessionStatusStagedComplete || len(session.TargetPackages) == 0 || len(session.TargetPackages) != len(session.CompletedPackages) {
		return CurrentState{}, fmt.Errorf("stage session %q is not completely staged", session.ReleaseID)
	}
	targets := make(map[string]struct{}, len(session.TargetPackages))
	for _, packageID := range session.TargetPackages {
		if !isSafePathSegment(packageID) {
			return CurrentState{}, fmt.Errorf("stage session %q has invalid package id %q", session.ReleaseID, packageID)
		}
		if _, exists := targets[packageID]; exists {
			return CurrentState{}, fmt.Errorf("stage session %q contains duplicate target package %q", session.ReleaseID, packageID)
		}
		targets[packageID] = struct{}{}
		version, ok := session.PackageVersions[packageID]
		if !ok || !isSafePathSegment(version) || !sessionMarksPackageComplete(session, packageID) {
			return CurrentState{}, fmt.Errorf("stage session %q is missing completed package %q", session.ReleaseID, packageID)
		}
		root := filepath.Join(switcher.rootDir, "packages", packageID, version)
		if err := validateStagedPackage(packageID, root); err != nil {
			return CurrentState{}, fmt.Errorf("validate candidate package %s/%s: %w", packageID, version, err)
		}
		if err := verifyPackageIntegrityIfPresent(root); err != nil {
			return CurrentState{}, fmt.Errorf("validate candidate package %s/%s integrity: %w", packageID, version, err)
		}
	}
	completed := make(map[string]struct{}, len(session.CompletedPackages))
	for _, packageID := range session.CompletedPackages {
		if _, ok := targets[packageID]; !ok {
			return CurrentState{}, fmt.Errorf("stage session %q marks untargeted package %q complete", session.ReleaseID, packageID)
		}
		if _, exists := completed[packageID]; exists {
			return CurrentState{}, fmt.Errorf("stage session %q contains duplicate completed package %q", session.ReleaseID, packageID)
		}
		completed[packageID] = struct{}{}
	}
	if session.TargetReleaseID != "" && !isSafePathSegment(session.TargetReleaseID) {
		return CurrentState{}, fmt.Errorf("stage session %q has invalid target release id", session.ReleaseID)
	}

	candidate := current
	if session.TargetReleaseID != "" {
		candidate.ReleaseID = session.TargetReleaseID
	} else if session.UpdateKind != UpdateKindRuntime {
		candidate.ReleaseID = session.ReleaseID
	}
	candidate.Packages = clonePackageStates(current.Packages)
	if candidate.Packages == nil {
		candidate.Packages = make(map[string]PackageState, len(session.PackageVersions))
	}
	for _, packageID := range session.CompletedPackages {
		version := session.PackageVersions[packageID]
		if version == "" {
			continue
		}
		candidate.Packages[packageID] = PackageState{
			Version: version,
			Root:    filepath.Join(switcher.rootDir, "packages", packageID, version),
		}
	}
	for packageID := range candidate.Packages {
		root, err := ResolvePackageRoot(switcher.rootDir, candidate, packageID)
		if err != nil {
			return CurrentState{}, err
		}
		if err := validateStagedPackage(packageID, root); err != nil {
			return CurrentState{}, fmt.Errorf("candidate references invalid package %s: %w", packageID, err)
		}
	}
	return candidate, nil
}

func runtimeChanged(current CurrentState, candidate CurrentState) bool {
	before, beforeOK := current.Packages["runtime"]
	after, afterOK := candidate.Packages["runtime"]
	return afterOK && (!beforeOK || before.Version != after.Version || before.Root != after.Root)
}

func pendingUpdateID(pending PendingSwitchState) string {
	if pending.UpdateID != "" {
		return pending.UpdateID
	}
	return pending.ReleaseID
}

func sessionUpdateID(session StageSessionState) string {
	if session.UpdateID != "" {
		return session.UpdateID
	}
	return session.ReleaseID
}

type offlineArchiveCleanupTask struct {
	ArchivePath string `json:"archivePath"`
	Bucket      string `json:"bucket,omitempty"`
}

func offlineArchiveCleanupPath(rootDir string) string {
	return filepath.Join(rootDir, "cache", "offline-update", "pending-cleanup.json")
}

func finishOfflineArchiveOrDefer(rootDir string, archivePath string, bucket string) {
	if err := finishOfflineArchive(rootDir, archivePath, bucket); err != nil {
		recordPendingOfflineArchiveCleanup(rootDir, archivePath, bucket)
	}
}

func recordPendingOfflineArchiveCleanup(rootDir string, archivePath string, bucket string) {
	if archivePath == "" {
		return
	}
	path := offlineArchiveCleanupPath(rootDir)
	tasks, _ := loadJSON[[]offlineArchiveCleanupTask](path)
	cleaned := canonicalRootKey(archivePath)
	for _, existing := range tasks {
		if canonicalRootKey(existing.ArchivePath) == cleaned {
			return
		}
	}
	tasks = append(tasks, offlineArchiveCleanupTask{ArchivePath: filepath.Clean(archivePath), Bucket: bucket})
	_, _ = writeJSONAtomic(path, tasks)
}

func retryPendingOfflineArchiveCleanups(rootDir string) {
	path := offlineArchiveCleanupPath(rootDir)
	tasks, err := loadJSON[[]offlineArchiveCleanupTask](path)
	if err != nil || len(tasks) == 0 {
		return
	}
	var remaining []offlineArchiveCleanupTask
	for _, task := range tasks {
		if err := finishOfflineArchive(rootDir, task.ArchivePath, task.Bucket); err != nil {
			remaining = append(remaining, task)
		}
	}
	if len(remaining) == 0 {
		_ = deletePathIfExists(path)
		return
	}
	_, _ = writeJSONAtomic(path, remaining)
}

func loadPendingOfflineArchiveCleanupSet(rootDir string) map[string]struct{} {
	tasks, err := loadJSON[[]offlineArchiveCleanupTask](offlineArchiveCleanupPath(rootDir))
	result := make(map[string]struct{}, len(tasks))
	if err != nil {
		return result
	}
	for _, task := range tasks {
		result[canonicalRootKey(task.ArchivePath)] = struct{}{}
	}
	return result
}

func finishOfflineArchive(rootDir string, archivePath string, bucket string) error {
	if archivePath == "" {
		return nil
	}
	inbox := filepath.Join(rootDir, "cache", "offline-update", "inbox")
	if !pathWithinRoot(archivePath, inbox) || filepath.Clean(archivePath) == filepath.Clean(inbox) {
		return fmt.Errorf("offline archive is outside inbox: %s", archivePath)
	}
	if bucket != "" {
		return quarantineOfflineArchive(rootDir, archivePath, bucket)
	}
	return deletePathIfExists(archivePath)
}

func finishOfflineArtifacts(rootDir string, updateID string) error {
	if updateID == "" {
		return nil
	}
	if !isSafePathSegment(updateID) {
		return fmt.Errorf("invalid offline update id %q", updateID)
	}
	for _, path := range []string{
		filepath.Join(rootDir, "cache", "offline-update", "extracted", updateID),
		filepath.Join(rootDir, "cache", "staging", updateID, "work"),
	} {
		if err := os.RemoveAll(path); err != nil {
			return err
		}
	}
	return nil
}

func clonePackageStates(input map[string]PackageState) map[string]PackageState {
	if input == nil {
		return nil
	}
	cloned := make(map[string]PackageState, len(input))
	for key, value := range input {
		cloned[key] = value
	}
	return cloned
}
