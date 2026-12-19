import { describe, expect, it } from "vitest";

import {
  getPrimaryRenderActionKind,
  getPrimaryRenderActionLabel,
} from "../src/components/workspace/renderJobControls";
import { resolveJobProgressView } from "../src/utils/jobLifecycle";

describe("render job controls", () => {
  it("paused 状态主按钮应切换为恢复", () => {
    expect(getPrimaryRenderActionKind("paused")).toBe("resume");
    expect(getPrimaryRenderActionLabel("paused")).toBe("恢复");
  });

  it("非 paused 状态主按钮保持暂停", () => {
    expect(getPrimaryRenderActionKind("rendering")).toBe("pause");
    expect(getPrimaryRenderActionLabel("rendering")).toBe("暂停");
  });

  it("无活动作业时显示空闲态", () => {
    const view = resolveJobProgressView(null);

    expect(view.mode).toBe("idle");
    expect(view.showProgressBar).toBe(false);
    expect(view.message).toBe("等待生成任务...");
  });

  it("模型加载阶段不显示进度条", () => {
    const view = resolveJobProgressView({
      job_id: "job-1",
      status: "preparing",
      phase: "loading_model",
      current_stage: "model",
      progress: 0,
      message: "模型加载中...",
    });

    expect(view.mode).toBe("model");
    expect(view.showProgressBar).toBe(false);
    expect(view.percent).toBe(0);
  });

  it("语言处理阶段不显示进度条", () => {
    const view = resolveJobProgressView({
      job_id: "job-1",
      status: "rendering",
      phase: "rendering",
      current_stage: "text_frontend",
      progress: 0,
      message: "语言处理中...",
    });

    expect(view.mode).toBe("language");
    expect(view.showProgressBar).toBe(false);
  });

  it("推理阶段使用 inference 计数显示进度条", () => {
    const view = resolveJobProgressView({
      job_id: "job-1",
      status: "rendering",
      phase: "rendering",
      current_stage: "inference",
      progress: 0.4,
      completed_segments: 2,
      total_segments: 5,
      message: "正在推理第 3/5 段。",
      stages: {
        model: { state: "completed", completed: 1, total: 1, progress: 1 },
        reference: { state: "completed", completed: 1, total: 1, progress: 1 },
        text_frontend: { state: "completed", completed: 5, total: 5, progress: 1 },
        inference: { state: "running", completed: 2, total: 5, progress: 0.4 },
        compose: { state: "pending", completed: 0, total: 1, progress: 0 },
        commit: { state: "pending", completed: 0, total: 1, progress: 0 },
      },
    });

    expect(view.mode).toBe("inference");
    expect(view.showProgressBar).toBe(true);
    expect(view.percent).toBe(40);
    expect(view.completed).toBe(2);
    expect(view.total).toBe(5);
  });

  it("失败时保留最后进度并显示错误信息", () => {
    const view = resolveJobProgressView({
      job_id: "job-1",
      status: "failed",
      phase: "failed",
      current_stage: "inference",
      progress: 0.4,
      completed_segments: 2,
      total_segments: 5,
      message: "推理失败",
    });

    expect(view.mode).toBe("failed");
    expect(view.showProgressBar).toBe(false);
    expect(view.percent).toBe(40);
  });
});
