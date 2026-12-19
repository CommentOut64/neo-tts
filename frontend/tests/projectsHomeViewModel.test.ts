import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

import {
  filterProjectListItems,
  formatProjectFileSize,
  formatRelativeProjectTime,
  mergeProjectListItems,
} from "../src/components/project/projectLibraryViewModel";
import type { ProjectListItem } from "../src/types/projects";

function makeItem(overrides: Partial<ProjectListItem> = {}): ProjectListItem {
  return {
    path: "F:\\Projects\\demo.neo",
    name: "demo",
    file_name: "demo.neo",
    project_id: "p1",
    exists: true,
    health: "ok",
    health_message: null,
    save_revision: 1,
    segment_count: 3,
    text_preview: "默认预览内容",
    model_id: "neuro2",
    preset_id: "default",
    model_resolution_status: "exact",
    file_size_bytes: 2048,
    file_modified_at: "2026-11-22T09:00:00Z",
    last_opened_at: null,
    last_action: null,
    pinned: false,
    is_active: false,
    source: "discovered",
    ...overrides,
  };
}

describe("projectLibraryViewModel", () => {
  it("mergeProjectListItems 合并去重 recent 与 discovered，按当前打开/置顶/时间排序", () => {
    const recent = [
      makeItem({
        path: "F:\\Projects\\ep1.neo",
        name: "ep1",
        file_name: "ep1.neo",
        pinned: true,
        last_opened_at: "2026-11-22T08:00:00Z",
        last_action: "open",
        source: "recent",
        text_preview: null,
      }),
      makeItem({
        path: "F:\\Missing\\gone.neo",
        name: "gone",
        file_name: "gone.neo",
        exists: false,
        health: "missing",
        last_opened_at: "2026-11-22T10:00:00Z",
        source: "recent",
      }),
    ];
    const discovered = [
      makeItem({
        path: "f:/projects/ep1.neo",
        name: "ep1",
        file_name: "ep1.neo",
        text_preview: "第一集开场白",
        source: "discovered",
      }),
      makeItem({
        path: "F:\\Projects\\ep2.neo",
        name: "ep2",
        file_name: "ep2.neo",
        is_active: true,
        file_modified_at: "2026-11-22T07:00:00Z",
        source: "discovered",
      }),
    ];

    const merged = mergeProjectListItems(recent, discovered);

    expect(merged.map((item) => item.name)).toEqual(["ep2", "ep1", "gone"]);
    expect(merged[1].source).toBe("both");
    expect(merged[1].pinned).toBe(true);
    expect(merged[1].text_preview).toBe("第一集开场白");
    expect(merged[1].last_opened_at).toBe("2026-11-22T08:00:00Z");
  });

  it("filterProjectListItems 按标签与关键字过滤", () => {
    const items = [
      makeItem({ name: "alpha", file_name: "alpha.neo", source: "recent", text_preview: "你好世界" }),
      makeItem({ name: "beta", file_name: "beta.neo", source: "discovered", model_id: "gsv-pro" }),
      makeItem({ name: "gamma", file_name: "gamma.neo", source: "both", text_preview: "配音正文" }),
    ];

    expect(filterProjectListItems(items, "recent", "").map((i) => i.name)).toEqual(["alpha", "gamma"]);
    expect(filterProjectListItems(items, "discovered", "").map((i) => i.name)).toEqual(["beta", "gamma"]);
    expect(filterProjectListItems(items, "all", "配音").map((i) => i.name)).toEqual(["gamma"]);
    expect(filterProjectListItems(items, "all", "gsv-pro").map((i) => i.name)).toEqual(["beta"]);

    const fulltextItems = [
      makeItem({
        name: "fulltext",
        file_name: "fulltext.neo",
        text_preview: "第一句春天。 第二句夏天。",
        search_text: "第一句春天。 第二句夏天。 第五句四季轮回。",
      }),
    ];
    expect(filterProjectListItems(fulltextItems, "all", "四季轮回").map((i) => i.name)).toEqual([
      "fulltext",
    ]);
  });

  it("formatProjectFileSize 与 formatRelativeProjectTime 格式化稳定", () => {
    expect(formatProjectFileSize(null)).toBe("");
    expect(formatProjectFileSize(512)).toBe("512 B");
    expect(formatProjectFileSize(1536)).toBe("1.5 KB");
    expect(formatProjectFileSize(5 * 1024 * 1024)).toBe("5.0 MB");

    const now = new Date(2026, 10, 22, 15, 30, 0).getTime();
    const thirtySecAgo = new Date(now - 30_000).toISOString();
    const tenMinAgo = new Date(now - 10 * 60_000).toISOString();
    const twoHoursAgo = new Date(now - 2 * 3_600_000).toISOString();
    const yesterday = new Date(2026, 10, 21, 9, 5, 0).toISOString();
    const lastMonth = new Date(2026, 9, 8, 14, 2, 0).toISOString();
    const lastYear = new Date(2025, 4, 3, 12, 0, 0).toISOString();

    expect(formatRelativeProjectTime(thirtySecAgo, now)).toBe("刚刚");
    expect(formatRelativeProjectTime(tenMinAgo, now)).toBe("10 分钟前");
    expect(formatRelativeProjectTime(twoHoursAgo, now)).toBe("2 小时前");
    expect(formatRelativeProjectTime(yesterday, now)).toBe("昨天 09:05");
    expect(formatRelativeProjectTime(lastMonth, now)).toBe("10-08 14:02");
    expect(formatRelativeProjectTime(lastYear, now)).toBe("2025-05-03");
  });

  it("静态检查：路由注册 /projects、AppNavbar 保留线性三步导航与模型库入口且启动台接入目录设置与启动偏好", () => {
    const routerSource = readFileSync(
      path.join(process.cwd(), "src", "router", "index.ts"),
      "utf-8",
    );
    const navbarSource = readFileSync(
      path.join(process.cwd(), "src", "components", "AppNavbar.vue"),
      "utf-8",
    );
    const homeSource = readFileSync(
      path.join(process.cwd(), "src", "views", "ProjectsHomeView.vue"),
      "utf-8",
    );

    expect(routerSource).toContain("path: '/projects'");
    expect(routerSource).toContain("ProjectsHomeView.vue");
    expect(navbarSource).toContain("path: '/projects', label: '项目'");
    expect(navbarSource).toContain("path: '/text-input', label: '文本输入'");
    expect(navbarSource).toContain("path: '/workspace', label: '语音合成'");
    // S5-4 移除旧 /voices 模型管理页；模型库改由 /models 走新的模型目录 API
    expect(navbarSource).toContain("path: '/models', label: '模型库'");
    expect(navbarSource).not.toContain("path: '/voices'");
    expect(routerSource).toContain("path: '/models'");
    expect(homeSource).toContain("useSettingsDialog");
    expect(homeSource).toContain("openSettings('storage')");
    expect(homeSource).toContain("show_welcome_on_clean_start");
    expect(homeSource).toContain("resolveAbsolutePathForFile");
  });
});
