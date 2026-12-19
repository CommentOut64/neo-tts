import { describe, expect, it } from "vitest";
import type { EditorStateResponse } from "../src/types/editSession";
import {
  applyWorkspaceDraftDiff,
  buildApplyChangesRequest,
  completeSegmentTerminalPunctuation,
  deleteSegments,
  deriveEditorDiff,
  edgePairKey,
  exportWorkspaceDraftDiff,
  findEligibleAutoSyncEdge,
  hydrateFromEditorState,
  insertSegmentAfter,
  isTerminalOnlyDeletion,
  mergeWithNextSegment,
  normalizeLegacyEnvelopeToWorking,
  patchEdge,
  patchProjectDefaults,
  patchSegmentsConfig,
  pushHistoryCheckpoint,
  reconcileWorkingPresetsWithCatalog,
  redoLocalHistory,
  reorderSegments,
  splitSegmentAt,
  undoLocalHistory,
  updateSegmentText,
} from "../src/utils/workspaceDocKernel";
import { LAYER1_MAX_HISTORY_DEPTH } from "../src/types/workspaceEditor";

function createEditorStateFixture(overrides: Partial<EditorStateResponse> = {}): EditorStateResponse {
  return {
    state_revision: 1,
    project_id: "proj-1",
    workspace_id: "ws-1",
    session_status: "ready",
    document_id: "doc-1",
    document_version: 2,
    head_snapshot_id: "snap-2",
    snapshot: {
      session_status: "ready",
      document_id: "doc-1",
      document_version: 2,
      source_text: "第一句。第二句。第三句。",
      default_render_profile_id: "prof-session",
      default_voice_binding_id: "bind-session",
      total_segment_count: 3,
      active_job: null,
      segments: [],
      preset_resolution_map: {},
    } as unknown as EditorStateResponse["snapshot"],
    segments: [
      {
        segment_id: "seg-1",
        document_id: "doc-1",
        order_key: 1,
        previous_segment_id: null,
        next_segment_id: "seg-2",
        segment_kind: "speech",
        stem: "第一句",
        terminal_raw: "。",
        terminal_source: "original",
        text_language: "zh",
        render_version: 1,
        render_asset_id: "asset-1",
        group_id: null,
        render_profile_id: "prof-session",
        voice_binding_id: "bind-session",
        render_status: "ready",
        segment_revision: 1,
        effective_duration_samples: 1000,
        inference_override: {},
        risk_flags: [],
        assembled_audio_span: [0, 1000],
      },
      {
        segment_id: "seg-2",
        document_id: "doc-1",
        order_key: 2,
        previous_segment_id: "seg-1",
        next_segment_id: "seg-3",
        segment_kind: "speech",
        stem: "第二句",
        terminal_raw: "。",
        terminal_source: "original",
        text_language: "zh",
        render_version: 1,
        render_asset_id: "asset-2",
        group_id: null,
        render_profile_id: "prof-session",
        voice_binding_id: "bind-session",
        render_status: "ready",
        segment_revision: 1,
        effective_duration_samples: 1000,
        inference_override: {},
        risk_flags: [],
        assembled_audio_span: [1000, 2000],
      },
      {
        segment_id: "seg-3",
        document_id: "doc-1",
        order_key: 3,
        previous_segment_id: "seg-2",
        next_segment_id: null,
        segment_kind: "speech",
        stem: "第三句",
        terminal_raw: "。",
        terminal_source: "original",
        text_language: "zh",
        render_version: 1,
        render_asset_id: "asset-3",
        group_id: null,
        render_profile_id: "prof-session",
        voice_binding_id: "bind-session",
        render_status: "ready",
        segment_revision: 1,
        effective_duration_samples: 1000,
        inference_override: {},
        risk_flags: [],
        assembled_audio_span: [2000, 3000],
      },
    ] as unknown as EditorStateResponse["segments"],
    edges: [
      {
        edge_id: "edge-1-2",
        document_id: "doc-1",
        left_segment_id: "seg-1",
        right_segment_id: "seg-2",
        pause_duration_seconds: 0.3,
        boundary_strategy: "crossfade",
        boundary_strategy_locked: false,
        effective_boundary_strategy: "crossfade",
        pause_sample_count: 7200,
        boundary_sample_count: 100,
        edge_status: "ready",
        edge_version: 1,
      },
      {
        edge_id: "edge-2-3",
        document_id: "doc-1",
        left_segment_id: "seg-2",
        right_segment_id: "seg-3",
        pause_duration_seconds: 0.3,
        boundary_strategy: "crossfade",
        boundary_strategy_locked: false,
        effective_boundary_strategy: "crossfade",
        pause_sample_count: 7200,
        boundary_sample_count: 100,
        edge_status: "ready",
        edge_version: 1,
      },
    ] as unknown as EditorStateResponse["edges"],
    groups: [],
    render_profiles: [
      {
        render_profile_id: "prof-session",
        scope: "session",
        name: "default",
        speed: 1.0,
        top_k: 15,
        top_p: 1.0,
        temperature: 1.0,
        noise_scale: 0.35,
        reference_audio_path: null,
        reference_text: null,
        reference_language: null,
        extra_overrides: {},
      },
    ] as unknown as EditorStateResponse["render_profiles"],
    voice_bindings: [
      {
        voice_binding_id: "bind-session",
        scope: "session",
        voice_id: "demo",
        model_key: "demo",
        sovits_path: null,
        gpt_path: null,
        speaker_meta: {},
      },
    ] as unknown as EditorStateResponse["voice_bindings"],
    timeline: null,
    history: {
      can_undo: false,
      can_redo: false,
      undo_label: null,
      redo_label: null,
      cursor: null,
      depth: 0,
    },
    active_job: null,
    checkpoint: null,
    checkpoint_working_snapshot: null,
    playback_coverage: "complete",
    ...overrides,
  };
}

