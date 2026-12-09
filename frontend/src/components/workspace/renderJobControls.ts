import type { RenderJobStatus } from "@/types/editSession";

export type PrimaryRenderActionKind = "pause" | "resume";

export function getPrimaryRenderActionKind(
  status: RenderJobStatus | undefined,
): PrimaryRenderActionKind {
  return status === "paused" ? "resume" : "pause";
}

export function getPrimaryRenderActionLabel(
  status: RenderJobStatus | undefined,
): string {
  return getPrimaryRenderActionKind(status) === "resume" ? "恢复" : "暂停";
}
