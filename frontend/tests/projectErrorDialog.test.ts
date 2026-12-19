import { createSSRApp, h } from "vue";
import { renderToString } from "vue/server-renderer";
import { describe, expect, it } from "vitest";
import ProjectErrorDialog from "../src/components/project/ProjectErrorDialog.vue";

describe("project error dialog rename guidance", () => {
  it.each([
    ["PROJECT_RENAME_CONFLICT", "choose_name", "同目录已存在该名称", "请关闭提示后，使用其他工程名称"],
    ["PROJECT_NOT_SAVED", "save_first", "当前工程尚未保存", "请先保存当前工程"],
    ["PROJECT_TARGET_CHANGED", "refresh_state", "当前工程路径已经变化", "请刷新当前工程状态"],
    ["PROJECT_INVALID_NAME", "fix_request", "工程名称无效", "请修改工程名称"],
  ])("%s 展示中文正文和建议", async (code, action, guidance, suggestion) => {
    const app = createSSRApp({
      render: () => h(ProjectErrorDialog, {
        error: { code, action, phase: "rename", message: "重命名失败", retryable: false, request_id: "" },
      }),
    });
    for (const name of ["el-dialog", "el-button"]) {
      app.component(name, { setup: (_, { slots }) => () => h("div", slots.default?.()) });
    }
    const html = await renderToString(app);
    expect(html).toContain(guidance);
    expect(html).toContain(`建议操作：${suggestion}`);
    expect(html).not.toContain(`建议操作：${action}`);
  });
});
