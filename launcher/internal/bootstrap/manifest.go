package bootstrap

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path"
	"strconv"
	"strings"
	"time"
)

type ChannelLatest struct {
	SchemaVersion       int       `json:"schemaVersion"`
	Channel             string    `json:"channel"`
	EnableDevRelease    bool      `json:"enableDevRelease"`
	UpdateKind          string    `json:"updateKind,omitempty"`
	ReleaseID           string    `json:"releaseId"`
	ReleaseKind         string    `json:"releaseKind"`
	ManifestURL         string    `json:"manifestUrl"`
	ManifestSHA256      string    `json:"manifestSha256"`
	MinBootstrapVersion string    `json:"minBootstrapVersion"`
	PublishedAt         time.Time `json:"publishedAt"`
}

type RemotePackage struct {
	Version   string `json:"version"`
	URL       string `json:"url"`
	SHA256    string `json:"sha256"`
	SizeBytes int64  `json:"sizeBytes,omitempty"`
}

type ReleaseManifest struct {
	SchemaVersion  int                      `json:"schemaVersion"`
	UpdateKind     string                   `json:"updateKind,omitempty"`
	ReleaseID      string                   `json:"releaseId"`
	Channel        string                   `json:"channel"`
	ReleaseKind    string                   `json:"releaseKind"`
	NotesURL       string                   `json:"notesUrl,omitempty"`
	RuntimeVariant string                   `json:"runtimeVariant,omitempty"`
	MinAppVersion  string                   `json:"minAppVersion,omitempty"`
	MaxAppVersion  string                   `json:"maxAppVersion,omitempty"`
	Requirements   map[string][]string      `json:"requirements,omitempty"`
	Packages       map[string]RemotePackage `json:"packages"`
}

const (
	UpdateKindApplication = "application"
	UpdateKindRuntime     = "runtime"
)

type UpdateStatus string

const (
	UpdateStatusIdle                     UpdateStatus = "idle"
	UpdateStatusUnavailable              UpdateStatus = "unavailable"
	UpdateStatusUpToDate                 UpdateStatus = "up-to-date"
	UpdateStatusBootstrapUpgradeRequired UpdateStatus = "bootstrap-upgrade-required"
	UpdateStatusUpdateAvailable          UpdateStatus = "update-available"
	UpdateStatusDownloading              UpdateStatus = "downloading"
	UpdateStatusReadyToRestart           UpdateStatus = "ready-to-restart"
	UpdateStatusError                    UpdateStatus = "error"
)

type CheckUpdateRequest struct {
	Channel   string `json:"channel"`
	Automatic bool   `json:"automatic"`
}

type CheckUpdateResponse struct {
	Status                 UpdateStatus    `json:"status"`
	ReleaseID              string          `json:"releaseId,omitempty"`
	NotesURL               string          `json:"notesUrl,omitempty"`
	ReleaseNotes           string          `json:"releaseNotes,omitempty"`
	ChangedPackages        []string        `json:"changedPackages,omitempty"`
	EstimatedDownloadBytes int64           `json:"estimatedDownloadBytes,omitempty"`
	MinBootstrapVersion    string          `json:"minBootstrapVersion,omitempty"`
	ErrorCode              string          `json:"errorCode,omitempty"`
	ErrorMessage           string          `json:"errorMessage,omitempty"`
	Progress               *UpdateProgress `json:"progress,omitempty"`
}

type UpdateCheckOptions struct {
	Client              *http.Client
	LatestURL           string
	CurrentState        CurrentState
	BootstrapVersion    string
	AllowedPackageOrder []string
}

