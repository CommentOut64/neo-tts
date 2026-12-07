import type { SegmentStoreDraftDiff } from "@/composables/useSegmentStore";

export const WORKSPACE_DRAFT_SCHEMA_VERSION = 4 as const;
export const WORKSPACE_DRAFT_ENVELOPE_SCHEMA_VERSION = 2 as const;
export const WORKSPACE_DRAFT_STORAGE_PREFIX = "neo-tts-workspace-local-draft::";
export const WORKSPACE_DRAFT_INDEX_KEY = "neo-tts-workspace-local-draft-index";

export type WorkspaceDraftMode = "editing" | "preview";

export interface WorkspaceDraftSnapshot {
  schemaVersion: typeof WORKSPACE_DRAFT_SCHEMA_VERSION;
  documentId: string;
  documentVersion: number;
  segmentIds: string[];
  mode: WorkspaceDraftMode;
  draftDiff: SegmentStoreDraftDiff;
  updatedAt: string;
}

export interface WorkspaceDraftCompatibilityInput {
  documentId: string;
  documentVersion: number;
  segmentIds: string[];
}

export interface WorkspaceDraftEnvelope {
  schemaVersion: typeof WORKSPACE_DRAFT_ENVELOPE_SCHEMA_VERSION;
  documentId: string;
  baseSnapshotId: string | null;
  inputRevision: number;
  parameterPatch: Record<string, unknown>;
  stagedOrder: string[] | null;
  segmentDiff: SegmentStoreDraftDiff | null;
  inputDraft: {
    text: string;
    draftRevision: number;
    source: string;
    referenceDraft: Record<string, unknown> | null;
  };
  updatedAt: string;
}

function isRecord(raw: unknown): raw is Record<string, unknown> {
  return raw !== null && typeof raw === "object" && !Array.isArray(raw);
}

function normalizeDraftDiff(raw: unknown): SegmentStoreDraftDiff | null {
  if (!isRecord(raw)) {
    return null;
  }
  if (
    typeof raw.baseDocumentVersion !== "number" ||
    !Array.isArray(raw.deletedServerIds) ||
    !Array.isArray(raw.segments) ||
    !Array.isArray(raw.edgePatches) ||
    !isRecord(raw.projectDefaults)
  ) {
    return null;
  }
  return {
    baseDocumentVersion: raw.baseDocumentVersion,
    deletedServerIds: raw.deletedServerIds.filter((id): id is string => typeof id === "string"),
    segments: raw.segments as SegmentStoreDraftDiff["segments"],
    edgePatches: raw.edgePatches as SegmentStoreDraftDiff["edgePatches"],
    projectDefaults: raw.projectDefaults as unknown as SegmentStoreDraftDiff["projectDefaults"],
  };
}

function normalizeSourceMode(raw: unknown): WorkspaceDraftMode | null {
  if (raw === "editing" || raw === "preview") {
    return raw;
  }
  return null;
}

export function buildWorkspaceDraftStorageKey(documentId: string): string {
  return `${WORKSPACE_DRAFT_STORAGE_PREFIX}${documentId}`;
}

export function normalizeWorkspaceDraftSnapshot(
  raw: unknown,
): WorkspaceDraftSnapshot | null {
  if (!isRecord(raw) || raw.schemaVersion !== WORKSPACE_DRAFT_SCHEMA_VERSION) {
    return null;
  }
  if (typeof raw.documentId !== "string" || raw.documentId.length === 0) {
    return null;
  }
  if (typeof raw.documentVersion !== "number" || !Number.isFinite(raw.documentVersion)) {
    return null;
  }
  if (!Array.isArray(raw.segmentIds) || !raw.segmentIds.every((id) => typeof id === "string")) {
    return null;
  }

  const mode = normalizeSourceMode(raw.mode);
  const draftDiff = normalizeDraftDiff(raw.draftDiff);
  if (mode === null || draftDiff === null || typeof raw.updatedAt !== "string") {
    return null;
  }

  return {
    schemaVersion: WORKSPACE_DRAFT_SCHEMA_VERSION,
    documentId: raw.documentId,
    documentVersion: raw.documentVersion,
    segmentIds: [...raw.segmentIds],
    mode,
    draftDiff,
    updatedAt: raw.updatedAt,
  };
}

export function isWorkspaceDraftCompatible(
  snapshot: WorkspaceDraftSnapshot,
  input: WorkspaceDraftCompatibilityInput,
): boolean {
  if (snapshot.documentId !== input.documentId) {
    return false;
  }
  if (snapshot.documentVersion !== input.documentVersion) {
    return false;
  }
  if (snapshot.segmentIds.length !== input.segmentIds.length) {
    return false;
  }
  return snapshot.segmentIds.every(
    (segmentId, index) => segmentId === input.segmentIds[index],
  );
}

export function normalizeWorkspaceDraftEnvelope(raw: unknown): WorkspaceDraftEnvelope | null {
  if (!isRecord(raw) || raw.schemaVersion !== WORKSPACE_DRAFT_ENVELOPE_SCHEMA_VERSION) {
    return null;
  }
  if (typeof raw.documentId !== "string" || raw.documentId.length === 0) {
    return null;
  }
  if (typeof raw.baseSnapshotId !== "string" && raw.baseSnapshotId !== null) {
    return null;
  }
  if (typeof raw.inputRevision !== "number" || !Number.isFinite(raw.inputRevision)) {
    return null;
  }
  if (!isRecord(raw.parameterPatch)) {
    return null;
  }
  if (
    raw.stagedOrder !== null &&
    (!Array.isArray(raw.stagedOrder) || !raw.stagedOrder.every((item) => typeof item === "string"))
  ) {
    return null;
  }
  const segmentDiff = raw.segmentDiff === null || raw.segmentDiff === undefined
    ? null
    : normalizeDraftDiff(raw.segmentDiff);
  if (raw.segmentDiff !== null && raw.segmentDiff !== undefined && segmentDiff === null) {
    return null;
  }
  if (!isRecord(raw.inputDraft)) {
    return null;
  }
  const inputDraft = raw.inputDraft;
  if (
    typeof inputDraft.text !== "string" ||
    typeof inputDraft.draftRevision !== "number" ||
    !Number.isFinite(inputDraft.draftRevision) ||
    typeof inputDraft.source !== "string" ||
    (inputDraft.referenceDraft !== null && !isRecord(inputDraft.referenceDraft)) ||
    typeof raw.updatedAt !== "string"
  ) {
    return null;
  }

  return {
    schemaVersion: WORKSPACE_DRAFT_ENVELOPE_SCHEMA_VERSION,
    documentId: raw.documentId,
    baseSnapshotId: raw.baseSnapshotId,
    inputRevision: raw.inputRevision,
    parameterPatch: { ...raw.parameterPatch },
    stagedOrder: raw.stagedOrder === null ? null : [...raw.stagedOrder],
    segmentDiff,
    inputDraft: {
      text: inputDraft.text,
      draftRevision: inputDraft.draftRevision,
      source: inputDraft.source,
      referenceDraft: inputDraft.referenceDraft ? { ...inputDraft.referenceDraft } : null,
    },
    updatedAt: raw.updatedAt,
  };
}
