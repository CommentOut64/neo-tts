import { describe, expect, it } from "vitest";

import { resolveParameterScope } from "../src/components/workspace/parameter-panel/resolveParameterScope";
import { MIXED_VALUE } from "../src/components/workspace/parameter-panel/resolveEffectiveParameters";
import type { WorkingDraft } from "../src/types/workspaceEditor";
import {
  applyDefaultsToAllSegments,
  countCustomizedSegments,
} from "../src/utils/workspaceDocKernel";

function makeWorking(overrides: Partial<WorkingDraft> = {}): WorkingDraft {
  return {
    segments: [
      {
        uid: "u1",
        serverId: "s1",
        text: "第一句。",
        textLanguage: "auto",
        detectedLanguage: "zh",
        inferenceExclusionReason: null,
        audioState: "ready",
        renderAssetId: "a1",
        renderVersion: 1,
        segmentRevision: 1,
        effectiveDurationSamples: 100,
        groupId: null,
        renderProfileId: null,
        voiceBindingId: null,
        bindingOverride: { preset_id: "custom-preset" },
        renderProfileOverride: { speed: 1.4 },
        clearBindingOverride: false,
        clearRenderProfileOverride: false,
        frozenSnapshotStatus: "live",
        lastError: null,
      },
      {
        uid: "u2",
        serverId: "s2",
        text: "第二句。",
        textLanguage: "auto",
        detectedLanguage: "zh",
        inferenceExclusionReason: null,
        audioState: "ready",
        renderAssetId: "a2",
        renderVersion: 1,
        segmentRevision: 1,
        effectiveDurationSamples: 100,
        groupId: null,
        renderProfileId: null,
        voiceBindingId: null,
        bindingOverride: null,
        renderProfileOverride: null,
        clearBindingOverride: false,
        clearRenderProfileOverride: false,
        frozenSnapshotStatus: "live",
        lastError: null,
      },
    ],
    edges: [],
    projectDefaults: {
      renderProfilePatch: { speed: 1.1 },
      voiceBindingPatch: { preset_id: "default-preset" },
      applyDefaultToAll: false,
      defaultPauseDurationSeconds: 0.3,
    },
    ...overrides,
  };
}

describe("上下文感知参数栏 (S5-4)", () => {
  it("未选中段/停顿 → 项目默认配置作用域", () => {
    const ctx = resolveParameterScope({
      selectedSegmentIds: new Set(),
      selectedEdgeId: null,
    });
    expect(ctx.scope).toBe("session");
    expect(ctx.segmentIds).toEqual([]);
    expect(ctx.edgeId).toBeNull();
  });

  it("选中单段 → 段级作用域", () => {
    const ctx = resolveParameterScope({
      selectedSegmentIds: new Set(["s1"]),
      selectedEdgeId: null,
    });
    expect(ctx.scope).toBe("segment");
    expect(ctx.segmentIds).toEqual(["s1"]);
  });

  it("选中多段 → 批量作用域（可表达 mixed）", () => {
    const ctx = resolveParameterScope({
      selectedSegmentIds: new Set(["s1", "s2"]),
      selectedEdgeId: null,
    });
    expect(ctx.scope).toBe("batch");
    expect(ctx.segmentIds.length).toBe(2);
    // 多段不同取值以 MIXED_VALUE 表达
    expect(MIXED_VALUE).toBe("__MIXED__");
  });

  it("选中停顿 → 边作用域优先于段选择", () => {
    const ctx = resolveParameterScope({
      selectedSegmentIds: new Set(["s1"]),
      selectedEdgeId: "pair-key",
    });
    expect(ctx.scope).toBe("edge");
    expect(ctx.edgeId).toBe("pair-key");
    expect(ctx.segmentIds).toEqual([]);
  });
});

