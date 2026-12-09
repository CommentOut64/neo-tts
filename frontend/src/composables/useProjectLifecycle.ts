import { computed, ref } from "vue";
import {
  closeProject,
  createProject,
  getProjectState,
  importLegacyProject,
  openProject,
  renameProject,
  saveProject,
  saveProjectAs,
  type FencedProjectOperationMeta,
} from "@/api/projects";
import { ApiRequestError } from "@/api/requestSupport";
import type {
  ProjectActionResponse,
  ProjectCapability,
  ProjectCaptureToken,
  ProjectError,
  ProjectPayload,
} from "@/types/projects";

export type ProjectLifecycleState =
  | "uninitialized"
  | "idle"
  | "dirty"
  | "saving"
  | "opening"
  | "degraded_readonly"
  | "error";

type CaptureSource = () => ProjectPayload | Promise<ProjectPayload>;
type RestoreHandler = (project: Record<string, unknown> | undefined) => void | Promise<void>;

const DEFAULT_CAPABILITY: ProjectCapability = {
  play: true,
  export: true,
  edit: true,
  render: true,
  boundary: true,
};

const activeProjectId = ref<string | null>(null);
const activeCapability = ref<ProjectCapability>({ ...DEFAULT_CAPABILITY });
const activeModelResolutionStatus = ref<string>("exact");
const activeLifecycleState = ref<ProjectLifecycleState>("uninitialized");
const activeLastSaveStale = ref(false);
const activeModelDiagnostics = ref<Record<string, unknown> | null>(null);

export function useProjectCapability() {
  return {
    capability: computed(() => activeCapability.value),
    readOnly: computed(() => !activeCapability.value.edit),
    canPlay: computed(() => activeCapability.value.play),
    canExport: computed(() => activeCapability.value.export),
    canEdit: computed(() => activeCapability.value.edit),
    canRender: computed(() => activeCapability.value.render),
    canBoundary: computed(() => activeCapability.value.boundary),
    modelResolutionStatus: computed(() => activeModelResolutionStatus.value),
    lifecycleState: computed(() => activeLifecycleState.value),
    projectId: computed(() => activeProjectId.value),
    lastSaveStale: computed(() => activeLastSaveStale.value),
    modelDiagnostics: computed(() => activeModelDiagnostics.value),
  };
}

/**
 * R3: 后端返回 423（模型不可用/锁定）时主动降级当前活动工程为只读能力态，保留本地草稿供查看与导出。
 */
export function degradeActiveProjectToReadOnly(): void {
  activeCapability.value = {
    ...activeCapability.value,
    edit: false,
    render: false,
    boundary: false,
  };
  activeLifecycleState.value = "degraded_readonly";
}

class DraftFlushError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "DraftFlushError";
  }
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function extractModelDiagnostics(response: ProjectActionResponse): Record<string, unknown> | null {
  if (isPlainRecord(response.model_diagnostics) && Object.keys(response.model_diagnostics).length > 0) {
    return { ...response.model_diagnostics };
  }
  const project = isPlainRecord(response.project) ? response.project : null;
  if (!project) {
    return null;
  }
  const rawDiag = isPlainRecord(project.diagnostics_json)
    ? project.diagnostics_json
    : isPlainRecord(project.diagnostics)
      ? project.diagnostics
      : null;
  const modelIdentity = isPlainRecord(project.model_identity) ? project.model_identity : null;
  if (rawDiag && Object.keys(rawDiag).length > 0) {
    return modelIdentity && !("model_identity" in rawDiag)
      ? { ...rawDiag, model_identity: modelIdentity }
      : { ...rawDiag };
  }
  if (modelIdentity && Object.keys(modelIdentity).length > 0) {
    return { model_identity: modelIdentity };
  }
  return null;
}

function errorFromUnknown(error: unknown): ProjectError {
  if (error instanceof DraftFlushError) {
    return {
      code: "DRAFT_FLUSH_FAILED",
      phase: "draft_flush",
      retryable: true,
      action: "retry",
      request_id: "",
      message: error.message || "局部草稿刷新失败",
    };
  }
  if (error instanceof ApiRequestError && error.projectError) {
    const raw = error.projectError;
    return {
      code: typeof raw.code === "string" ? raw.code : "PROJECT_REQUEST_FAILED",
      phase: typeof raw.phase === "string" ? raw.phase : "transport",
      retryable: raw.retryable === true,
      action: typeof raw.action === "string" ? raw.action : "retry",
      request_id: typeof raw.request_id === "string" ? raw.request_id : "",
      message: typeof raw.message === "string" ? raw.message : error.message,
    };
  }
  return {
    code: "PROJECT_REQUEST_FAILED",
    phase: "transport",
    retryable: false,
    action: "retry",
    request_id: "",
    message: error instanceof Error ? error.message : String(error),
  };
}

