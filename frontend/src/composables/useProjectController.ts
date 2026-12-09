import { computed, ref } from "vue";
import type { Router } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";

import {
  getProjectLibraryConfig,
  getRecentProjects,
  updateProjectLibraryConfig,
} from "@/api/projects";
import { confirmUnsavedProjectChanges } from "@/components/project/unsavedChangesGuard";
import { isRenderJobBlockingProjectSwitch } from "@/components/workspace/sessionHandoff";
import { useEditSession } from "@/composables/useEditSession";
import { useAppSettings } from "@/composables/useAppSettings";
import { useInputDraft } from "@/composables/useInputDraft";
import { useGlobalInitConfig } from "@/composables/useGlobalInitConfig";
import { useParameterPanel } from "@/composables/useParameterPanel";
import { useProjectLifecycle } from "@/composables/useProjectLifecycle";
import { useRuntimeState } from "@/composables/useRuntimeState";
import { useWorkspaceDraftPersistence } from "@/composables/useWorkspaceDraftPersistence";
import { registerWorkspaceExitHandlers, useWorkspaceExitBridge } from "@/composables/useWorkspaceExitBridge";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { buildSegmentDisplayText } from "@/utils/segmentTextDisplay";
import {
  buildSuggestedProjectFilenameAsync,
  chooseLegacySessionFile,
  chooseNeoProjectFile,
  chooseNeoProjectSavePath,
  extractDirectoryFromPath,
  extractProjectDisplayName,
  isUuidLikeProjectStem,
} from "@/platform/projectFileDialog";
import type {
  ProjectLibraryConfig,
  ProjectLibraryConfigUpdateBody,
  ProjectListItem,
  ProjectPayload,
} from "@/types/projects";

export interface WorkspaceProjectHooks {
  capture: () => ProjectPayload | Promise<ProjectPayload>;
  restore: (
    project: Record<string, unknown> | undefined,
    options?: { clearLocalDrafts?: boolean },
  ) => void | Promise<void>;
  flushDraft?: () => void | Promise<void>;
  clearLocalDrafts?: () => void;
  resetSession?: () => void;
}

export interface PendingProjectRestore {
  project: Record<string, unknown> | undefined;
  clearLocalDrafts: boolean;
}

const defaultProjectsDir = ref<string | null>(null);
const showWelcomeOnCleanStart = ref(true);
const libraryConfig = ref<ProjectLibraryConfig | null>(null);
const recentProjects = ref<ProjectListItem[]>([]);
const recentLoading = ref(false);
const projectListRevision = ref(0);
const renameDialogOpen = ref(false);
const isChoosingProjectPath = ref(false);
const pendingRestoreProject = ref<PendingProjectRestore | null>(null);

let workspaceHooks: WorkspaceProjectHooks | null = null;
let pendingSwitchClearLocalDrafts = false;
let installedRouter: Router | null = null;
let lifecycleInstance: ReturnType<typeof useProjectLifecycle> | null = null;

