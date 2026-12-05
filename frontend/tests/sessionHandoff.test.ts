import { describe, expect, it } from "vitest";

import {
  buildSessionHeadText,
  isExportBlockedByRenderJob,
  isRelativeTargetDir,
  isRenderJobBlockingProjectSwitch,
  resolveNavbarRuntimeHint,
  resolveWorkspaceEntryAction,
} from "../src/components/workspace/sessionHandoff";

describe("sessionHandoff", () => {
  it("项目文件恢复期间不触发输入稿重建", () => {
    expect(
      resolveWorkspaceEntryAction({
        sessionStatus: "ready",
        hasInputText: true,
        inputSource: "manual",
        draftRevision: 3,
        lastSentToSessionRevision: null,
        sourceDraftRevision: 1,
        suppressRebuildPrompt: true,
      }),
    ).toBe("idle");
  });

  it("空输入稿不会触发 workspace 初始化动作", () => {
    expect(
      resolveWorkspaceEntryAction({
        sessionStatus: "empty",
        hasInputText: false,
        inputSource: "manual",
        draftRevision: 3,
        lastSentToSessionRevision: null,
        sourceDraftRevision: null,
      }),
    ).toBe("idle");
  });

  it("empty 会话且存在输入稿时进入 initialize", () => {
    expect(
      resolveWorkspaceEntryAction({
        sessionStatus: "empty",
        hasInputText: true,
        inputSource: "manual",
        draftRevision: 3,
        lastSentToSessionRevision: 1,
        sourceDraftRevision: null,
      }),
    ).toBe("initialize");
  });

  it("ready 会话且输入稿版本领先时进入 rebuild", () => {
    expect(
      resolveWorkspaceEntryAction({
        sessionStatus: "ready",
        hasInputText: true,
        inputSource: "manual",
        draftRevision: 5,
        lastSentToSessionRevision: 4,
        sourceDraftRevision: 4,
      }),
    ).toBe("rebuild");
  });

  it("输入稿与当前 applied_text 版本一致时不触发 rebuild", () => {
    expect(
      resolveWorkspaceEntryAction({
        sessionStatus: "ready",
        hasInputText: true,
        inputSource: "applied_text",
        draftRevision: 5,
        lastSentToSessionRevision: 5,
        sourceDraftRevision: 5,
      }),
    ).toBe("idle");
  });

  it("input_handoff 不代表当前会话已提交成功，因此会触发 rebuild", () => {
    expect(
      resolveWorkspaceEntryAction({
        sessionStatus: "ready",
        hasInputText: true,
        inputSource: "input_handoff",
        draftRevision: 7,
        lastSentToSessionRevision: 5,
        sourceDraftRevision: 5,
      }),
    ).toBe("rebuild");
  });

  it("buildSessionHeadText 会按 order_key 顺序拼接当前 session display 正文", () => {
    expect(
      buildSessionHeadText([
        {
          segment_id: "seg-2",
          stem: "Hello world",
          order_key: 2,
          terminal_raw: "",
          terminal_closer_suffix: "",
          terminal_source: "synthetic",
          detected_language: "en",
          text_language: "en",
        },
        {
          segment_id: "seg-1",
          stem: "第一句",
          order_key: 1,
          terminal_raw: "？！",
          terminal_closer_suffix: "”",
          terminal_source: "original",
          detected_language: "zh",
          text_language: "zh",
        },
      ]),
    ).toBe('第一句？！”Hello world.');
  });

  it("target_dir 只允许相对路径", () => {
    expect(isRelativeTargetDir("exports/demo")).toBe(true);
    expect(isRelativeTargetDir("nested/output")).toBe(true);
    expect(isRelativeTargetDir("C:/exports/demo")).toBe(false);
    expect(isRelativeTargetDir("..\\escape")).toBe(false);
    expect(isRelativeTargetDir("/root/out")).toBe(false);
  });

  it("顶栏运行态提示优先显示暂停，其次推理中，再其次导出中", () => {
    expect(
      resolveNavbarRuntimeHint({
        currentRenderJob: {
          job_id: "job-1",
          status: "paused",
          progress: 0.5,
          message: "paused",
        },
        currentExportJob: {
          export_job_id: "export-1",
          document_id: "doc-1",
          document_version: 2,
          timeline_manifest_id: "timeline-1",
          export_kind: "segments",
          status: "exporting",
          target_dir: "exports/demo",
          overwrite_policy: "fail",
          progress: 0.5,
          message: "halfway",
          output_manifest: null,
          staging_dir: null,
          updated_at: "2026-04-07T00:00:00Z",
        },
      }),
    ).toBe("已暂停");

    expect(
      resolveNavbarRuntimeHint({
        currentRenderJob: {
          job_id: "job-2",
          status: "rendering",
          progress: 0.2,
          message: "running",
        },
        currentExportJob: null,
      }),
    ).toBe("推理中");

    expect(
      resolveNavbarRuntimeHint({
        currentRenderJob: null,
        currentExportJob: {
          export_job_id: "export-2",
          document_id: "doc-1",
          document_version: 2,
          timeline_manifest_id: "timeline-1",
          export_kind: "segments",
          status: "exporting",
          target_dir: "exports/demo",
          overwrite_policy: "fail",
          progress: 0.5,
          message: "halfway",
          output_manifest: null,
          staging_dir: null,
          updated_at: "2026-04-07T00:00:00Z",
        },
      }),
    ).toBe("导出中");

    expect(
      resolveNavbarRuntimeHint({
        currentRenderJob: null,
        currentExportJob: null,
      }),
    ).toBeNull();
  });

  it("导出门禁只在推理运行中阻断，paused 不阻断", () => {
    expect(isExportBlockedByRenderJob(null)).toBe(false);
    expect(
      isExportBlockedByRenderJob({
        job_id: "job-paused",
        status: "paused",
        progress: 0.4,
        message: "paused",
      }),
    ).toBe(false);
    expect(
      isExportBlockedByRenderJob({
        job_id: "job-running",
        status: "rendering",
        progress: 0.2,
        message: "running",
      }),
    ).toBe(true);
    expect(
      isExportBlockedByRenderJob({
        job_id: "job-queue",
        status: "queued",
        progress: 0,
        message: "queued",
      }),
    ).toBe(true);
  });

  it("渲染阻塞态与后端 ACTIVE_STATUSES 对齐，暂停与终态允许切换工程", () => {
    expect(isRenderJobBlockingProjectSwitch(null)).toBe(false);
    expect(
      isRenderJobBlockingProjectSwitch({
        job_id: "job-1",
        status: "rendering",
        progress: 0.5,
        message: "rendering",
      }),
    ).toBe(true);
    expect(
      isRenderJobBlockingProjectSwitch({
        job_id: "job-2",
        status: "cancel_requested",
        progress: 0.5,
        message: "cancelling",
      }),
    ).toBe(true);
    expect(
      isRenderJobBlockingProjectSwitch({
        job_id: "job-3",
        status: "paused",
        progress: 0.5,
        message: "paused",
      }),
    ).toBe(false);
    expect(
      isRenderJobBlockingProjectSwitch({
        job_id: "job-4",
        status: "completed",
        progress: 1,
        message: "done",
      }),
    ).toBe(false);
  });
});
