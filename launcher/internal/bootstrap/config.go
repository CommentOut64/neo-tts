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

type UpdateServiceConfig struct {
	Enabled   bool   `json:"enabled"`
	BaseURL   string `json:"baseUrl,omitempty"`
	LatestURL string `json:"latestUrl,omitempty"`
}

func ResolveLatestURL(rootDir string, channel string) (string, error) {
	if exact := strings.TrimSpace(os.Getenv("NEO_TTS_UPDATE_LATEST_URL")); exact != "" {
		return validateUpdateURL(exact)
	}
	if base := strings.TrimSpace(os.Getenv("NEO_TTS_UPDATE_BASE_URL")); base != "" {
		return buildLatestURL(base, channel)
	}
	path := filepath.Join(filepath.Clean(rootDir), "update-service.json")
	payload, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return "", nil
		}
		return "", fmt.Errorf("read update service configuration: %w", err)
	}
	var config UpdateServiceConfig
	if err := json.Unmarshal(payload, &config); err != nil {
		return "", fmt.Errorf("decode update service configuration: %w", err)
	}
	if !config.Enabled {
		return "", nil
	}
	if exact := strings.TrimSpace(config.LatestURL); exact != "" {
		return validateUpdateURL(exact)
	}
	if strings.TrimSpace(config.BaseURL) == "" {
		return "", fmt.Errorf("update service is enabled but baseUrl is empty")
	}
	return buildLatestURL(config.BaseURL, channel)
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
