package bootstrap

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

var runtimeVersionPattern = regexp.MustCompile(`^py(\d+)-(cu118|cu128)-v(\d+)$`)
var applicationVersionPattern = regexp.MustCompile(`^v?\d+\.\d+\.\d+$`)

func ValidateReleaseRequirements(current CurrentState, requirements map[string][]string) error {
	for packageID, versions := range requirements {
		installed, ok := current.Packages[packageID]
		if !ok || !containsString(versions, installed.Version) {
			return NewBootstrapError("update-requirement-missing",
				fmt.Sprintf("更新需要组件 %s 的版本 %s，请先安装对应离线更新包（当前版本：%s）", packageID, strings.Join(versions, " / "), installed.Version),
				map[string]any{"packageId": packageID, "acceptedVersions": versions, "installedVersion": installed.Version}, nil)
		}
	}
	return nil
}

func validateReleaseManifest(manifest ReleaseManifest) error {
	if manifest.SchemaVersion != 1 || !isSafeOfflinePathSegment(manifest.ReleaseID) || len(manifest.Packages) == 0 {
		return fmt.Errorf("invalid release schema, identity or empty packages")
	}
	kind := manifest.UpdateKind
	if kind == "" {
		kind = UpdateKindApplication
	}
	switch kind {
	case UpdateKindApplication:
		if !applicationVersionPattern.MatchString(manifest.ReleaseID) {
			return fmt.Errorf("invalid application release id")
		}
	case UpdateKindRuntime:
		runtimePackage, ok := manifest.Packages["runtime"]
		parts := runtimeVersionPattern.FindStringSubmatch(runtimePackage.Version)
		if !ok || len(manifest.Packages) != 1 || len(parts) == 0 || manifest.ReleaseID != "runtime-"+runtimePackage.Version || manifest.RuntimeVariant != parts[2] {
			return fmt.Errorf("runtime update must contain exactly its declared runtime variant")
		}
		if manifest.MinAppVersion == "" {
			return fmt.Errorf("runtime update requires minAppVersion")
		}
	default:
		return fmt.Errorf("unsupported update kind %q", kind)
	}
	for _, bound := range []string{manifest.MinAppVersion, manifest.MaxAppVersion} {
		if bound != "" && !applicationVersionPattern.MatchString(bound) {
			return fmt.Errorf("invalid application compatibility bound")
		}
	}
	if manifest.MinAppVersion != "" && manifest.MaxAppVersion != "" && compareSemver(manifest.MinAppVersion, manifest.MaxAppVersion) > 0 {
		return fmt.Errorf("minAppVersion exceeds maxAppVersion")
	}
	for packageID, remote := range manifest.Packages {
		if !containsString(DefaultPackageOrder(), packageID) || !isSafeOfflinePathSegment(remote.Version) {
			return fmt.Errorf("invalid package identity %s/%s", packageID, remote.Version)
		}
	}
	for packageID, versions := range manifest.Requirements {
		if !containsString(DefaultPackageOrder(), packageID) || len(versions) == 0 {
			return fmt.Errorf("invalid required package %s", packageID)
		}
		if _, provided := manifest.Packages[packageID]; provided {
			return fmt.Errorf("package %s is both provided and required", packageID)
		}
		for _, version := range versions {
			if !isSafeOfflinePathSegment(version) {
				return fmt.Errorf("invalid required component version")
			}
		}
	}
	return nil
}

func validateReleaseForCurrent(current CurrentState, manifest ReleaseManifest) error {
	if err := validateReleaseManifest(manifest); err != nil {
		return NewBootstrapError(ErrCodeManifestFetchFailed, "更新包清单无效", nil, err)
	}
	if manifest.MinAppVersion != "" && compareSemver(current.ReleaseID, manifest.MinAppVersion) < 0 ||
		manifest.MaxAppVersion != "" && compareSemver(current.ReleaseID, manifest.MaxAppVersion) > 0 {
		return NewBootstrapError("update-app-incompatible", "更新包不适用于当前应用版本", map[string]any{"currentVersion": current.ReleaseID, "minAppVersion": manifest.MinAppVersion, "maxAppVersion": manifest.MaxAppVersion}, nil)
	}
	if err := ValidateReleaseRequirements(current, manifest.Requirements); err != nil {
		return err
	}
	if manifest.UpdateKind == UpdateKindRuntime {
		installed := runtimeVersionPattern.FindStringSubmatch(current.Packages["runtime"].Version)
		target := runtimeVersionPattern.FindStringSubmatch(manifest.Packages["runtime"].Version)
		if len(installed) == 0 || len(target) == 0 || installed[1] != target[1] || installed[2] != target[2] {
			return NewBootstrapError("runtime-variant-mismatch", "runtime 更新包的 Python/CUDA 类型与当前环境不符，请下载匹配的 cu118/cu128 更新包", nil, nil)
		}
		oldRevision, _ := strconv.Atoi(installed[3])
		newRevision, _ := strconv.Atoi(target[3])
		if newRevision <= oldRevision {
			return NewBootstrapError("runtime-not-newer", "runtime 已安装此版本或更新版本", nil, nil)
		}
	} else if runtimePackage, includesRuntime := manifest.Packages["runtime"]; includesRuntime {
		if current.Packages["runtime"].Version != runtimePackage.Version {
			return NewBootstrapError("runtime-offline-required", "应用更新包不能替换 runtime，请使用独立 runtime 离线包", nil, nil)
		}
	}
	return nil
}

func ValidateOnlineRelease(current CurrentState, latest ChannelLatest, manifest ReleaseManifest) error {
	if manifest.UpdateKind == "" {
		manifest.UpdateKind = UpdateKindApplication
	}
	if latest.ReleaseID != manifest.ReleaseID || latest.Channel != manifest.Channel || manifest.UpdateKind != UpdateKindApplication {
		return NewBootstrapError(ErrCodeManifestFetchFailed, "在线发布清单与 latest 元数据不匹配", nil, nil)
	}
	if current.ReleaseID != "" && compareSemver(manifest.ReleaseID, current.ReleaseID) < 0 {
		return NewBootstrapError(ErrCodeManifestFetchFailed, "在线更新不能降级应用版本", nil, nil)
	}
	if err := validateReleaseForCurrent(current, manifest); err != nil {
		return err
	}
	for _, packageID := range []string{"bootstrap", "update-agent", "shell", "app-core", "models", "pretrained-models"} {
		remote, exists := manifest.Packages[packageID]
		if !exists {
			continue
		}
		if strings.TrimSpace(remote.URL) == "" || strings.TrimSpace(remote.SHA256) == "" || strings.TrimSpace(remote.Version) == "" {
			return NewBootstrapError(ErrCodeManifestFetchFailed, "在线发布清单中的组件缺少下载地址或完整性信息", map[string]any{"packageId": packageID}, nil)
		}
	}
	return nil
}

func containsString(values []string, expected string) bool {
	for _, value := range values {
		if value == expected {
			return true
		}
	}
	return false
}