function buildFallbackProjectPayload(): ProjectPayload {
  const editSession = useEditSession();
  const inputDraft = useInputDraft();
  const editor = useWorkspaceEditor();
  const workspaceDraftPersistence = useWorkspaceDraftPersistence();

  const snapshot = editSession.snapshot.value;
  const timeline = editSession.timeline.value;
  const documentId =
    snapshot?.document_id ??
    lifecycleInstance?.projectId.value ??
    `workspace-${Date.now()}`;
  const version = snapshot?.document_version ?? editSession.documentVersion.value ?? 0;
  const snapshotId = `${documentId}-head-${version}`;
  const currentSegments =
    editSession.segments.value.length > 0
      ? editSession.segments.value
      : (snapshot?.segments ?? []);
  const currentEdges =
    editSession.edges.value.length > 0
      ? editSession.edges.value
      : (snapshot?.edges ?? []);
  const voiceBindings = editSession.voiceBindings.value;
  const defaultBinding =
    voiceBindings.find(
      (binding) => binding.voice_binding_id === snapshot?.default_voice_binding_id,
    ) ?? voiceBindings[0];
  const modelIdentity = defaultBinding
    ? {
        model_id: defaultBinding.model_id ?? defaultBinding.model_key,
        model_revision: defaultBinding.model_revision ?? "",
        preset_id: defaultBinding.preset_id ?? defaultBinding.voice_id,
        preset_revision: defaultBinding.preset_revision ?? "",
        path_hint: { gpt: defaultBinding.gpt_path, sovits: defaultBinding.sovits_path },
      }
    : {};

  const assetById = new Map<string, Record<string, unknown>>();
  const assetRefs: Record<string, unknown>[] = [];
  for (const segment of currentSegments) {
    if (!segment.render_asset_id) continue;
    assetById.set(segment.render_asset_id, {
      asset_id: segment.render_asset_id,
      kind: "formal",
      role: "segment",
      media_type: "audio/wav",
      codec: "pcm_s16le",
      byte_count: 0,
      ready: 0,
      metadata: { format_version: 1 },
    });
    assetRefs.push({
      owner_type: "segment",
      owner_id: segment.segment_id,
      asset_id: segment.render_asset_id,
      purpose: "formal",
    });
  }
  const timelineId = timeline?.timeline_manifest_id ?? null;
  if (timelineId) {
    assetById.set(timelineId, {
      asset_id: timelineId,
      kind: "timeline",
      media_type: "application/json",
      codec: "json",
      byte_count: 0,
      ready: 0,
      metadata: { format_version: 1 },
    });
    assetRefs.push({
      owner_type: "project",
      owner_id: documentId,
      asset_id: timelineId,
      purpose: "timeline",
    });
  }

  const draftEnvelope = workspaceDraftPersistence.captureEnvelope({
    documentId,
    baseSnapshotId: snapshotId,
    inputRevision: inputDraft.draftRevision.value,
    parameterPatch: {},
    stagedOrder: null,
    segmentDiff: editor.baseline.value?.documentId === documentId ? editor.exportDraftDiff() : null,
    inputDraft: {
      text: inputDraft.text.value,
      draftRevision: inputDraft.draftRevision.value,
      source: inputDraft.source.value,
      referenceDraft: null,
    },
  });

  return {
    project: {
      project_id: documentId,
      workspace_id: null,
      head_snapshot_id: snapshotId,
      baseline_snapshot_id: null,
      timeline_manifest_id: timelineId,
      head_revision: version,
      baseline_revision: 0,
      timeline_revision: timeline?.timeline_version ?? 0,
      checkpoint_partial_revision: 0,
      checkpoint_working_revision: 0,
      input_revision: inputDraft.draftRevision.value,
      draft_revision: inputDraft.draftRevision.value,
      draft_payload: draftEnvelope,
      reference_hashes: {},
      model_identity: modelIdentity,
      model_resolution_status: "exact",
    },
    snapshots: [
      {
        snapshot_id: snapshotId,
        kind: "head",
        revision: version,
        config: {
          default_render_profile_id: snapshot?.default_render_profile_id ?? null,
          default_voice_binding_id: snapshot?.default_voice_binding_id ?? null,
          timeline_manifest_id: timelineId,
          block_ids:
            timeline?.block_entries?.map((entry) => entry.block_asset_id) ?? [],
          composition_manifest_id: null,
          render_profiles: editSession.renderProfiles.value,
          voice_bindings: voiceBindings,
          groups: editSession.groups.value,
        },
        segments: currentSegments.map((segment, position) => ({
          segment_id: segment.segment_id,
          position,
          group_id: segment.group_id,
          text: segment.text ?? buildSegmentDisplayText(segment),
          binding:
            voiceBindings.find(
              (binding) => binding.voice_binding_id === segment.voice_binding_id,
            ) ?? {},
          parameters: segment.inference_override,
          status: {
            render_status: segment.render_status,
            render_version: segment.render_version,
            segment_revision: segment.segment_revision,
          },
          formal_asset_id: segment.render_asset_id,
        })),
        edges: currentEdges.map((edge, position) => ({
          edge_id: edge.edge_id,
          position,
          from_segment_id: edge.left_segment_id,
          to_segment_id: edge.right_segment_id,
          policy: {
            pause_duration_seconds: edge.pause_duration_seconds,
            boundary_strategy: edge.boundary_strategy,
            effective_boundary_strategy: edge.effective_boundary_strategy,
          },
          status: {
            edge_status: edge.edge_status,
            edge_version: edge.edge_version,
          },
        })),
        groups: editSession.groups.value.map((group, position) => ({
          group_id: group.group_id,
          position,
          binding: { voice_binding_id: group.voice_binding_id },
          parameters: { render_profile_id: group.render_profile_id },
        })),
      },
    ],
    assets: [...assetById.values()],
    references: [],
    asset_refs: assetRefs,
    blobs: [],
  };
}

