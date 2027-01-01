package bootstrap

import (
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"net"
	"net/url"
	"os"
	"path/filepath"
	"strings"
)

const (
	DefaultPrimaryUpdateBaseURL = "https://neo-tts-update.oss-cn-hongkong.aliyuncs.com/updates"
	LegacyFallbackUpdateBaseURL = "https://47.96.190.20:58473/updates"
)

type UpdateServiceConfig struct {
	Enabled          bool     `json:"enabled"`
	BaseURL          string   `json:"baseUrl,omitempty"`
	FallbackBaseURLs []string `json:"fallbackBaseUrls,omitempty"`
	LatestURL        string   `json:"latestUrl,omitempty"`
}

func ResolveLatestURL(rootDir string, channel string) (string, error) {
	urls, err := ResolveLatestURLs(rootDir, channel)
	if err != nil || len(urls) == 0 {
		return "", err
	}
	return urls[0], nil
}

func ResolveLatestURLs(rootDir string, channel string) ([]string, error) {
	if exact := strings.TrimSpace(os.Getenv("NEO_TTS_UPDATE_LATEST_URL")); exact != "" {
		validated, err := validateUpdateURL(exact)
		if err != nil {
			return nil, err
		}
		return []string{validated}, nil
	}
	if base := strings.TrimSpace(os.Getenv("NEO_TTS_UPDATE_BASE_URL")); base != "" {
		built, err := buildLatestURL(base, channel)
		if err != nil {
			return nil, err
		}
		return []string{built}, nil
	}
	path := filepath.Join(filepath.Clean(rootDir), "update-service.json")
	payload, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, fmt.Errorf("read update service configuration: %w", err)
	}
	var config UpdateServiceConfig
	if err := json.Unmarshal(payload, &config); err != nil {
		return nil, fmt.Errorf("decode update service configuration: %w", err)
	}
	if !config.Enabled {
		return nil, nil
	}

	// 旧版便携包升级到新版 bootstrap 后，自动将退役主地址迁往阿里云香港 OSS，并保留旧地址作为备用源
	if migrateLegacyUpdateServiceConfig(&config) {
		_, _ = writeJSONAtomic(path, config)
	}

	resolved := make([]string, 0, 1+len(config.FallbackBaseURLs))
	if exact := strings.TrimSpace(config.LatestURL); exact != "" {
		validated, err := validateUpdateURL(exact)
		if err != nil {
			return nil, err
		}
		resolved = appendUniqueString(resolved, validated)
	} else {
		if strings.TrimSpace(config.BaseURL) == "" {
			return nil, fmt.Errorf("update service is enabled but baseUrl is empty")
		}
		primary, err := buildLatestURL(config.BaseURL, channel)
		if err != nil {
			return nil, err
		}
		resolved = appendUniqueString(resolved, primary)
	}

	for _, fallbackBase := range config.FallbackBaseURLs {
		if strings.TrimSpace(fallbackBase) == "" {
			continue
		}
		fallbackURL, err := buildLatestURL(fallbackBase, channel)
		if err != nil {
			continue
		}
		resolved = appendUniqueString(resolved, fallbackURL)
	}
	return resolved, nil
}

func migrateLegacyUpdateServiceConfig(config *UpdateServiceConfig) bool {
	if config == nil || !config.Enabled || strings.TrimSpace(config.LatestURL) != "" {
		return false
	}
	normalizedBase := strings.TrimRight(strings.TrimSpace(config.BaseURL), "/")
	if !strings.EqualFold(normalizedBase, LegacyFallbackUpdateBaseURL) {
		return false
	}
	config.BaseURL = DefaultPrimaryUpdateBaseURL
	config.FallbackBaseURLs = appendUniqueString(config.FallbackBaseURLs, LegacyFallbackUpdateBaseURL)
	return true
}

func buildLatestURL(baseURL string, channel string) (string, error) {
	base, err := url.Parse(strings.TrimSpace(baseURL))
	if err != nil {
		return "", err
	}
	base.Path = strings.TrimRight(base.Path, "/") + "/channels/" + strings.TrimSpace(channel) + "/latest.json"
	base.RawPath = ""
	return validateUpdateURL(base.String())
}

func validateUpdateURL(value string) (string, error) {
	parsed, err := url.Parse(strings.TrimSpace(value))
	if err != nil {
		return "", err
	}
	if (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" {
		return "", fmt.Errorf("update URL must be an absolute http or https URL")
	}
	if parsed.Scheme == "http" && !isLoopbackHost(parsed.Hostname()) {
		return "", fmt.Errorf("update URL must use https for non-loopback hosts")
	}
	return parsed.String(), nil
}

func isLoopbackHost(hostname string) bool {
	if strings.EqualFold(hostname, "localhost") {
		return true
	}
	if ip := net.ParseIP(hostname); ip != nil {
		return ip.IsLoopback()
	}
	return false
}

type Options struct {
	RootDir       string
	Channel       string
	StartupSource string
}

func ParseOptions(args []string, executablePath string, workingDirectory string) (Options, error) {
	flagSet := flag.NewFlagSet("bootstrap", flag.ContinueOnError)
	flagSet.SetOutput(io.Discard)

	var rootDir string
	options := Options{
		Channel:       "stable",
		StartupSource: "direct",
	}
	flagSet.StringVar(&rootDir, "root", "", "bootstrap product root")
	flagSet.StringVar(&options.Channel, "channel", options.Channel, "update channel")
	flagSet.StringVar(&options.StartupSource, "startup-source", options.StartupSource, "bootstrap startup source")

	if err := flagSet.Parse(args); err != nil {
		return Options{}, err
	}
	if options.Channel == "" {
		return Options{}, fmt.Errorf("bootstrap channel cannot be empty")
	}
	if options.StartupSource == "" {
		return Options{}, fmt.Errorf("bootstrap startup source cannot be empty")
	}

	resolvedRoot, err := resolveRootDir(rootDir, executablePath, workingDirectory)
	if err != nil {
		return Options{}, err
	}
	options.RootDir = resolvedRoot
	return options, nil
}

func resolveRootDir(rootDir string, executablePath string, workingDirectory string) (string, error) {
	switch {
	case rootDir != "":
		if !filepath.IsAbs(rootDir) && workingDirectory != "" {
			rootDir = filepath.Join(workingDirectory, rootDir)
		}
	case executablePath != "":
		rootDir = filepath.Dir(executablePath)
	case workingDirectory != "":
		rootDir = workingDirectory
	default:
		return "", fmt.Errorf("bootstrap root could not be resolved")
	}

	absoluteRoot, err := filepath.Abs(rootDir)
	if err != nil {
		return "", err
	}
	return filepath.Clean(absoluteRoot), nil
}