describe("应用默认配置到全部段", () => {
  it("统计已有自定义参数的段数，用于覆盖前二次确认", () => {
    expect(countCustomizedSegments(makeWorking())).toBe(1);
  });

  it("应用到全部段会清除逐段 override，并标记 applyDefaultToAll", () => {
    const working = makeWorking();
    const result = applyDefaultsToAllSegments(
      working,
      { kind: "global" },
      null,
    );
    expect(result.changed).toBe(true);
    expect(result.nextWorking.projectDefaults.applyDefaultToAll).toBe(true);
    for (const seg of result.nextWorking.segments) {
      expect(seg.bindingOverride).toBeNull();
      expect(seg.renderProfileOverride).toBeNull();
      expect(seg.clearBindingOverride).toBe(true);
      expect(seg.clearRenderProfileOverride).toBe(true);
    }
    // 原对象不可变
    expect(working.segments[0].bindingOverride).toEqual({ preset_id: "custom-preset" });
  });

  it("无自定义段时仍会写入 applyDefaultToAll 标记", () => {
    const clean = makeWorking({
      segments: makeWorking().segments.map((seg) => ({
        ...seg,
        bindingOverride: null,
        renderProfileOverride: null,
        clearBindingOverride: false,
        clearRenderProfileOverride: false,
      })),
    });
    expect(countCustomizedSegments(clean)).toBe(0);
    const result = applyDefaultsToAllSegments(clean, { kind: "global" }, null);
    expect(result.changed).toBe(true);
    expect(result.nextWorking.projectDefaults.applyDefaultToAll).toBe(true);
    expect(result.historyLabel).toBe("将项目默认配置应用到全部段");
  });

  it("已应用且无 override 时不再产生新的历史步", () => {
    const applied = makeWorking({
      segments: makeWorking().segments.map((seg) => ({
        ...seg,
        bindingOverride: null,
        renderProfileOverride: null,
        clearBindingOverride: true,
        clearRenderProfileOverride: true,
      })),
      projectDefaults: {
        ...makeWorking().projectDefaults,
        applyDefaultToAll: true,
      },
    });
    const result = applyDefaultsToAllSegments(applied, { kind: "global" }, null);
    expect(result.changed).toBe(false);
  });

  it("countCustomizedSegments 结合 baseline 识别已提交的段级覆盖，且每段只计数一次", () => {
    const baseline = {
      stateRevision: 1,
      projectId: "p1",
      workspaceId: "w1",
      documentId: "d1",
      documentVersion: 1,
      headSnapshotId: "snap-1",
      sourceText: "第一句。第二句。",
      defaultRenderProfileId: "prof-session",
      defaultVoiceBindingId: "bind-session",
      defaultPauseDurationSeconds: 0.3,
      orderedServerIds: ["s1", "s2", "s3"],
      segmentsByServerId: {
        s1: {
          serverId: "s1",
          orderKey: 0,
          text: "第一句。",
          textLanguage: "auto",
          detectedLanguage: "zh",
          inferenceExclusionReason: null,
          audioState: "ready",
          renderAssetId: "a1",
          renderVersion: 1,
          segmentRevision: 1,
          effectiveDurationSamples: 100,
          groupId: null,
          renderProfileId: "prof-seg-1",
          voiceBindingId: "bind-seg-1",
          frozenSnapshotStatus: "live",
        },
        s2: {
          serverId: "s2",
          orderKey: 1,
          text: "第二句。",
          textLanguage: "auto",
          detectedLanguage: "zh",
          inferenceExclusionReason: null,
          audioState: "ready",
          renderAssetId: "a2",
          renderVersion: 1,
          segmentRevision: 1,
          effectiveDurationSamples: 100,
          groupId: null,
          renderProfileId: "prof-session",
          voiceBindingId: "bind-session",
          frozenSnapshotStatus: "live",
        },
        s3: {
          serverId: "s3",
          orderKey: 2,
          text: "第三句。",
          textLanguage: "auto",
          detectedLanguage: "zh",
          inferenceExclusionReason: null,
          audioState: "ready",
          renderAssetId: "a3",
          renderVersion: 1,
          segmentRevision: 1,
          effectiveDurationSamples: 100,
          groupId: null,
          renderProfileId: "prof-seg-3",
          voiceBindingId: "bind-session",
          frozenSnapshotStatus: "live",
        },
      },
      edgesByPairKey: {},
      groupsById: {},
      renderProfilesById: {
        "prof-session": { render_profile_id: "prof-session", scope: "session" },
        "prof-seg-1": { render_profile_id: "prof-seg-1", scope: "segment" },
        "prof-seg-3": { render_profile_id: "prof-seg-3", scope: "segment" },
      },
      voiceBindingsById: {
        "bind-session": { voice_binding_id: "bind-session", scope: "session" },
        "bind-seg-1": { voice_binding_id: "bind-seg-1", scope: "segment" },
      },
      backendHistory: {
        can_undo: false,
        can_redo: false,
        undo_label: null,
        redo_label: null,
        cursor: null,
        depth: 0,
      },
      presetResolutionMap: {},
      playbackCoverage: {
        total_segments: 3,
        ready_segments: 3,
        pending_segments: 0,
        failed_segments: 0,
      },
    } as unknown as Parameters<typeof countCustomizedSegments>[1];

    const working = makeWorking({
      segments: [
        {
          ...makeWorking().segments[0],
          uid: "u1",
          serverId: "s1",
          renderProfileId: "prof-seg-1",
          voiceBindingId: "bind-seg-1",
        },
        {
          ...makeWorking().segments[1],
          uid: "u2",
          serverId: "s2",
          renderProfileId: "prof-session",
          voiceBindingId: "bind-session",
          bindingOverride: null,
          renderProfileOverride: null,
        },
        {
          ...makeWorking().segments[1],
          uid: "u3",
          serverId: "s3",
          renderProfileId: "prof-seg-3",
          voiceBindingId: "bind-session",
          bindingOverride: null,
          renderProfileOverride: null,
        },
      ],
    });

    // u1（同时有本地 + 已提交绑定与配置）只计 1 次，u2 继承 session 不计，u3 有已提交段级 profile 计 1 次
    expect(countCustomizedSegments(working, baseline)).toBe(2);

    // 应用全部默认后（clear*Override=true 且局部 patch 清空），不再计数
    const cleared = applyDefaultsToAllSegments(working, { kind: "global" }, null).nextWorking;
    expect(countCustomizedSegments(cleared, baseline)).toBe(0);
  });
});