func CheckForUpdate(ctx context.Context, options UpdateCheckOptions) (CheckUpdateResponse, error) {
	client := options.Client
	if client == nil {
		client = http.DefaultClient
	}

	latest, err := fetchLatestMetadata(ctx, client, options.LatestURL)
	if err != nil {
		return CheckUpdateResponse{}, err
	}
	if compareSemver(latest.ReleaseID, options.CurrentState.ReleaseID) <= 0 {
		return CheckUpdateResponse{Status: UpdateStatusUpToDate, ReleaseID: options.CurrentState.ReleaseID}, nil
	}
	if compareSemver(options.BootstrapVersion, latest.MinBootstrapVersion) < 0 {
		return CheckUpdateResponse{
			Status:              UpdateStatusBootstrapUpgradeRequired,
			ReleaseID:           latest.ReleaseID,
			MinBootstrapVersion: latest.MinBootstrapVersion,
		}, nil
	}

	manifestURL, err := resolveUpdateURLReference(options.LatestURL, latest.Channel, latest.ManifestURL)
	if err != nil {
		return CheckUpdateResponse{}, err
	}
	manifest, err := fetchAndValidateManifest(ctx, client, manifestURL, latest.ManifestSHA256)
	if err != nil {
		return CheckUpdateResponse{}, err
	}
	if err := resolvePackageURLs(options.LatestURL, latest.Channel, &manifest); err != nil {
		return CheckUpdateResponse{}, err
	}
	if strings.TrimSpace(manifest.NotesURL) != "" {
		if resolvedNotes, err := resolveUpdateURLReference(options.LatestURL, latest.Channel, manifest.NotesURL); err == nil {
			manifest.NotesURL = resolvedNotes
		}
	}
	return CheckForRelease(latest, manifest, options), nil
}

func CheckForRelease(latest ChannelLatest, manifest ReleaseManifest, options UpdateCheckOptions) CheckUpdateResponse {
	if manifest.UpdateKind == "" {
		manifest.UpdateKind = UpdateKindApplication
	}
	if manifest.UpdateKind != UpdateKindApplication {
		return CheckUpdateResponse{Status: UpdateStatusUnavailable, ReleaseID: latest.ReleaseID, ErrorCode: "runtime-online-disabled", ErrorMessage: "runtime 更新暂时只支持下载匹配的离线包。"}
	}
	if latest.ReleaseID != manifest.ReleaseID || latest.Channel != manifest.Channel {
		return CheckUpdateResponse{Status: UpdateStatusError, ErrorCode: ErrCodeManifestFetchFailed, ErrorMessage: "在线发布清单与 latest 元数据不匹配"}
	}
	if compareSemver(latest.ReleaseID, options.CurrentState.ReleaseID) <= 0 {
		return CheckUpdateResponse{Status: UpdateStatusUpToDate, ReleaseID: options.CurrentState.ReleaseID}
	}
	if compareSemver(options.BootstrapVersion, latest.MinBootstrapVersion) < 0 {
		return CheckUpdateResponse{
			Status:              UpdateStatusBootstrapUpgradeRequired,
			ReleaseID:           latest.ReleaseID,
			MinBootstrapVersion: latest.MinBootstrapVersion,
		}
	}
	if err := ValidateOnlineRelease(options.CurrentState, latest, manifest); err != nil {
		errorCode := ErrCodeManifestFetchFailed
		var bootstrapErr *BootstrapError
		if errors.As(err, &bootstrapErr) && strings.TrimSpace(bootstrapErr.Code) != "" {
			errorCode = bootstrapErr.Code
		}
		if errorCode == "runtime-offline-required" {
			errorCode = "runtime-online-disabled"
		}
		return CheckUpdateResponse{Status: UpdateStatusError, ReleaseID: latest.ReleaseID, ErrorCode: errorCode, ErrorMessage: err.Error()}
	}

	order := options.AllowedPackageOrder
	if len(order) == 0 {
		order = DefaultPackageOrder()
	}

	changedPackages := make([]string, 0, len(order))
	var estimatedBytes int64
	for _, packageID := range order {
		remotePackage, ok := manifest.Packages[packageID]
		if !ok {
			continue
		}
		currentPackage, ok := options.CurrentState.Packages[packageID]
		if ok && currentPackage.Version == remotePackage.Version {
			continue
		}
		changedPackages = append(changedPackages, packageID)
		estimatedBytes += remotePackage.SizeBytes
	}

	if len(changedPackages) == 0 {
		return CheckUpdateResponse{Status: UpdateStatusUpToDate, ReleaseID: latest.ReleaseID}
	}

	return CheckUpdateResponse{
		Status:                 UpdateStatusUpdateAvailable,
		ReleaseID:              manifest.ReleaseID,
		NotesURL:               manifest.NotesURL,
		ChangedPackages:        changedPackages,
		EstimatedDownloadBytes: estimatedBytes,
	}
}

