package bootstrap

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestOfflineArchiveResolverMovesInsteadOfDuplicating(t *testing.T) {
	root := t.TempDir()
	extracted := filepath.Join(root, "extracted")
	sourcePath := filepath.Join(extracted, "packages", "runtime", "py311-cu128-v3.zip")
	if err := os.MkdirAll(filepath.Dir(sourcePath), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(sourcePath, []byte("runtime archive"), 0644); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(root, "downloads", "runtime.zip.partial")
	adapter := OfflineReleaseSourceAdapter{Source: OfflineUpdateSource{ExtractedDir: extracted}}
	if err := adapter.ResolvePackageArchive(context.Background(), "runtime", RemotePackage{Version: "py311-cu128-v3"}, target); err != nil {
		t.Fatal(err)
	}
	content, err := os.ReadFile(target)
	if err != nil || string(content) != "runtime archive" {
		t.Fatalf("moved archive content: %q, %v", content, err)
	}
	if _, err := os.Stat(sourcePath); !os.IsNotExist(err) {
		t.Fatal("duplicate source archive remains")
	}
}
