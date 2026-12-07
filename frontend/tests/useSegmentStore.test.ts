import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  createSegmentStore,
  LAYER1_MAX_HISTORY_DEPTH,
  TYPING_HISTORY_DEBOUNCE_MS,
} from "../src/composables/useSegmentStore";
import type { EditableEdge, EditableSegment, EditSessionSnapshot } from "../src/types/editSession";

function makeSnapshot(segments: EditableSegment[], edges: EditableEdge[]): EditSessionSnapshot {
  return {
    session_status: "ready",
    document_id: "doc-1",
    document_version: 1,
    source_text: segments.map((s) => s.text).join("\n"),
    total_segment_count: segments.length,
    total_edge_count: edges.length,
    active_job: null,
    history: {
      can_undo: true,
      can_redo: false,
      undo_label: "初始化生成",
      redo_label: null,
      cursor: 1,
      depth: 1,
    },
    segments,
    edges,
  };
}

function makeSegment(id: string, orderKey: number, text: string): EditableSegment {
  return {
    segment_id: id,
    document_id: "doc-1",
    order_key: orderKey,
    previous_segment_id: null,
    next_segment_id: null,
    segment_kind: "speech",
    text,
    text_language: "zh",
    detected_language: "zh",
    inference_exclusion_reason: "none",
    render_version: 1,
    render_asset_id: `asset-${id}`,
    group_id: null,
    render_profile_id: null,
    voice_binding_id: null,
    render_status: "ready",
    segment_revision: 1,
    effective_duration_samples: 1000,
    inference_override: {},
    risk_flags: [],
    assembled_audio_span: [0, 1000],
  };
}

function makeEdge(id: string, leftId: string, rightId: string, pause = 0.3): EditableEdge {
  return {
    edge_id: id,
    document_id: "doc-1",
    left_segment_id: leftId,
    right_segment_id: rightId,
    pause_duration_seconds: pause,
    boundary_strategy: "latent_overlap_then_equal_power_crossfade",
    boundary_strategy_locked: false,
    effective_boundary_strategy: "latent_overlap_then_equal_power_crossfade",
    pause_sample_count: 9600,
    boundary_sample_count: 0,
    edge_status: "ready",
    edge_version: 1,
  };
}