function clearLocalDraftsFallback() {
  useWorkspaceDraftPersistence().clearAllSnapshots();
  useParameterPanel().discardDraft();
  useWorkspaceEditor().reset();
  useInputDraft().setText("");
}

function resetLocalSession() {
  if (workspaceHooks?.resetSession) {
    workspaceHooks.resetSession();
    return;
  }
  useEditSession().resetSessionState();
}

function clearLocalDrafts() {
  if (workspaceHooks?.clearLocalDrafts) {
    workspaceHooks.clearLocalDrafts();
    return;
  }
  clearLocalDraftsFallback();
}

function ensureLifecycle() {
  if (!lifecycleInstance) {
    lifecycleInstance = useProjectLifecycle({
      capture: async () => {
        if (workspaceHooks) {
          return workspaceHooks.capture();
        }
        return buildFallbackProjectPayload();
      },
      restore: async (project) => {
        const clearFlag = pendingSwitchClearLocalDrafts;
        if (workspaceHooks) {
          await workspaceHooks.restore(project, { clearLocalDrafts: clearFlag });
          return;
        }
        // WorkspaceView 尚未挂载时暂存待恢复负载，待路由进入工作区并注册钩子后一次性消费。
        pendingRestoreProject.value = {
          project,
          clearLocalDrafts: clearFlag,
        };
      },
      flushDraft: async () => {
        if (workspaceHooks?.flushDraft) {
          await workspaceHooks.flushDraft();
        }
        const exitBridge = useWorkspaceExitBridge();
        if (exitBridge.hasPendingTextChanges()) {
          exitBridge.flushDraft();
        }
      },
    });
  }
  return lifecycleInstance;
}

export function resetProjectControllerForTests(): void {
  lifecycleInstance = null;
  workspaceHooks = null;
  pendingSwitchClearLocalDrafts = false;
  installedRouter = null;
  pendingRestoreProject.value = null;
  defaultProjectsDir.value = null;
  showWelcomeOnCleanStart.value = true;
  libraryConfig.value = null;
  recentProjects.value = [];
  recentLoading.value = false;
  projectListRevision.value = 0;
  renameDialogOpen.value = false;
  isChoosingProjectPath.value = false;
}