describe("workspaceDocKernel", () => {
  it("同文档水合保留 uid，并支持通过精确 id_mapping 保留新插入段 uid（重复文本不猜配）", () => {
    const state1 = createEditorStateFixture();
    const doc1 = hydrateFromEditorState(state1);
    const inserted = insertSegmentAfter(doc1.baseline, doc1.working, { kind: "global" }, "seg-1", "第一句。");
    expect(inserted.createdUid).toBeTruthy();

    const state2 = createEditorStateFixture({
      document_version: 3,
      segments: [
        state1.segments[0],
        { ...state1.segments[0], segment_id: "seg-new-server", order_key: 2 },
        { ...state1.segments[1], order_key: 3 },
        { ...state1.segments[2], order_key: 4 },
      ],
    });

    const doc2 = hydrateFromEditorState(
      state2,
      { ...doc1, working: inserted.nextWorking },
      { [inserted.createdUid]: "seg-new-server" },
    );

    expect(doc2.working.segments[1].serverId).toBe("seg-new-server");
    expect(doc2.working.segments[1].uid).toBe(inserted.createdUid);
    expect(doc2.working.segments[0].uid).toBe("seg-1");
  });

  it("文本/增删/拆合/重排不修改原输入，至少保留一段，且精确区分 hasPendingTextChanges 与 orderDirty", () => {
    const doc = hydrateFromEditorState(createEditorStateFixture());
    const originalText = doc.working.segments[0].text;

    // 1. 纯重排：orderDirty=true，hasPendingTextChanges=false
    const reordered = reorderSegments(doc.baseline, doc.working, { kind: "global" }, null, [
      "seg-2",
      "seg-1",
      "seg-3",
    ]);
    expect(reordered.changed).toBe(true);
    const reorderDiff = deriveEditorDiff(doc.baseline, reordered.nextWorking);
    expect(reorderDiff.orderDirty).toBe(true);
    expect(reorderDiff.hasPendingTextChanges).toBe(false);
    expect(reorderDiff.hasPendingChanges).toBe(true);

    // 2. 拆合与删段：至少保留一段
    const split = splitSegmentAt(doc.baseline, doc.working, { kind: "global" }, "seg-1", 2);
    expect(split.changed).toBe(true);
    expect(split.nextWorking.segments).toHaveLength(4);
    expect(doc.working.segments[0].text).toBe(originalText); // 输入不可变

    const merged = mergeWithNextSegment(doc.baseline, split.nextWorking, split.nextSelection, "seg-1");
    expect(merged.changed).toBe(true);
    expect(merged.nextWorking.segments).toHaveLength(3);
    expect(merged.nextWorking.segments[0].text).toBe("第一句。");

    const delAll = deleteSegments(doc.baseline, doc.working, { kind: "global" }, null, [
      "seg-1",
      "seg-2",
      "seg-3",
    ]);
    expect(delAll.changed).toBe(false); // 至少保留一段
  });

  it("段参数与默认参数改回有效基线值后自动消脏", () => {
    const doc = hydrateFromEditorState(createEditorStateFixture());

    const patched = patchSegmentsConfig(
      doc.baseline,
      doc.working,
      { kind: "global" },
      null,
      ["seg-1"],
      { renderProfilePatch: { speed: 1.25 } },
    );
    expect(deriveEditorDiff(doc.baseline, patched.nextWorking).hasPendingParamChanges).toBe(true);
    expect(deriveEditorDiff(doc.baseline, patched.nextWorking).pendingRenderCount).toBe(1);

    const reverted = patchSegmentsConfig(
      doc.baseline,
      patched.nextWorking,
      { kind: "global" },
      null,
      ["seg-1"],
      { renderProfilePatch: { speed: 1.0 } },
    );
    const diff = deriveEditorDiff(doc.baseline, reverted.nextWorking);
    expect(diff.hasPendingParamChanges).toBe(false);
    expect(diff.hasPendingChanges).toBe(false);
    expect(diff.pendingRenderCount).toBe(0);

    // 默认参数改回也自动消脏
    const defPatched = patchProjectDefaults(doc.baseline, doc.working, { kind: "global" }, null, {
      renderProfilePatch: { temperature: 0.7 },
    });
    expect(deriveEditorDiff(doc.baseline, defPatched.nextWorking).hasPendingDefaultChanges).toBe(true);
    expect(deriveEditorDiff(doc.baseline, defPatched.nextWorking).pendingRenderCount).toBe(3);

    const defReverted = patchProjectDefaults(doc.baseline, defPatched.nextWorking, { kind: "global" }, null, {
      renderProfilePatch: { temperature: 1.0 },
    });
    expect(deriveEditorDiff(doc.baseline, defReverted.nextWorking).hasPendingDefaultChanges).toBe(false);
  });

  it("停顿自动同步严格遵守 5 条准入：删 B 后调 A->C 或双脏边均不触发独立边同步", () => {
    const doc = hydrateFromEditorState(createEditorStateFixture());

    // 正常单脏边：允许
    const singleEdge = patchEdge(
      doc.working,
      { kind: "global" },
      null,
      edgePairKey("seg-1", "seg-2"),
      { pauseDurationSeconds: 0.8 },
    );
    const singleDiff = deriveEditorDiff(doc.baseline, singleEdge.nextWorking);
    expect(findEligibleAutoSyncEdge(doc.baseline, singleEdge.nextWorking, singleDiff)).not.toBeNull();

    // 双脏边：拒绝
    const doubleEdge = patchEdge(
      singleEdge.nextWorking,
      { kind: "global" },
      null,
      edgePairKey("seg-2", "seg-3"),
      { pauseDurationSeconds: 0.9 },
    );
    const doubleDiff = deriveEditorDiff(doc.baseline, doubleEdge.nextWorking);
    expect(findEligibleAutoSyncEdge(doc.baseline, doubleEdge.nextWorking, doubleDiff)).toBeNull();

    // 删 B 后调 A->C：拒绝（存在删除且 A->C 不在 baseline）
    const deletedB = deleteSegments(doc.baseline, doc.working, { kind: "global" }, null, ["seg-2"]);
    const acEdge = patchEdge(
      deletedB.nextWorking,
      deletedB.nextSelection,
      null,
      edgePairKey("seg-1", "seg-3"),
      { pauseDurationSeconds: 0.6 },
    );
    const acDiff = deriveEditorDiff(doc.baseline, acEdge.nextWorking);
    expect(findEligibleAutoSyncEdge(doc.baseline, acEdge.nextWorking, acDiff)).toBeNull();
  });

  it("Layer 1 历史上限 50 步且 undo/redo 完整可逆", () => {
    let doc = hydrateFromEditorState(createEditorStateFixture());
    for (let i = 1; i <= LAYER1_MAX_HISTORY_DEPTH + 10; i += 1) {
      const before = doc.working;
      const res = updateSegmentText(doc.working, { kind: "global" }, null, "seg-1", `文本-${i}`);
      doc = pushHistoryCheckpoint(doc, before, res.nextWorking, `步-${i}`);
    }
    expect(doc.undoStack).toHaveLength(LAYER1_MAX_HISTORY_DEPTH);
    expect(doc.working.segments[0].text).toBe(`文本-${LAYER1_MAX_HISTORY_DEPTH + 10}`);

    const undone = undoLocalHistory(doc)!;
    expect(undone.working.segments[0].text).toBe(`文本-${LAYER1_MAX_HISTORY_DEPTH + 9}`);
    expect(undone.redoStack).toHaveLength(1);

    const redone = redoLocalHistory(undone)!;
    expect(redone.working.segments[0].text).toBe(`文本-${LAYER1_MAX_HISTORY_DEPTH + 10}`);
  });

  it("ApplyChangesRequest 生成与 v4/v2 草稿往返一致，并支持旧 Envelope 一次性归一", () => {
    const doc = hydrateFromEditorState(createEditorStateFixture());
    const ins = insertSegmentAfter(doc.baseline, doc.working, { kind: "global" }, "seg-1", "新增段。");
    const del = deleteSegments(doc.baseline, ins.nextWorking, ins.nextSelection, null, ["seg-3"]);
    const diff = deriveEditorDiff(doc.baseline, del.nextWorking);

    const req = buildApplyChangesRequest(doc.baseline!, del.nextWorking, diff);
    expect(req.document_id).toBe("doc-1");
    expect(req.base_document_version).toBe(2);
    expect(req.segment_ops.some((op) => op.op === "delete" && op.segment_id === "seg-3")).toBe(true);
    expect(req.segment_ops.some((op) => op.op === "insert" && op.local_id === ins.createdUid)).toBe(true);

    const exported = exportWorkspaceDraftDiff(doc.baseline!, del.nextWorking, diff);
    const restored = applyWorkspaceDraftDiff(doc.baseline!, exported)!;
    expect(restored.segments.map((s) => s.text)).toEqual(del.nextWorking.segments.map((s) => s.text));

    // 旧 Envelope 一次性归一
    const legacy = normalizeLegacyEnvelopeToWorking(
      doc.baseline!,
      doc.working,
      { speed: 1.2 },
      ["seg-3", "seg-1", "seg-2"],
    );
    expect(legacy.segments.map((s) => s.serverId)).toEqual(["seg-3", "seg-1", "seg-2"]);
    expect(legacy.projectDefaults.renderProfilePatch.speed).toBe(1.2);
  });

  it("仅删掉句末终结标点时保持静默（非待重推理），并支持退出编辑态自动补全标点", () => {
    const doc = hydrateFromEditorState(createEditorStateFixture());
    expect(isTerminalOnlyDeletion("第一句", "第一句。")).toBe(true);
    expect(isTerminalOnlyDeletion("修改后的", "第一句。")).toBe(false);

    // 仅删掉句号：deriveEditorDiff 保持静默
    const stripped = updateSegmentText(doc.working, { kind: "global" }, null, "seg-1", "第一句");
    const silentDiff = deriveEditorDiff(doc.baseline, stripped.nextWorking);
    expect(silentDiff.hasPendingTextChanges).toBe(false);
    expect(silentDiff.hasPendingChanges).toBe(false);
    expect(silentDiff.syncStateByUid["seg-1"]).toBe("synced");

    // 正文未改时恢复基线标点（含保留问号等非默认句号）；正文改动时按语种补 `.` 或 `。`
    expect(
      completeSegmentTerminalPunctuation(
        { text: "第一句", textLanguage: "zh", detectedLanguage: "zh" },
        { text: "第一句？" },
      ),
    ).toBe("第一句？");
    expect(
      completeSegmentTerminalPunctuation(
        { text: "改动内容", textLanguage: "zh", detectedLanguage: "zh" },
        { text: "第一句。" },
      ),
    ).toBe("改动内容。");
    expect(
      completeSegmentTerminalPunctuation(
        { text: "Hello world", textLanguage: "en", detectedLanguage: "en" },
        null,
      ),
    ).toBe("Hello world.");
  });

  it("目录树变更后自动对账清理未推理旧预设草稿，并保护已就绪旧预设段且修正待推理段", () => {
    const baseState = createEditorStateFixture();
    baseState.voice_bindings = [
      {
        voice_binding_id: "bind-session",
        scope: "session",
        voice_id: "m1",
        model_key: "m1",
        model_id: "m1",
        model_revision: "rev-m1",
        preset_id: "m1:default",
        preset_revision: "pr-default",
        sovits_path: null,
        gpt_path: null,
        speaker_meta: {},
      },
    ];
    const doc = hydrateFromEditorState(baseState);

    // 场景 1（旧预设未推理）：全局与段 1 选中 old-preset 但未推理，随后 old-preset 被删除
    const patchedDefault = patchProjectDefaults(doc.baseline, doc.working, { kind: "global" }, null, {
      voiceBindingPatch: {
        model_id: "m1",
        model_revision: "rev-m1",
        preset_id: "old-preset",
        preset_revision: "pr-old",
      },
    });
    const patchedSeg1 = patchSegmentsConfig(
      doc.baseline,
      patchedDefault.nextWorking,
      { kind: "global" },
      null,
      ["seg-1"],
      {
        voiceBindingPatch: {
          model_id: "m1",
          model_revision: "rev-m1",
          preset_id: "old-preset",
          preset_revision: "pr-old",
        },
      },
    );
    const catalogAfterDelete = [
      {
        model: {
          model_id: "m1",
          model_revision: "rev-m1",
          version_status: "supported",
          gpt_path_hint: "g.ckpt",
          sovits_path_hint: "s.pth",
          gpt_content_sha256: "g",
          sovits_content_sha256: "s",
          source: "managed",
          capabilities: [],
        },
        presets: [
          {
            preset_id: "m1:default",
            preset_revision: "pr-default",
            metadata_revision: 1,
            model_id: "m1",
            model_revision: "rev-m1",
            source: "managed",
            is_default: true,
            name: "默认",
            speaker_reference_audio_path: "a.wav",
            speaker_reference_audio_sha256: "sha",
            speaker_reference_text: "默认",
            speaker_reference_language: "zh",
            defaults: {},
            status: "ready",
            speaker_audio_url: "/audio",
          },
        ],
      },
    ];
    const reconciled = reconcileWorkingPresetsWithCatalog(
      doc.baseline,
      patchedSeg1.nextWorking,
      catalogAfterDelete as never,
    );
    expect(reconciled.changed).toBe(true);
    expect(reconciled.nextWorking.projectDefaults.voiceBindingPatch).toEqual({});
    expect(reconciled.nextWorking.segments[0].bindingOverride).toBeNull();
    expect(deriveEditorDiff(doc.baseline, reconciled.nextWorking).hasPendingChanges).toBe(false);

    // 场景 2（旧预设已推理）：基线就是 old-preset，段 1 已就绪，新增待推理段 seg-new 继承 old-preset
    const renderedOldState = createEditorStateFixture();
    renderedOldState.voice_bindings = [
      {
        voice_binding_id: "bind-session",
        scope: "session",
        voice_id: "m1",
        model_key: "m1",
        model_id: "m1",
        model_revision: "rev-m1",
        preset_id: "old-preset",
        preset_revision: "pr-old",
        sovits_path: null,
        gpt_path: null,
        speaker_meta: {},
      },
    ];
    const docOld = hydrateFromEditorState(renderedOldState);
    const inserted = insertSegmentAfter(docOld.baseline, docOld.working, { kind: "global" }, "seg-3", "新句。");
    const reconciledOld = reconcileWorkingPresetsWithCatalog(
      docOld.baseline,
      inserted.nextWorking,
      catalogAfterDelete as never,
    );
    expect(reconciledOld.changed).toBe(true);
    // 已就绪旧段保持原状不被污染
    expect(reconciledOld.nextWorking.segments[0].bindingOverride).toBeNull();
    // 新增待推理段回落到 m1:default
    expect(reconciledOld.nextWorking.segments[3].bindingOverride?.preset_id).toBe("m1:default");
  });

  it("同模型切换预设时保留完整的 model_id/model_revision 与 preset_id/preset_revision 身份锁", () => {
    const state = createEditorStateFixture();
    state.voice_bindings = [
      {
        voice_binding_id: "bind-session",
        scope: "session",
        voice_id: "m1",
        model_key: "m1",
        model_id: "m1",
        model_revision: "rev-m1",
        preset_id: "old-preset",
        preset_revision: "pr-old",
        sovits_path: null,
        gpt_path: null,
        speaker_meta: {},
      },
    ];
    const doc = hydrateFromEditorState(state);

    // 全局同模型切换预设
    const globalSwitch = patchProjectDefaults(doc.baseline, doc.working, { kind: "global" }, null, {
      voiceBindingPatch: {
        model_id: "m1",
        model_revision: "rev-m1",
        preset_id: "new-preset",
        preset_revision: "pr-new",
        voice_id: "m1",
        model_key: "m1",
      },
    });
    expect(globalSwitch.nextWorking.projectDefaults.voiceBindingPatch).toEqual({
      model_id: "m1",
      model_revision: "rev-m1",
      preset_id: "new-preset",
      preset_revision: "pr-new",
    });

    const req = buildApplyChangesRequest(
      doc.baseline!,
      globalSwitch.nextWorking,
      deriveEditorDiff(doc.baseline, globalSwitch.nextWorking),
    );
    expect(req.default_config_patch?.voice_binding).toEqual({
      model_id: "m1",
      model_revision: "rev-m1",
      preset_id: "new-preset",
      preset_revision: "pr-new",
    });

    // 段级同模型切换预设
    const segSwitch = patchSegmentsConfig(doc.baseline, doc.working, { kind: "global" }, null, ["seg-1"], {
      voiceBindingPatch: {
        model_id: "m1",
        model_revision: "rev-m1",
        preset_id: "new-preset",
        preset_revision: "pr-new",
      },
    });
    const segReq = buildApplyChangesRequest(
      doc.baseline!,
      segSwitch.nextWorking,
      deriveEditorDiff(doc.baseline, segSwitch.nextWorking),
    );
    expect(segReq.segment_ops[0]?.binding).toEqual({
      model_id: "m1",
      model_revision: "rev-m1",
      preset_id: "new-preset",
      preset_revision: "pr-new",
    });

    // 切回基线预设仍能完全消脏
    const reverted = patchProjectDefaults(doc.baseline, globalSwitch.nextWorking, { kind: "global" }, null, {
      voiceBindingPatch: {
        model_id: "m1",
        model_revision: "rev-m1",
        preset_id: "old-preset",
        preset_revision: "pr-old",
      },
    });
    expect(reverted.nextWorking.projectDefaults.voiceBindingPatch).toEqual({});
    expect(deriveEditorDiff(doc.baseline, reverted.nextWorking).hasPendingChanges).toBe(false);
  });
});