func FetchLatestRelease(
	ctx context.Context,
	client *http.Client,
	latestURL string,
) (ChannelLatest, ReleaseManifest, error) {
	if client == nil {
		client = http.DefaultClient
	}
	latest, err := fetchLatestMetadata(ctx, client, latestURL)
	if err != nil {
		return ChannelLatest{}, ReleaseManifest{}, err
	}

	manifestURL, err := resolveUpdateURLReference(latestURL, latest.Channel, latest.ManifestURL)
	if err != nil {
		return ChannelLatest{}, ReleaseManifest{}, err
	}
	manifest, err := fetchAndValidateManifest(ctx, client, manifestURL, latest.ManifestSHA256)
	if err != nil {
		return ChannelLatest{}, ReleaseManifest{}, err
	}
	if latest.ReleaseID != manifest.ReleaseID || latest.Channel != manifest.Channel {
		return ChannelLatest{}, ReleaseManifest{}, NewBootstrapError(ErrCodeManifestFetchFailed, "在线发布清单与 latest 元数据不匹配", nil, nil)
	}
	if err := resolvePackageURLs(latestURL, latest.Channel, &manifest); err != nil {
		return ChannelLatest{}, ReleaseManifest{}, err
	}
	if strings.TrimSpace(manifest.NotesURL) != "" {
		if resolvedNotes, err := resolveUpdateURLReference(latestURL, latest.Channel, manifest.NotesURL); err == nil {
			manifest.NotesURL = resolvedNotes
		}
	}
	return latest, manifest, nil
}

func resolvePackageURLs(latestURL string, channel string, manifest *ReleaseManifest) error {
	for packageID, remotePackage := range manifest.Packages {
		if remotePackage.URL == "" {
			continue
		}
		resolved, err := resolveUpdateURLReference(latestURL, channel, remotePackage.URL)
		if err != nil {
			return fmt.Errorf("invalid update URL for package %s: %w", packageID, err)
		}
		remotePackage.URL = resolved
		manifest.Packages[packageID] = remotePackage
	}
	return nil
}

func resolveUpdateURLReference(latestURL string, channel string, reference string) (string, error) {
	latest, err := url.Parse(strings.TrimSpace(latestURL))
	if err != nil {
		return "", err
	}
	root := *latest
	suffix := "/channels/" + strings.Trim(channel, "/") + "/latest.json"
	if strings.HasSuffix(root.Path, suffix) {
		root.Path = strings.TrimSuffix(root.Path, suffix)
	} else {
		root.Path = path.Dir(root.Path)
		if root.Path == "." {
			root.Path = ""
		}
	}
	root.RawPath = ""
	if !strings.HasSuffix(root.Path, "/") {
		root.Path += "/"
	}
	ref, err := url.Parse(strings.TrimSpace(reference))
	if err != nil {
		return "", err
	}
	resolved := root.ResolveReference(ref)
	if resolved.Scheme != "http" && resolved.Scheme != "https" || resolved.Host == "" || resolved.User != nil || strings.TrimSpace(reference) == "" {
		return "", fmt.Errorf("update URL must be an absolute HTTP(S) URL without credentials")
	}
	if latest.Scheme == "https" && resolved.Scheme != "https" {
		return "", fmt.Errorf("HTTPS update metadata cannot reference an insecure URL")
	}
	return resolved.String(), nil
}

// Clone the client to preserve caller transports and timeouts without mutating
// shared clients. Once a request uses HTTPS, redirects must remain encrypted.
func updateHTTPClient(client *http.Client) *http.Client {
	if client == nil {
		client = http.DefaultClient
	}
	copy := *client
	originalRedirect := client.CheckRedirect
	copy.CheckRedirect = func(request *http.Request, via []*http.Request) error {
		for _, previous := range via {
			if previous.URL.Scheme == "https" && request.URL.Scheme != "https" {
				return fmt.Errorf("refusing HTTPS update redirect to %s", request.URL.Scheme)
			}
		}
		if originalRedirect != nil {
			return originalRedirect(request, via)
		}
		if len(via) >= 10 {
			return fmt.Errorf("stopped after 10 redirects")
		}
		return nil
	}
	return &copy
}

func resolveURLReference(baseURL string, reference string) (string, error) {
	base, err := url.Parse(strings.TrimSpace(baseURL))
	if err != nil {
		return "", err
	}
	ref, err := url.Parse(strings.TrimSpace(reference))
	if err != nil {
		return "", err
	}
	return base.ResolveReference(ref).String(), nil
}