export function useProjectController() {
  const lifecycle = ensureLifecycle();
  const runtimeState = useRuntimeState();
  const appSettings = useAppSettings();

  const renderJobActive = computed(() =>
    isRenderJobBlockingProjectSwitch(runtimeState.currentRenderJob.value),
  );
  const hasBoundFile = computed(() => Boolean(lifecycle.targetPath.value));
  const displayName = computed(
    () => extractProjectDisplayName(lifecycle.targetPath.value) ?? "未命名工程",
  );
  const fileName = computed(() =>
    hasBoundFile.value ? `${displayName.value}.neo` : "未命名工程",
  );
  const busy = computed(() => lifecycle.isBusy.value || isChoosingProjectPath.value);
  const renameBlocked = computed(() => renameDialogOpen.value || busy.value || !hasBoundFile.value || renderJobActive.value ||
    Boolean(runtimeState.currentExportJob.value && !["completed", "failed"].includes(runtimeState.currentExportJob.value.status)));

  async function handleRenameProject(): Promise<boolean> {
    if (renameBlocked.value) return false;
    const originalPath = lifecycle.targetPath.value;
    renameDialogOpen.value = true;
    let value: string;
    try {
      const result = await ElMessageBox.prompt("修改当前目录中的工程文件名，扩展名固定为 .neo。", "重命名工程", {
        inputValue: displayName.value,
        confirmButtonText: "重命名", cancelButtonText: "取消",
        inputValidator: (name: string) => name.trim().length > 0 || "请输入工程名称",
      });
      value = result.value;
    } catch {
      return false;
    } finally {
      renameDialogOpen.value = false;
    }
    if (renameBlocked.value || lifecycle.targetPath.value !== originalPath) return false;
    const response = await lifecycle.rename(value);
    if (!response) return false;
    projectListRevision.value += 1;
    await refreshRecentProjects();
    ElMessage.success(`工程已重命名为「${displayName.value}」`);
    return true;
  }

  function guardRenderJobInactive(actionLabel: string): boolean {
    if (!renderJobActive.value) {
      return true;
    }
    ElMessage.warning(`后台渲染任务进行中，请先暂停或取消后再${actionLabel}`);
    return false;
  }

  function resolveSuggestedProjectSourceText(): string {
    const draftText = useInputDraft().text.value;
    if (draftText.trim().length > 0) {
      return draftText;
    }
    const sessionSegments = useEditSession().segments.value;
    if (sessionSegments.length > 0) {
      return sessionSegments.map((segment) => segment.stem).filter(Boolean).join("\n");
    }
    return "";
  }

  function registerWorkspaceHooks(hooks: WorkspaceProjectHooks): () => void {
    workspaceHooks = hooks;
    return () => {
      if (workspaceHooks === hooks) {
        workspaceHooks = null;
      }
    };
  }

  function consumePendingRestore(): PendingProjectRestore | null {
    const pending = pendingRestoreProject.value;
    pendingRestoreProject.value = null;
    return pending;
  }

  async function refreshRecentProjects(limit = 6): Promise<void> {
    recentLoading.value = true;
    try {
      const response = await getRecentProjects({ limit, include_missing: false });
      recentProjects.value = response.items;
    } catch {
      // 最近项目属于辅助展示数据，网络/初始化竞态失败时静默保持旧列表。
    } finally {
      recentLoading.value = false;
    }
  }

  async function loadLibraryConfig(): Promise<ProjectLibraryConfig | null> {
    const response = await getProjectLibraryConfig();
    const nextConfig: ProjectLibraryConfig = {
      default_projects_dir: response.default_projects_dir,
      scan_dirs: [...response.scan_dirs],
      scan_depth: response.scan_depth,
      show_welcome_on_clean_start: response.show_welcome_on_clean_start,
    };
    libraryConfig.value = nextConfig;
    defaultProjectsDir.value = nextConfig.default_projects_dir;
    showWelcomeOnCleanStart.value = nextConfig.show_welcome_on_clean_start;
    return nextConfig;
  }

  async function saveLibraryConfig(
    body: ProjectLibraryConfigUpdateBody,
  ): Promise<ProjectLibraryConfig> {
    const response = await updateProjectLibraryConfig(body);
    const nextConfig: ProjectLibraryConfig = {
      default_projects_dir: response.default_projects_dir,
      scan_dirs: [...response.scan_dirs],
      scan_depth: response.scan_depth,
      show_welcome_on_clean_start: response.show_welcome_on_clean_start,
    };
    libraryConfig.value = nextConfig;
    defaultProjectsDir.value = nextConfig.default_projects_dir;
    showWelcomeOnCleanStart.value = nextConfig.show_welcome_on_clean_start;
    return nextConfig;
  }

  async function hydrateState() {
    const response = await lifecycle.hydrateFromBackendState();
    if (response) {
      if (response.default_projects_dir !== undefined) {
        defaultProjectsDir.value = response.default_projects_dir ?? null;
      }
      if (typeof response.show_welcome_on_clean_start === "boolean") {
        showWelcomeOnCleanStart.value = response.show_welcome_on_clean_start;
      }
      void refreshRecentProjects();
    }
    return response;
  }

  async function runProjectPathDialog(
    picker: () => Promise<string | null>,
  ): Promise<string | null> {
    if (isChoosingProjectPath.value) {
      return null;
    }
    isChoosingProjectPath.value = true;
    try {
      return await picker();
    } catch (error) {
      ElMessage.error(error instanceof Error ? error.message : "无法打开系统文件选择框");
      return null;
    } finally {
      isChoosingProjectPath.value = false;
    }
  }

  async function resolveDirtyProjectBeforeSwitch(
    title: string,
    message: string,
  ): Promise<boolean> {
    const action = await confirmUnsavedProjectChanges({
      dirty: lifecycle.dirty.value,
      readOnly: lifecycle.readOnly.value,
      title,
      message,
    });
    if (action === "cancel") {
      return false;
    }
    if (action === "save") {
      return await handleSaveProject();
    }
    return true;
  }

  async function handleNewProject(): Promise<boolean> {
    if (!guardRenderJobInactive("新建工程")) {
      return false;
    }
    if (
      !(await resolveDirtyProjectBeforeSwitch(
        "新建项目",
        "当前项目有未保存修改，是否在新建前保存？",
      ))
    ) {
      return false;
    }
    const response = await lifecycle.createNew();
    if (!response) {
      return false;
    }
    resetLocalSession();
    clearLocalDrafts();
    await useGlobalInitConfig().applyNewProjectDefaults();
    pendingRestoreProject.value = null;
    ElMessage.success("已创建新项目工作区");
    return true;
  }

  async function openProjectByPath(
    path: string,
    options: { router?: Router; skipDirtyCheck?: boolean } = {},
  ): Promise<boolean> {
    if (!guardRenderJobInactive("打开工程")) {
      return false;
    }
    if (!path.trim()) {
      return false;
    }
    if (!options.skipDirtyCheck) {
      const allowed = await resolveDirtyProjectBeforeSwitch(
        "打开项目",
        "当前项目有未保存修改，是否在打开其他项目前保存？",
      );
      if (!allowed) {
        return false;
      }
    }
    pendingSwitchClearLocalDrafts = true;
    try {
      const response = await lifecycle.open(path);
      if (!response) {
        return false;
      }
      ElMessage.success("项目已打开");
      void refreshRecentProjects();
      const targetRouter = options.router ?? installedRouter;
      if (pendingRestoreProject.value && targetRouter) {
        await targetRouter.push("/workspace");
      }
      return true;
    } finally {
      pendingSwitchClearLocalDrafts = false;
    }
  }

  async function handleOpenProject(router?: Router): Promise<boolean> {
    if (!guardRenderJobInactive("打开工程")) {
      return false;
    }
    if (
      !(await resolveDirtyProjectBeforeSwitch(
        "打开项目",
        "当前项目有未保存修改，是否在打开其他项目前保存？",
      ))
    ) {
      return false;
    }
    const initialDir =
      extractDirectoryFromPath(lifecycle.targetPath.value) ??
      defaultProjectsDir.value ??
      undefined;
    const path = await runProjectPathDialog(() => chooseNeoProjectFile(initialDir));
    if (!path) {
      return false;
    }
    return openProjectByPath(path, { router, skipDirtyCheck: true });
  }

  async function handleImportLegacy(router?: Router): Promise<boolean> {
    if (!guardRenderJobInactive("导入工程")) {
      return false;
    }
    if (
      !(await resolveDirtyProjectBeforeSwitch(
        "导入旧工程",
        "当前项目有未保存修改，是否在导入前保存？",
      ))
    ) {
      return false;
    }
    const path = await runProjectPathDialog(() => chooseLegacySessionFile());
    if (!path) {
      return false;
    }
    pendingSwitchClearLocalDrafts = true;
    try {
      const response = await lifecycle.importLegacy(path);
      if (!response) {
        return false;
      }
      ElMessage.success("已导入旧工程");
      const targetRouter = router ?? installedRouter;
      if (pendingRestoreProject.value && targetRouter) {
        await targetRouter.push("/workspace");
      }
      return true;
    } finally {
      pendingSwitchClearLocalDrafts = false;
    }
  }

  async function handleSaveProject(): Promise<boolean> {
    if (lifecycle.readOnly.value) {
      await lifecycle.save();
      return false;
    }
    const currentTarget = lifecycle.targetPath.value ?? undefined;
    const currentStem = extractProjectDisplayName(currentTarget);
    let target =
      currentTarget && !(currentStem && isUuidLikeProjectStem(currentStem))
        ? currentTarget
        : undefined;
    if (!target) {
      const initialDir =
        extractDirectoryFromPath(currentTarget) ?? defaultProjectsDir.value ?? undefined;
      const suggestedName = await buildSuggestedProjectFilenameAsync({
        targetPath: target ?? null,
        targetDir: initialDir ?? null,
        text: resolveSuggestedProjectSourceText(),
        isSaveAs: false,
        rule: appSettings.preferences.value?.project_naming,
      });
      const chosen = await runProjectPathDialog(() =>
        chooseNeoProjectSavePath(initialDir, suggestedName),
      );
      if (!chosen) {
        return false;
      }
      target = chosen;
    }
    const response = await lifecycle.save(undefined, target);
    if (!response) {
      return false;
    }
    ElMessage.success(response.dirty ? "项目已保存，但捕获后仍有新修改" : "项目已保存");
    void refreshRecentProjects();
    return true;
  }

  async function handleSaveProjectAs(): Promise<boolean> {
    const startingProjectId = lifecycle.projectId.value;
    const currentTarget = lifecycle.targetPath.value;
    const initialDir =
      extractDirectoryFromPath(currentTarget) ?? defaultProjectsDir.value ?? undefined;
    const suggestedName = await buildSuggestedProjectFilenameAsync({
      targetPath: currentTarget,
      targetDir: initialDir ?? null,
      text: resolveSuggestedProjectSourceText(),
      isSaveAs: Boolean(currentTarget),
      rule: appSettings.preferences.value?.project_naming,
    });
    if (lifecycle.projectId.value !== startingProjectId) {
      return false;
    }
    const path = await runProjectPathDialog(() =>
      chooseNeoProjectSavePath(initialDir, suggestedName),
    );
    if (!path || lifecycle.projectId.value !== startingProjectId) {
      return false;
    }
    const response = await lifecycle.saveAs(path, undefined, { bindTarget: true });
    if (!response) {
      return false;
    }
    ElMessage.success(`项目已另存为「${displayName.value}」`);
    void refreshRecentProjects();
    return true;
  }

  async function handleCloseProject(): Promise<boolean> {
    if (!guardRenderJobInactive("关闭工程")) {
      return false;
    }
    if (
      !(await resolveDirtyProjectBeforeSwitch(
        "关闭项目",
        "当前项目有未保存修改，是否在关闭前保存？",
      ))
    ) {
      return false;
    }
    const closed = await lifecycle.close();
    if (!closed) {
      return false;
    }
    resetLocalSession();
    clearLocalDrafts();
    pendingRestoreProject.value = null;
    ElMessage.success("已关闭当前工程");
    return true;
  }

  function installAppBindings(router: Router): () => void {
    installedRouter = router;

    const handleGlobalShortcut = (event: KeyboardEvent) => {
      if (
        event.key === "F2" &&
        !event.ctrlKey &&
        !event.metaKey &&
        !event.altKey &&
        !event.shiftKey &&
        !event.repeat &&
        !event.isComposing
      ) {
        const activeElement = typeof document !== "undefined" ? (document.activeElement as HTMLElement | null) : null;
        const activeTag = activeElement?.tagName?.toLowerCase();
        const isEditable =
          activeTag === "input" ||
          activeTag === "textarea" ||
          activeTag === "select" ||
          Boolean(activeElement?.isContentEditable);
        if (!isEditable && !renameBlocked.value) {
          event.preventDefault();
          void handleRenameProject();
        }
        return;
      }
      if (!(event.ctrlKey || event.metaKey) || event.altKey || busy.value) {
        return;
      }
      const key = event.key.toLowerCase();
      if (key === "s") {
        event.preventDefault();
        if (event.shiftKey) {
          void handleSaveProjectAs();
        } else if (!lifecycle.readOnly.value) {
          void handleSaveProject();
        }
        return;
      }
      if (key === "o" && !event.shiftKey) {
        event.preventDefault();
        if (!guardRenderJobInactive("打开工程")) {
          return;
        }
        void handleOpenProject(router);
      }
    };

    if (typeof window !== "undefined") {
      window.addEventListener("keydown", handleGlobalShortcut);
    }

    const unregisterExit = registerWorkspaceExitHandlers({
      hasDirtyProject: () => lifecycle.dirty.value,
      saveProjectBeforeExit: async () => await handleSaveProject(),
      discardProjectBeforeExit: () => {
        clearLocalDrafts();
      },
      prepareProjectForUpdate: async () => {
        return await resolveDirtyProjectBeforeSwitch(
          "更新应用前保存项目",
          "检测到当前项目有未保存修改，更新需要重启应用。是否先保存后重启？",
        );
      },
    });

    return () => {
      if (typeof window !== "undefined") {
        window.removeEventListener("keydown", handleGlobalShortcut);
      }
      unregisterExit();
      if (installedRouter === router) {
        installedRouter = null;
      }
    };
  }

  return {
    projectId: lifecycle.projectId,
    workspaceId: lifecycle.workspaceId,
    targetPath: lifecycle.targetPath,
    saveRevision: lifecycle.saveRevision,
    dirty: lifecycle.dirty,
    readOnly: lifecycle.readOnly,
    lastSaveStale: lifecycle.lastSaveStale,
    modelResolutionStatus: lifecycle.modelResolutionStatus,
    modelDiagnostics: lifecycle.modelDiagnostics,
    lifecycleState: lifecycle.lifecycleState,
    capability: lifecycle.capability,
    lastError: lifecycle.lastError,
    busy,
    renderJobActive,
    hasBoundFile,
    displayName,
    fileName,
    defaultProjectsDir: computed(() => defaultProjectsDir.value),
    showWelcomeOnCleanStart: computed(() => showWelcomeOnCleanStart.value),
    libraryConfig: computed(() => libraryConfig.value),
    recentProjects: computed(() => recentProjects.value),
    recentLoading: computed(() => recentLoading.value),
    clearError: lifecycle.clearError,
    markDirty: lifecycle.markDirty,
    hydrateState,
    loadLibraryConfig,
    saveLibraryConfig,
    refreshRecentProjects,
    registerWorkspaceHooks,
    consumePendingRestore,
    resolveDirtyProjectBeforeSwitch,
    handleNewProject,
    openProjectByPath,
    handleOpenProject,
    handleImportLegacy,
    handleSaveProject,
    handleSaveProjectAs,
    handleRenameProject,
    renameBlocked,
    projectListRevision,
    handleCloseProject,
    installAppBindings,
  };
}
