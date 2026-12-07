import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SegmentStoreDraftDiff } from "../src/composables/useSegmentStore";

function createStorage() {
  const store = new Map<string, string>();

  return {
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    setItem(key: string, value: string) {
      store.set(key, value);
    },
    removeItem(key: string) {
      store.delete(key);
    },
    clear() {
      store.clear();
    },
  };
}

async function loadPersistenceModule() {
  vi.resetModules();
  return import("../src/composables/useWorkspaceDraftPersistence");
}

function createDraftDiff(
  overrides: Partial<SegmentStoreDraftDiff> = {},
): SegmentStoreDraftDiff {
  return {
    baseDocumentVersion: 3,
    deletedServerIds: [],
    segments: [
      {
        localId: "seg-1",
        serverId: "seg-1",
        text: "正在编辑中的正文",
        textLanguage: "zh",
        syncState: "modified",
        bindingOverride: null,
        renderProfileOverride: null,
        clearBindingOverride: false,
        clearRenderProfileOverride: false,
      },
    ],
    edgePatches: [],
    projectDefaults: {
      renderProfilePatch: {},
      voiceBindingPatch: {},
      applyDefaultToAll: false,
      dirty: false,
      defaultPauseDurationSeconds: 0.3,
    },
    ...overrides,
  };
}

describe("useWorkspaceDraftPersistence", () => {
  const localStorageMock = createStorage();

  beforeEach(() => {
    localStorageMock.clear();
    vi.stubGlobal("window", {
      localStorage: localStorageMock,
    });
  });

  it("能保存并按严格匹配恢复 v4 轻量 diff 草稿快照", async () => {
    const { useWorkspaceDraftPersistence } = await loadPersistenceModule();
    const persistence = useWorkspaceDraftPersistence();
    const draftDiff = createDraftDiff();

    persistence.saveSnapshot({
      schemaVersion: 4,
      documentId: "doc-1",
      documentVersion: 3,
      segmentIds: ["seg-1", "seg-2"],
      mode: "editing",
      draftDiff,
      updatedAt: "2026-12-06T09:00:00.000Z",
    });

    expect(
      persistence.readCompatibleSnapshot({
        documentId: "doc-1",
        documentVersion: 3,
        segmentIds: ["seg-1", "seg-2"],
      }),
    ).toMatchObject({
      schemaVersion: 4,
      mode: "editing",
      draftDiff,
    });
  });

  it("document_version 不一致时拒绝自动恢复", async () => {
    const { useWorkspaceDraftPersistence } = await loadPersistenceModule();
    const persistence = useWorkspaceDraftPersistence();

    persistence.saveSnapshot({
      schemaVersion: 4,
      documentId: "doc-1",
      documentVersion: 3,
      segmentIds: ["seg-1"],
      mode: "preview",
      draftDiff: createDraftDiff(),
      updatedAt: "2026-12-06T09:00:00.000Z",
    });

    expect(
      persistence.readCompatibleSnapshot({
        documentId: "doc-1",
        documentVersion: 4,
        segmentIds: ["seg-1"],
      }),
    ).toBeNull();
  });

  it("旧 schema 快照不再恢复，并会在读取时被清理", async () => {
    const { useWorkspaceDraftPersistence } = await loadPersistenceModule();
    const persistence = useWorkspaceDraftPersistence();

    localStorageMock.setItem(
      "neo-tts-workspace-local-draft::doc-legacy",
      JSON.stringify({
        schemaVersion: 3,
        documentId: "doc-legacy",
        documentVersion: 2,
        segmentIds: ["seg-1"],
        mode: "preview",
        editorDoc: { type: "doc", content: [] },
        updatedAt: "2026-04-08T09:00:00.000Z",
      }),
    );

    expect(persistence.readSnapshot("doc-legacy")).toBeNull();
    expect(
      localStorageMock.getItem("neo-tts-workspace-local-draft::doc-legacy"),
    ).toBeNull();
  });

  it("快照损坏时会自动清理本地缓存", async () => {
    const { useWorkspaceDraftPersistence } = await loadPersistenceModule();
    const persistence = useWorkspaceDraftPersistence();

    localStorageMock.setItem("neo-tts-workspace-local-draft::doc-1", "{bad json");

    expect(persistence.readSnapshot("doc-1")).toBeNull();
    expect(localStorageMock.getItem("neo-tts-workspace-local-draft::doc-1")).toBeNull();
  });

  it("captureEnvelope/restoreEnvelope 统一保存轻量 segmentDiff 与输入草稿", async () => {
    const { useWorkspaceDraftPersistence } = await loadPersistenceModule();
    const persistence = useWorkspaceDraftPersistence();
    const envelope = persistence.captureEnvelope({
      documentId: "doc-1",
      baseSnapshotId: "snap-1",
      inputRevision: 4,
      parameterPatch: { speed: 1.1 },
      stagedOrder: ["seg-2", "seg-1"],
      segmentDiff: createDraftDiff(),
      inputDraft: {
        text: "未应用输入",
        draftRevision: 4,
        source: "manual",
        referenceDraft: { language: "zh" },
      },
    });

    expect(persistence.restoreEnvelope(envelope)).toEqual(envelope);
    expect(persistence.restoreEnvelope({ ...envelope, inputRevision: "bad" })).toBeNull();
  });
});