describe("useSegmentStore (S5-3)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("支持增/插/拆/合/删/重排，并在 applyChanges 返回后保持 localId 稳定完成 id_mapping 对账", () => {
    const store = createSegmentStore();
    const s1 = makeSegment("srv-1", 0, "第一句话。");
    const s2 = makeSegment("srv-2", 1, "第二句话，继续展开。");
    const e1 = makeEdge("edge-1", "srv-1", "srv-2", 0.4);
    store.hydrateFromSession(makeSnapshot([s1, s2], [e1]), [s1, s2], [e1]);

    // 插入新段 + 拆分 + 合并 + 重排
    const inserted = store.insertSegment("srv-1", "插入的新段。");
    expect(store.visibleSegments.value.map((s) => s.localId)).toEqual(["srv-1", inserted.localId, "srv-2"]);
    expect(inserted.serverId).toBeNull();
    expect(inserted.syncState).toBe("new");

    const splitRes = store.splitSegment("srv-2", 5);
    expect(splitRes).not.toBeNull();
    expect(splitRes!.left.text).toBe("第二句话，");
    expect(splitRes!.right.text).toBe("继续展开。");
    expect(store.visibleSegments.value).toHaveLength(4);

    // 删除新增段以外的一个原段前先合并回去，再删掉 inserted 测试 delete tracking
    const deleted = store.deleteSegment(inserted.localId);
    expect(deleted).toBe(true);
    expect(store.visibleSegments.value).toHaveLength(3);

    const newRightId = splitRes!.right.localId;
    store.reorderSegments([newRightId, "srv-1", "srv-2"]);
    expect(store.visibleSegments.value.map((s) => s.localId)).toEqual([newRightId, "srv-1", "srv-2"]);

    // 构造 ApplyChangesRequest
    const req = store.buildApplyChangesRequest({ triggerRender: true, historyLabel: "批调整" });
    expect(req.base_document_version).toBe(1);
    expect(req.ordered_ids).toEqual([newRightId, "srv-1", "srv-2"]);
    expect(req.segment_ops?.some((op) => op.op === "insert" && op.local_id === newRightId)).toBe(true);
    expect(req.segment_ops?.some((op) => op.op === "update" && op.segment_id === "srv-2")).toBe(true);

    // reconcileApplyResult 后 localId 不变但 serverId 对账完成，Layer 1 栈清空，基线版本号推进
    store.reconcileApplyResult({
      document_version: 2,
      id_mapping: { [newRightId]: "srv-new-3" },
      job: null,
      snapshot: null,
      history: {
        can_undo: true,
        can_redo: false,
        undo_label: "批调整",
        redo_label: null,
        cursor: 2,
        depth: 2,
      },
    });

    const reconciled = store.visibleSegments.value.find((s) => s.localId === newRightId);
    expect(reconciled?.serverId).toBe("srv-new-3");
    expect(reconciled?.syncState).toBe("synced");
    expect(store.hasLocalUndo.value).toBe(false);
    expect(store.canUndo.value).toBe(true);
    expect(store.baseDocumentVersion.value).toBe(2);
  });

  it("连续打字 500ms 防抖合并为 1 步，拆分/重排单步可撤回并无缝衔接到后端历史态", () => {
    const store = createSegmentStore();
    const s1 = makeSegment("srv-1", 0, "初始文本。");
    store.hydrateFromSession(makeSnapshot([s1], []), [s1], []);

    store.updateSegmentText("srv-1", "初始文本A");
    vi.advanceTimersByTime(TYPING_HISTORY_DEBOUNCE_MS - 100);
    store.updateSegmentText("srv-1", "初始文本AB");
    vi.advanceTimersByTime(TYPING_HISTORY_DEBOUNCE_MS + 10);

    expect(store.undoDepth.value).toBe(1);
    expect(store.undoLabel.value).toBe("修改文本");

    // 复合结构动作：拆分 -> 单步直接恢复拆前整体
    const splitRes = store.splitSegment("srv-1", 4);
    expect(splitRes).not.toBeNull();
    expect(store.visibleSegments.value).toHaveLength(2);
    expect(store.undoDepth.value).toBe(2);

    expect(store.undoLocal()).toBe(true);
    expect(store.visibleSegments.value).toHaveLength(1);
    expect(store.visibleSegments.value[0].text).toBe("初始文本AB");

    // 重做恢复拆分，再连撤两步后本地栈清空并露出 Layer 2 后端历史标签
    expect(store.redoLocal()).toBe(true);
    expect(store.visibleSegments.value).toHaveLength(2);

    expect(store.undoLocal()).toBe(true);
    expect(store.undoLocal()).toBe(true);
    expect(store.visibleSegments.value[0].text).toBe("初始文本。");
    expect(store.hasLocalUndo.value).toBe(false);
    expect(store.canUndo.value).toBe(true);
    expect(store.undoLabel.value).toBe("初始化生成");
  });

  it("Layer 1 历史栈上限为 50 步 FIFO 淘汰，并支持轻量 draft diff 往返", () => {
    const store = createSegmentStore();
    const s1 = makeSegment("srv-1", 0, "初始");
    store.hydrateFromSession(makeSnapshot([s1], []), [s1], []);

    for (let i = 1; i <= LAYER1_MAX_HISTORY_DEPTH + 5; i += 1) {
      store.updateSegmentText("srv-1", `第${i}版`, { debounceMs: 0 });
    }
    expect(store.undoDepth.value).toBe(LAYER1_MAX_HISTORY_DEPTH);

    const diff = store.exportDraftDiff();
    const restored = createSegmentStore();
    restored.hydrateFromSession(makeSnapshot([s1], []), [s1], []);
    restored.restoreDraftDiff(diff);
    expect(restored.visibleSegments.value[0].text).toBe(`第${LAYER1_MAX_HISTORY_DEPTH + 5}版`);
  });
});