function buildCaptureToken(
  payload: ProjectPayload,
  workspaceId: string | null,
  expectedSaveRevision: number,
): ProjectCaptureToken | undefined {
  const rawProject = payload.project;
  if (!rawProject || typeof rawProject !== "object" || Array.isArray(rawProject)) {
    return undefined;
  }
  const project = rawProject as Record<string, unknown>;
  const projectId = project.project_id;
  if (typeof projectId !== "string" || !workspaceId) {
    return undefined;
  }
  const numberOrZero = (value: unknown) => typeof value === "number" && Number.isFinite(value) ? value : 0;
  const rootAssetIds = Array.isArray(payload.assets)
    ? payload.assets
        .filter((item): item is Record<string, unknown> => !!item && typeof item === "object" && !Array.isArray(item))
        .map((item) => item.asset_id)
        .filter((item): item is string => typeof item === "string")
    : [];
  const referenceHashes = project.reference_hashes && typeof project.reference_hashes === "object"
    && !Array.isArray(project.reference_hashes)
    ? Object.fromEntries(
        Object.entries(project.reference_hashes as Record<string, unknown>).filter(
          (entry): entry is [string, string] => typeof entry[0] === "string" && typeof entry[1] === "string",
        ),
      )
    : {};
  return {
    workspace_id: workspaceId,
    project_id: projectId,
    head_revision: numberOrZero(project.head_revision),
    baseline_revision: numberOrZero(project.baseline_revision),
    timeline_revision: numberOrZero(project.timeline_revision),
    checkpoint_partial_revision: numberOrZero(project.checkpoint_partial_revision),
    checkpoint_working_revision: numberOrZero(project.checkpoint_working_revision),
    draft_revision: numberOrZero(project.draft_revision),
    input_revision: numberOrZero(project.input_revision),
    root_asset_ids: rootAssetIds,
    reference_hashes: referenceHashes,
    expected_save_revision: expectedSaveRevision,
    created_at: new Date().toISOString(),
  };
}

