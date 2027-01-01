package bootstrap

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

type DownloadProgressFunc func(downloadedBytes int64, totalBytes int64)

const downloadProgressThrottle = 150 * time.Millisecond

func DownloadFile(ctx context.Context, client *http.Client, sourceURL string, targetPath string) error {
	return DownloadFileWithProgress(ctx, client, sourceURL, targetPath, nil)
}

func DownloadFileWithProgress(
	ctx context.Context,
	client *http.Client,
	sourceURL string,
	targetPath string,
	onProgress DownloadProgressFunc,
) error {
	if client == nil {
		client = http.DefaultClient
	}
	if err := os.MkdirAll(filepath.Dir(targetPath), 0o755); err != nil {
		return err
	}

	resumeOffset := int64(0)
	if info, err := os.Stat(targetPath); err == nil {
		resumeOffset = info.Size()
	} else if !os.IsNotExist(err) {
		return err
	}

	request, err := http.NewRequestWithContext(ctx, http.MethodGet, sourceURL, nil)
	if err != nil {
		return NewBootstrapError(ErrCodeDownloadFailed, "failed to build download request", map[string]any{"url": sourceURL}, err)
	}
	if resumeOffset > 0 {
		request.Header.Set("Range", fmt.Sprintf("bytes=%d-", resumeOffset))
	}
	response, err := updateHTTPClient(client).Do(request)
	if err != nil {
		return NewBootstrapError(ErrCodeDownloadFailed, "failed to download package", map[string]any{"url": sourceURL}, err)
	}
	defer response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode >= 300 {
		return NewBootstrapError(ErrCodeDownloadFailed, fmt.Sprintf("download returned %d", response.StatusCode), map[string]any{"url": sourceURL}, nil)
	}

	flags := os.O_CREATE | os.O_WRONLY
	baseBytes := int64(0)
	switch {
	case resumeOffset > 0 && response.StatusCode == http.StatusPartialContent:
		flags |= os.O_APPEND
		baseBytes = resumeOffset
	default:
		flags |= os.O_TRUNC
	}

	totalBytes := resolveDownloadTotalBytes(response, baseBytes)
	file, err := os.OpenFile(targetPath, flags, 0o644)
	if err != nil {
		return err
	}
	defer file.Close()

	if onProgress == nil {
		_, err = io.Copy(file, response.Body)
		return err
	}

	onProgress(baseBytes, totalBytes)
	downloaded := baseBytes
	lastEmit := time.Now()
	buffer := make([]byte, 64*1024)
	for {
		n, readErr := response.Body.Read(buffer)
		if n > 0 {
			if _, writeErr := file.Write(buffer[:n]); writeErr != nil {
				return writeErr
			}
			downloaded += int64(n)
			if time.Since(lastEmit) >= downloadProgressThrottle {
				onProgress(downloaded, totalBytes)
				lastEmit = time.Now()
			}
		}
		if readErr == io.EOF {
			break
		}
		if readErr != nil {
			return readErr
		}
	}
	if totalBytes <= 0 {
		totalBytes = downloaded
	}
	onProgress(downloaded, totalBytes)
	return nil
}

func resolveDownloadTotalBytes(response *http.Response, baseBytes int64) int64 {
	if contentRange := strings.TrimSpace(response.Header.Get("Content-Range")); contentRange != "" {
		if slash := strings.LastIndex(contentRange, "/"); slash >= 0 {
			if total, err := strconv.ParseInt(strings.TrimSpace(contentRange[slash+1:]), 10, 64); err == nil && total > 0 {
				return total
			}
		}
	}
	if response.ContentLength > 0 {
		return baseBytes + response.ContentLength
	}
	return 0
}
