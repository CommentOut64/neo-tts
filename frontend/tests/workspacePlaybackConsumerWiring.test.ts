import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { describe, expect, it } from "vitest";

const baseDir = dirname(fileURLToPath(import.meta.url));

function readWorkspaceComponentSource(relativePath: string) {
  return readFileSync(resolve(baseDir, relativePath), "utf8");
}

describe("workspace playback consumer wiring", () => {
  it("WorkspaceListEditor 应消费 currentCursor 而不是旧 currentSegmentId", () => {
    const source = readWorkspaceComponentSource(
      "../src/components/workspace/WorkspaceListEditor.vue",
    );

    expect(source).toContain("currentCursor");
    expect(source).not.toContain("currentSegmentId");
  });

  it("TransportControlBar 应接入 playbackCursorError 以禁用错误态播放", () => {
    const source = readWorkspaceComponentSource(
      "../src/components/workspace/TransportControlBar.vue",
    );

    expect(source).toContain("playbackCursorError");
    expect(source).toContain("Boolean(playbackCursorError.value)");
  });

  it("TransportControlBar 在关闭自动播放时应优先从主选中段起播", () => {
    const source = readWorkspaceComponentSource(
      "../src/components/workspace/TransportControlBar.vue",
    );

    expect(source).toContain("useWorkspaceEditor");
    expect(source).toContain("!editor.autoPlayEnabled.value");
    expect(source).toContain("seekToSegment(primaryServerId)");
  });

  it("WorkspaceEditorHost 应显示自动播放按钮并接入共享状态", () => {
    const source = readWorkspaceComponentSource(
      "../src/components/workspace/WorkspaceEditorHost.vue",
    );

    expect(source).toContain("useWorkspaceEditor");
    expect(source).toContain("自动播放");
    expect(source).toContain(':aria-pressed="isAutoPlayEnabled"');
  });

  it("WaveformStrip 应接入 playbackCursorError 以禁用错误态拖拽", () => {
    const source = readWorkspaceComponentSource(
      "../src/components/workspace/WaveformStrip.vue",
    );

    expect(source).toContain("playbackCursorError");
    expect(source).toContain("if (playbackCursorError.value) return null");
  });

  it("WorkspaceView 在渲染失败时保持 TransportControlBar 可用且允许关闭失败条", () => {
    const workspaceSource = readWorkspaceComponentSource("../src/views/WorkspaceView.vue");
    const progressBarSource = readWorkspaceComponentSource(
      "../src/components/workspace/RenderJobProgressBar.vue",
    );

    expect(workspaceSource).toContain("currentRenderJob?.status === 'failed'");
    expect(workspaceSource).toContain("!['completed', 'cancelled_partial', 'failed'].includes(currentRenderJob.status)");
    expect(progressBarSource).toContain("dismissFailedJob");
    expect(progressBarSource).toContain("v-else-if=\"view.mode === 'failed'\"");
  });
});