export function useProjectLifecycle(options: {
  capture?: CaptureSource;
  restore?: RestoreHandler;
  flushDraft?: () => void | Promise<void>;
} = {}) {
  const projectId = ref<string | null>(null);
  const workspaceId = ref<string | null>(null);
  const targetPath = ref<string | null>(null);
  const saveRevision = ref(0);
  const dirty = ref(false);
  const readOnly = ref(false);
  const lastSaveStale = ref(false);
  const modelResolutionStatus = ref<string>("exact");
  const modelDiagnostics = ref<Record<string, unknown> | null>(null);
  const capability = ref<ProjectCapability>({ ...DEFAULT_CAPABILITY });
  const lastError = ref<ProjectError | null>(null);
  const isBusy = ref(false);
  const activeAction = ref<"saving" | "opening" | null>(null);
  let captureSource = options.capture;
  let restoreHandler = options.restore;

  const lifecycleState = computed<ProjectLifecycleState>(() => {
    if (activeAction.value === "saving") return "saving";
    if (activeAction.value === "opening") return "opening";
    if (lastError.value) return "error";
    if (readOnly.value) return "degraded_readonly";
    if (!projectId.value) return "uninitialized";
    if (dirty.value) return "dirty";
    return "idle";
  });

  function syncActiveCapability(): void {
    activeProjectId.value = projectId.value;
    activeCapability.value = { ...capability.value };
    activeModelResolutionStatus.value = modelResolutionStatus.value;
    activeLifecycleState.value = lifecycleState.value;
    activeLastSaveStale.value = lastSaveStale.value;
    activeModelDiagnostics.value = modelDiagnostics.value ? { ...modelDiagnostics.value } : null;
  }

  function installCaptureSource(next: CaptureSource): void {
    captureSource = next;
  }

  function installRestoreHandler(next: RestoreHandler): void {
    restoreHandler = next;
  }

  function applyResponse(response: ProjectActionResponse): void {
    projectId.value = response.project_id;
    workspaceId.value = response.workspace_id;
    targetPath.value = response.target_path ?? null;
    saveRevision.value = response.save_revision;
    dirty.value = response.dirty;
    lastSaveStale.value = Boolean(response.last_save_stale);
    modelResolutionStatus.value = response.model_resolution_status ?? "exact";
    modelDiagnostics.value = extractModelDiagnostics(response);
    capability.value = response.capability ?? { ...DEFAULT_CAPABILITY };
    readOnly.value = !capability.value.edit;
    lastError.value = response.error ?? null;
    syncActiveCapability();
  }

  function clearError(): void {
    lastError.value = null;
    syncActiveCapability();
  }

  async function restoreResponse(response: ProjectActionResponse): Promise<ProjectActionResponse> {
    applyResponse(response);
    await restoreHandler?.(response.project);
    return response;
  }

  async function runAction(
    action: () => Promise<ProjectActionResponse>,
    kind: "saving" | "opening" | null = null,
    options?: { rethrow?: boolean },
  ): Promise<ProjectActionResponse | null> {
    if (isBusy.value) {
      return null;
    }
    isBusy.value = true;
    activeAction.value = kind;
    lastError.value = null;
    syncActiveCapability();
    try {
      return await action();
    } catch (error) {
      // A failed save/open must not clear the current session or dirty flag.
      lastError.value = errorFromUnknown(error);
      if (options?.rethrow) {
        throw error;
      }
      return null;
    } finally {
      activeAction.value = null;
      isBusy.value = false;
      syncActiveCapability();
    }
  }

  async function flushDraftSafely(): Promise<void> {
    if (!options.flushDraft) {
      return;
    }
    try {
      await options.flushDraft();
    } catch (error) {
      throw new DraftFlushError(error instanceof Error ? error.message : String(error));
    }
  }

  async function hydrateFromBackendState(): Promise<ProjectActionResponse | null> {
    const response = await runAction(() => getProjectState());
    if (response) {
      applyResponse(response);
    }
    return response;
  }

  async function createNew(
    input: { project_id?: string; workspace_id?: string } = {},
    meta?: FencedProjectOperationMeta,
    actionOptions?: { rethrow?: boolean },
  ) {
    const response = await runAction(() => createProject(input, meta), "opening", actionOptions);
    return response ? restoreResponse(response) : null;
  }

  async function open(
    path: string,
    meta?: FencedProjectOperationMeta,
    actionOptions?: { rethrow?: boolean },
  ) {
    if (!path.trim()) {
      lastError.value = errorFromUnknown(new Error("请选择 .neo 项目文件"));
      syncActiveCapability();
      return null;
    }
    const response = await runAction(() => openProject(path, meta), "opening", actionOptions);
    return response ? restoreResponse(response) : null;
  }

  async function save(token?: ProjectCaptureToken, target?: string) {
    if (!captureSource) {
      lastError.value = errorFromUnknown(new Error("项目捕获源尚未安装"));
      syncActiveCapability();
      return null;
    }
    if (readOnly.value) {
      lastError.value = {
        code: "READ_ONLY_DEGRADED",
        phase: "capability",
        retryable: false,
        action: "save_as_or_resolve_model",
        request_id: "",
        message: "当前项目为只读降级状态，禁止覆盖原文件，请使用另存为",
      };
      syncActiveCapability();
      return null;
    }
    const response = await runAction(async () => {
      await flushDraftSafely();
      const captured = await captureSource!();
      const captureToken = token ?? buildCaptureToken(captured, workspaceId.value, saveRevision.value);
      return target ? saveProject(captured, captureToken, target) : saveProject(captured, captureToken);
    }, "saving");
    if (response) {
      applyResponse(response);
    }
    return response;
  }

  async function saveAs(
    target: string,
    token?: ProjectCaptureToken,
    options?: { bindTarget?: boolean },
  ) {
    if (!target.trim()) {
      lastError.value = errorFromUnknown(new Error("请选择另存为目标路径"));
      syncActiveCapability();
      return null;
    }
    if (!captureSource) {
      lastError.value = errorFromUnknown(new Error("项目捕获源尚未安装"));
      syncActiveCapability();
      return null;
    }
    const response = await runAction(async () => {
      await flushDraftSafely();
      return saveProjectAs(await captureSource!(), target, token, {
        bindTarget: options?.bindTarget ?? true,
      });
    }, "saving");
    if (response) {
      applyResponse(response);
    }
    return response;
  }

  async function importLegacy(
    path: string,
    importedProjectId?: string,
    meta?: FencedProjectOperationMeta,
    actionOptions?: { rethrow?: boolean },
  ) {
    const response = await runAction(
      () => importLegacyProject(path, importedProjectId, meta),
      "opening",
      actionOptions,
    );
    return response ? restoreResponse(response) : null;
  }

  async function rename(name: string): Promise<ProjectActionResponse | null> {
    if (!targetPath.value) return null;
    const expectedTargetPath = targetPath.value;
    const response = await runAction(() => renameProject(name, expectedTargetPath));
    if (response) {
      // A metadata-only rename must not overwrite local draft changes made
      // during the request or rehydrate the editor.
      const localDirty = dirty.value;
      applyResponse(response);
      dirty.value = localDirty || response.dirty;
      syncActiveCapability();
    }
    return response;
  }

  function markDirty(next = true): void {
    dirty.value = next;
    syncActiveCapability();
  }

  async function close(
    meta?: FencedProjectOperationMeta,
    actionOptions?: { rethrow?: boolean },
  ): Promise<ProjectActionResponse | null> {
    const response = await runAction(() => closeProject(meta), null, actionOptions);
    if (!response) {
      return null;
    }
    applyResponse(response);
    return response;
  }

  return {
    projectId,
    workspaceId,
    targetPath,
    saveRevision,
    dirty,
    readOnly,
    lastSaveStale,
    modelResolutionStatus,
    modelDiagnostics,
    lifecycleState,
    capability: computed(() => capability.value),
    lastError,
    isBusy,
    clearError,
    hydrateFromBackendState,
    installCaptureSource,
    installRestoreHandler,
    markDirty,
    close,
    createNew,
    open,
    save,
    saveAs,
    importLegacy,
    rename,
  };
}