func fetchLatestMetadata(ctx context.Context, client *http.Client, latestURL string) (ChannelLatest, error) {
	var latest ChannelLatest
	if err := fetchJSON(ctx, client, latestURL, &latest); err != nil {
		return ChannelLatest{}, NewBootstrapError(
			ErrCodeLatestFetchFailed,
			"failed to fetch latest release metadata",
			map[string]any{"url": latestURL},
			err,
		)
	}
	if latest.SchemaVersion != 1 || !applicationVersionPattern.MatchString(latest.ReleaseID) || !isSafeOfflinePathSegment(latest.Channel) {
		return ChannelLatest{}, NewBootstrapError(ErrCodeLatestFetchFailed, "invalid latest release metadata", map[string]any{"url": latestURL}, nil)
	}
	return latest, nil
}

func fetchAndValidateManifest(
	ctx context.Context,
	client *http.Client,
	manifestURL string,
	expectedSHA256 string,
) (ReleaseManifest, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, manifestURL, nil)
	if err != nil {
		return ReleaseManifest{}, NewBootstrapError(
			ErrCodeManifestFetchFailed,
			"failed to build manifest request",
			map[string]any{"url": manifestURL},
			err,
		)
	}
	response, err := updateHTTPClient(client).Do(request)
	if err != nil {
		return ReleaseManifest{}, NewBootstrapError(
			ErrCodeManifestFetchFailed,
			"failed to fetch manifest",
			map[string]any{"url": manifestURL},
			err,
		)
	}
	defer response.Body.Close()

	if response.StatusCode < 200 || response.StatusCode >= 300 {
		return ReleaseManifest{}, NewBootstrapError(
			ErrCodeManifestFetchFailed,
			fmt.Sprintf("manifest returned %d", response.StatusCode),
			map[string]any{"url": manifestURL, "statusCode": response.StatusCode},
			nil,
		)
	}

	payload, err := io.ReadAll(response.Body)
	if err != nil {
		return ReleaseManifest{}, NewBootstrapError(
			ErrCodeManifestFetchFailed,
			"failed to read manifest payload",
			map[string]any{"url": manifestURL},
			err,
		)
	}
	if sha256HexString(payload) != strings.ToLower(strings.TrimSpace(expectedSHA256)) {
		return ReleaseManifest{}, NewBootstrapError(
			ErrCodeManifestIntegrityFailed,
			"manifest sha256 mismatch",
			map[string]any{"url": manifestURL},
			nil,
		)
	}

	var manifest ReleaseManifest
	decoder := json.NewDecoder(strings.NewReader(string(payload)))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&manifest); err != nil {
		return ReleaseManifest{}, NewBootstrapError(
			ErrCodeManifestFetchFailed,
			"failed to decode manifest payload",
			map[string]any{"url": manifestURL},
			err,
		)
	}
	return manifest, nil
}

func fetchJSON(ctx context.Context, client *http.Client, requestURL string, target any) error {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, requestURL, nil)
	if err != nil {
		return err
	}
	response, err := updateHTTPClient(client).Do(request)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		return fmt.Errorf("unexpected status code %d", response.StatusCode)
	}
	decoder := json.NewDecoder(response.Body)
	decoder.DisallowUnknownFields()
	return decoder.Decode(target)
}

func DefaultPackageOrder() []string {
	return []string{
		"bootstrap",
		"update-agent",
		"shell",
		"app-core",
		"runtime",
		"models",
		"pretrained-models",
	}
}

func sha256HexString(payload []byte) string {
	sum := sha256.Sum256(payload)
	return hex.EncodeToString(sum[:])
}

func compareSemver(left string, right string) int {
	leftParts := parseSemverParts(left)
	rightParts := parseSemverParts(right)
	for index := 0; index < 3; index++ {
		switch {
		case leftParts[index] < rightParts[index]:
			return -1
		case leftParts[index] > rightParts[index]:
			return 1
		}
	}
	return 0
}

func parseSemverParts(raw string) [3]int {
	normalized := strings.TrimPrefix(strings.TrimSpace(raw), "v")
	segments := strings.SplitN(normalized, "-", 2)
	values := strings.Split(segments[0], ".")
	var parsed [3]int
	for index := 0; index < len(parsed) && index < len(values); index++ {
		value, err := strconv.Atoi(values[index])
		if err == nil {
			parsed[index] = value
		}
	}
	return parsed
}
