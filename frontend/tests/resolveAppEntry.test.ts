import { describe, expect, it, vi } from "vitest";

vi.mock("@/api/projects", () => ({
  getProjectState: vi.fn().mockRejectedValue(new Error("unmocked")),
}));

import { ApiRequestError } from "../src/api/requestSupport";
import {
  resolveAppEntryFromStatus,
  resolveAppEntryPath,
} from "../src/router/resolveAppEntry";

describe("resolveAppEntry", () => {
  it("empty 会话无活动工程时进入 /projects，有活动工程时进入 /text-input", () => {
    expect(resolveAppEntryFromStatus("empty")).toBe("/projects");
    expect(resolveAppEntryFromStatus("empty", false)).toBe("/projects");
    expect(resolveAppEntryFromStatus("empty", true)).toBe("/text-input");
  });

  it("ready 会话进入工作区", () => {
    expect(resolveAppEntryFromStatus("ready")).toBe("/workspace");
    expect(resolveAppEntryFromStatus("ready", true)).toBe("/workspace");
  });

  it("initializing 会话进入工作区", () => {
    expect(resolveAppEntryFromStatus("initializing")).toBe("/workspace");
  });

  it("failed 会话也保留在工作区", () => {
    expect(resolveAppEntryFromStatus("failed")).toBe("/workspace");
  });

  it("根入口探测到 ready snapshot 时直达工作区", async () => {
    const loadSnapshot = vi.fn().mockResolvedValue({
      session_status: "ready",
    });
    const loadProjectState = vi.fn().mockResolvedValue({
      workspace_id: "w1",
      project_id: "p1",
    });

    await expect(
      resolveAppEntryPath(loadSnapshot as any, loadProjectState as any),
    ).resolves.toBe("/workspace");
  });

  it("snapshot 为 empty 或 404 且无活动工程时进入 /projects", async () => {
    const emptySnapshot = vi.fn().mockResolvedValue({ session_status: "empty" });
    const missingSnapshot = vi.fn().mockRejectedValue(new ApiRequestError("missing", 404));
    const idleProjectState = vi.fn().mockResolvedValue({
      workspace_id: null,
      project_id: null,
      target_path: null,
    });

    await expect(
      resolveAppEntryPath(emptySnapshot as any, idleProjectState as any),
    ).resolves.toBe("/projects");
    await expect(
      resolveAppEntryPath(missingSnapshot as any, idleProjectState as any),
    ).resolves.toBe("/projects");
  });

  it("snapshot 为 empty 或 404 但已有活动起稿工程时进入 /text-input", async () => {
    const emptySnapshot = vi.fn().mockResolvedValue({ session_status: "empty" });
    const missingSnapshot = vi.fn().mockRejectedValue(new ApiRequestError("missing", 404));
    const draftProjectState = vi.fn().mockResolvedValue({
      workspace_id: "w-draft",
      project_id: "p-draft",
      target_path: null,
    });

    await expect(
      resolveAppEntryPath(emptySnapshot as any, draftProjectState as any),
    ).resolves.toBe("/text-input");
    await expect(
      resolveAppEntryPath(missingSnapshot as any, draftProjectState as any),
    ).resolves.toBe("/text-input");
  });

  it("snapshot 返回异常且无活动工程时安全回退到 /projects", async () => {
    const loadSnapshot = vi.fn().mockRejectedValue(new ApiRequestError("network", null));
    const idleProjectState = vi.fn().mockResolvedValue({
      workspace_id: null,
      project_id: null,
      target_path: null,
    });
    const failedState = vi.fn().mockRejectedValue(new ApiRequestError("down", 503));
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});

    await expect(
      resolveAppEntryPath(loadSnapshot as any, idleProjectState as any),
    ).resolves.toBe("/projects");
    await expect(
      resolveAppEntryPath(loadSnapshot as any, failedState as any),
    ).resolves.toBe("/projects");
    await expect(resolveAppEntryPath(loadSnapshot as any)).resolves.toBe("/projects");
    expect(warn).toHaveBeenCalledTimes(3);

    warn.mockRestore();
  });
});
