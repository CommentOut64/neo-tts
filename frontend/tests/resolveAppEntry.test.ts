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
  it("empty 会话默认进入文本输入页，开启启动台偏好后进入 /projects", () => {
    expect(resolveAppEntryFromStatus("empty")).toBe("/text-input");
    expect(resolveAppEntryFromStatus("empty", false)).toBe("/text-input");
    expect(resolveAppEntryFromStatus("empty", true)).toBe("/projects");
  });

  it("ready 会话进入工作区（忽略欢迎页开关）", () => {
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
      show_welcome_on_clean_start: true,
    });

    await expect(
      resolveAppEntryPath(loadSnapshot as any, loadProjectState as any),
    ).resolves.toBe("/workspace");
  });

  it("snapshot 为 empty 或 404 且 show_welcome_on_clean_start 为 true 时进入 /projects", async () => {
    const emptySnapshot = vi.fn().mockResolvedValue({ session_status: "empty" });
    const missingSnapshot = vi.fn().mockRejectedValue(new ApiRequestError("missing", 404));
    const loadProjectState = vi.fn().mockResolvedValue({
      show_welcome_on_clean_start: true,
    });

    await expect(
      resolveAppEntryPath(emptySnapshot as any, loadProjectState as any),
    ).resolves.toBe("/projects");
    await expect(
      resolveAppEntryPath(missingSnapshot as any, loadProjectState as any),
    ).resolves.toBe("/projects");
  });

  it("snapshot 返回 404 且 project state 关闭启动台或失败时退回文本输入页", async () => {
    const loadSnapshot = vi.fn().mockRejectedValue(new ApiRequestError("missing", 404));
    const disabledState = vi.fn().mockResolvedValue({
      show_welcome_on_clean_start: false,
    });
    const failedState = vi.fn().mockRejectedValue(new ApiRequestError("down", 503));

    await expect(
      resolveAppEntryPath(loadSnapshot as any, disabledState as any),
    ).resolves.toBe("/text-input");
    await expect(
      resolveAppEntryPath(loadSnapshot as any, failedState as any),
    ).resolves.toBe("/text-input");
    await expect(resolveAppEntryPath(loadSnapshot as any)).resolves.toBe("/text-input");
  });

  it("snapshot 非 404 异常时回退到文本输入页", async () => {
    const loadSnapshot = vi.fn().mockRejectedValue(new ApiRequestError("network", null));
    const loadProjectState = vi.fn().mockResolvedValue({
      show_welcome_on_clean_start: true,
    });
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});

    await expect(
      resolveAppEntryPath(loadSnapshot as any, loadProjectState as any),
    ).resolves.toBe("/text-input");
    expect(warn).toHaveBeenCalledOnce();

    warn.mockRestore();
  });
});
