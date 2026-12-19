<script setup lang="ts">
import { ref, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import { ElMessage } from 'element-plus'
import { useRoute, useRouter } from 'vue-router'
import { useEditSession } from '@/composables/useEditSession'
import { useInputDraft } from '@/composables/useInputDraft'
import { useInferenceParamsCache } from '@/composables/useInferenceParamsCache'
import { buildInitializeRequest } from '@/api/editSessionContract'
import { materializeCheckpoint, uploadEditSessionReferenceAudio } from '@/api/editSession'
import WorkspaceFailedState from '@/components/workspace/WorkspaceFailedState.vue'
import ParameterPanelHost from '@/components/workspace/ParameterPanelHost.vue'
import WorkspaceEditorHost from '@/components/workspace/WorkspaceEditorHost.vue'
import MainActionButton from '@/components/workspace/MainActionButton.vue'
import GlobalParameterPanel from '@/components/workspace/parameter-panel/GlobalParameterPanel.vue'
import WaveformStrip from '@/components/workspace/WaveformStrip.vue'
import TransportControlBar from '@/components/workspace/TransportControlBar.vue'
import RenderJobProgressBar from '@/components/workspace/RenderJobProgressBar.vue'
import { getModelCatalogTree } from '@/api/modelCatalog'
import { buildVoiceProfilesFromCatalog } from '@/features/catalogVoiceProfiles'
import {
  buildReferenceSelectionEntry,
  resolveReferenceSelectionBySource,
  resolveReferenceSelectionForBinding,
  upsertReferenceSelectionByBinding,
} from '@/features/reference-binding'
import type { ReferenceSelectionByBinding, VoiceProfile } from '@/types/tts'
import { useRuntimeState } from '@/composables/useRuntimeState'
import { useErrorPresenter } from '@/composables/useErrorPresenter'
import { resolveInitializeReferenceAudioPath } from '@/utils/referenceAudioSelection'
import { useParameterPanel } from '@/composables/useParameterPanel'
import { useGlobalInitConfig } from '@/composables/useGlobalInitConfig'
import { useAppSettings } from '@/composables/useAppSettings'
import { useWorkspaceDialogState } from '@/composables/useWorkspaceDialogState'
import ExportDialog from '@/components/workspace/ExportDialog.vue'
import { resolveWorkspaceEntryAction } from '@/components/workspace/sessionHandoff'
import { createRebuildPromptGate } from '@/components/workspace/rebuildPromptGate'
import ReadOnlyCapabilityBanner from '@/components/project/ReadOnlyCapabilityBanner.vue'
import { useProjectController } from '@/composables/useProjectController'
import { useWorkspaceEditor } from '@/composables/useWorkspaceEditor'
import { useWorkspaceDraftPersistence } from '@/composables/useWorkspaceDraftPersistence'
import { normalizeLegacyEnvelopeToWorking } from '@/utils/workspaceDocKernel'
import { buildSegmentDisplayText } from '@/utils/segmentTextDisplay'
import type { ProjectPayload } from '@/types/projects'

const route = useRoute()
const router = useRouter()
const appSettings = useAppSettings()
const {
  sessionStatus,
  discoverSession,
  initialize,
  refreshFormalSessionState,
  clearSession,
  resetSessionState,
  backfillInputDraftFromAppliedText,
  rememberSessionInitialText,
  sourceDraftRevision,
  snapshot,
  timeline,
  documentVersion,
  appliedText,
  segments,
  edges,
  groups,
  renderProfiles,
  voiceBindings,
} = useEditSession()
const {
  text,
  textLanguage,
  draftRevision,
  lastSentToSessionRevision,
  source,
  consumeRebuildHandoff,
  setText,
  resetDraft,
} = useInputDraft()
const {
  currentRenderJob,
  recoverableCheckpoint,
  isResumingCheckpoint,
  resumeJob,
  clearPausedCheckpointState,
  lastRuntimeError,
} = useRuntimeState()
const isMaterializingCheckpoint = ref(false)
const { presentError } = useErrorPresenter()

watch(
  lastRuntimeError,
  (runtimeErr) => {
    if (runtimeErr) {
      presentError(runtimeErr, { operation: '推理任务' })
    }
  },
  { immediate: true },
)
const parameterPanel = useParameterPanel()
const globalConfig = useGlobalInitConfig()
const editor = useWorkspaceEditor()
const workspaceDraftPersistence = useWorkspaceDraftPersistence()
const suppressRebuildPrompt = ref(false)
const isRestoringProject = ref(false)
const restoredProjectSession = ref(false)
const { exportDialogVisible, closeExportDialog } = useWorkspaceDialogState()
const voices = ref<VoiceProfile[]>([])
const selectedVoice = computed(() => voices.value.find((voice) => voice.name === initParams.value.voice_id) ?? null)
const workspaceEntryAction = computed(() =>
  resolveWorkspaceEntryAction({
    sessionStatus: sessionStatus.value,
    hasInputText: text.value.trim().length > 0,
    inputSource: source.value,
    draftRevision: draftRevision.value,
    lastSentToSessionRevision: lastSentToSessionRevision.value,
    sourceDraftRevision: sourceDraftRevision.value,
    suppressRebuildPrompt: suppressRebuildPrompt.value,
  }),
)
const promptedRebuildRevision = ref<number | null>(null)
const rebuildPromptGate = createRebuildPromptGate()
const rebuildConfirmVisible = ref(false)
const rebuildExplicitHandoff = ref(false)
let rebuildTicket: ReturnType<typeof rebuildPromptGate.begin> = null

function rebuildContext() {
  return JSON.stringify([snapshot.value?.document_id, draftRevision.value, route.path])
}

function invalidateRebuildPrompt() {
  rebuildPromptGate.invalidate()
  rebuildTicket = null
  rebuildConfirmVisible.value = false
}

interface WorkspaceInitParams {
  voice_id: string
  speed: number
  temperature: number
  top_p: number
  top_k: number
  noise_scale: number
  pause_length: number
  text_lang: string
  text_split_method: string
  ref_source: 'preset' | 'custom'
  custom_ref_file: File | null
  custom_ref_path: string | null
  ref_text: string
  ref_lang: string
  referenceSelectionsByBinding: ReferenceSelectionByBinding
}

const initParams = ref<WorkspaceInitParams>({
  voice_id: '',
  speed: 1.0,
  temperature: 1.0,
  top_p: 1.0,
  top_k: 15,
  noise_scale: 0.35,
  pause_length: 0.3,
  text_lang: 'auto',
  text_split_method: 'cut5',
  ref_source: 'preset' as 'preset' | 'custom',
  custom_ref_file: null as File | null,
  custom_ref_path: null as string | null,
  ref_text: '',
  ref_lang: 'auto',
  referenceSelectionsByBinding: {},
})

const { restoreCache, persistCacheWhenIdle } = useInferenceParamsCache()
const isRestoring = ref(false)
const isBootstrappingWorkspace = ref(true)

function buildProjectPayload(): ProjectPayload {
  const documentId = snapshot.value?.document_id ?? `workspace-${Date.now()}`
  const version = snapshot.value?.document_version ?? documentVersion.value ?? 0
  const snapshotId = `${documentId}-head-${version}`
  const currentSegments = segments.value.length > 0 ? segments.value : snapshot.value?.segments ?? []
  const currentEdges = edges.value.length > 0 ? edges.value : snapshot.value?.edges ?? []
  const defaultBinding = voiceBindings.value.find(
    (binding) => binding.voice_binding_id === snapshot.value?.default_voice_binding_id,
  ) ?? voiceBindings.value[0]
  const modelIdentity = defaultBinding
    ? {
        model_id: defaultBinding.model_id ?? defaultBinding.model_key,
        model_revision: defaultBinding.model_revision ?? "",
        preset_id: defaultBinding.preset_id ?? defaultBinding.voice_id,
        preset_revision: defaultBinding.preset_revision ?? "",
        path_hint: { gpt: defaultBinding.gpt_path, sovits: defaultBinding.sovits_path },
      }
    : {}
  const assetById = new Map<string, Record<string, unknown>>()
  const assetRefs: Record<string, unknown>[] = []
  const referencesById = new Map<string, Record<string, unknown>>()
  const referenceHashes: Record<string, string> = {}
  for (const segment of currentSegments) {
    if (!segment.render_asset_id) continue
    assetById.set(segment.render_asset_id, {
      asset_id: segment.render_asset_id,
      kind: "formal",
      role: "segment",
      media_type: "audio/wav",
      codec: "pcm_s16le",
      byte_count: 0,
      ready: 0,
      metadata: { format_version: 1 },
    })
    assetRefs.push({ owner_type: "segment", owner_id: segment.segment_id, asset_id: segment.render_asset_id, purpose: "formal" })
  }
  const timelineId = timeline.value?.timeline_manifest_id ?? null
  if (timelineId) {
    assetById.set(timelineId, {
      asset_id: timelineId,
      kind: "timeline",
      media_type: "application/json",
      codec: "json",
      byte_count: 0,
      ready: 0,
      metadata: { format_version: 1 },
    })
    assetRefs.push({ owner_type: "project", owner_id: documentId, asset_id: timelineId, purpose: "timeline" })
  }
  const addSessionReference = (
    bindingKey: string,
    override: Record<string, unknown>,
  ) => {
    const referenceAssetId = typeof override.session_reference_asset_id === "string"
      ? override.session_reference_asset_id
      : ""
    if (!referenceAssetId) return
    const referenceId = `speaker-${referenceAssetId}`
    const audioAssetId = `reference-audio-${referenceAssetId}`
    const audioFingerprint = typeof override.reference_audio_fingerprint === "string"
      ? override.reference_audio_fingerprint
      : ""
    const textFingerprint = typeof override.reference_text_fingerprint === "string"
      ? override.reference_text_fingerprint
      : ""
    const language = typeof override.reference_language === "string"
      ? override.reference_language
      : ""
    const metadata = {
      reference_asset_id: referenceAssetId,
      session_id: documentId,
      binding_key: bindingKey,
      audio_path: typeof override.reference_audio_path === "string"
        ? override.reference_audio_path
        : null,
      reference_identity: typeof override.reference_identity === "string"
        ? override.reference_identity
        : null,
      reference_text: typeof override.reference_text === "string"
        ? override.reference_text
        : "",
      reference_language: language,
      reference_audio_fingerprint: audioFingerprint || null,
      reference_text_fingerprint: textFingerprint || null,
    }
    if (!assetById.has(audioAssetId)) {
      assetById.set(audioAssetId, {
        asset_id: audioAssetId,
        kind: "reference_audio",
        role: "speaker",
        media_type: "audio/wav",
        codec: "raw",
        byte_count: 0,
        ready: 0,
        metadata,
      })
    }
    if (!referencesById.has(referenceId)) {
      referencesById.set(referenceId, {
        reference_id: referenceId,
        role: "speaker",
        audio_asset_id: audioAssetId,
        text_hash: textFingerprint || null,
        language,
        source: "session_override",
        revision: version,
        status: "present",
        metadata: { ...metadata, binding_keys: [bindingKey] },
      })
    } else {
      const reference = referencesById.get(referenceId)!
      const metadataValue = reference.metadata
      const referenceMetadata = metadataValue && typeof metadataValue === "object"
        ? metadataValue as Record<string, unknown>
        : {}
      const bindingKeys = Array.isArray(referenceMetadata.binding_keys)
        ? referenceMetadata.binding_keys.filter((item): item is string => typeof item === "string")
        : []
      if (!bindingKeys.includes(bindingKey)) bindingKeys.push(bindingKey)
      reference.metadata = { ...referenceMetadata, binding_keys: bindingKeys }
    }
    assetRefs.push({ owner_type: "reference", owner_id: referenceId, asset_id: audioAssetId, purpose: "audio" })
    if (audioFingerprint || textFingerprint || language) {
      referenceHashes[bindingKey] = [audioFingerprint, textFingerprint, language].join("|")
    }
  }
  for (const profile of renderProfiles.value) {
    for (const [bindingKey, override] of Object.entries(profile.reference_overrides_by_binding ?? {})) {
      addSessionReference(bindingKey, override as unknown as Record<string, unknown>)
    }
  }
  for (const [bindingKey, selection] of Object.entries(initParams.value.referenceSelectionsByBinding)) {
    if (selection.source !== "custom") continue
    addSessionReference(bindingKey, {
      session_reference_asset_id: selection.session_reference_asset_id,
      reference_audio_path: selection.custom_ref_path,
      reference_text: selection.ref_text,
      reference_language: selection.ref_lang,
      reference_audio_fingerprint: selection.reference_audio_fingerprint,
      reference_text_fingerprint: selection.reference_text_fingerprint,
    })
  }
  const draftEnvelope = workspaceDraftPersistence.captureEnvelope({
    documentId,
    baseSnapshotId: snapshotId,
    inputRevision: draftRevision.value,
    parameterPatch: {},
    stagedOrder: null,
    segmentDiff: editor.baseline.value?.documentId === documentId ? editor.exportDraftDiff() : null,
    inputDraft: {
      text: text.value,
      draftRevision: draftRevision.value,
      source: source.value,
      referenceDraft: {
        voice_id: initParams.value.voice_id,
        ref_source: initParams.value.ref_source,
        ref_text: initParams.value.ref_text,
        ref_lang: initParams.value.ref_lang,
      },
    },
  })
  return {
    project: {
      project_id: documentId,
      workspace_id: null,
      head_snapshot_id: snapshotId,
      baseline_snapshot_id: null,
      timeline_manifest_id: timelineId,
      head_revision: version,
      baseline_revision: 0,
      timeline_revision: timeline.value?.timeline_version ?? 0,
      checkpoint_partial_revision: 0,
      checkpoint_working_revision: 0,
      input_revision: draftRevision.value,
      draft_revision: draftRevision.value,
      draft_payload: draftEnvelope,
      reference_hashes: referenceHashes,
      model_identity: modelIdentity,
      model_resolution_status: "exact",
    },
    snapshots: [{
      snapshot_id: snapshotId,
      kind: "head",
      revision: version,
      config: {
        default_render_profile_id: snapshot.value?.default_render_profile_id ?? null,
        default_voice_binding_id: snapshot.value?.default_voice_binding_id ?? null,
        timeline_manifest_id: timelineId,
        block_ids: timeline.value?.block_entries?.map((entry) => entry.block_asset_id) ?? [],
        composition_manifest_id: null,
        render_profiles: renderProfiles.value,
        voice_bindings: voiceBindings.value,
        groups: groups.value,
      },
      segments: currentSegments.map((segment, position) => ({
        segment_id: segment.segment_id,
        position,
        group_id: segment.group_id,
        text: segment.text ?? buildSegmentDisplayText(segment),
        binding: voiceBindings.value.find((binding) => binding.voice_binding_id === segment.voice_binding_id) ?? {},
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
        status: { edge_status: edge.edge_status, edge_version: edge.edge_version },
      })),
      groups: groups.value.map((group, position) => ({
        group_id: group.group_id,
        position,
        binding: { voice_binding_id: group.voice_binding_id },
        parameters: { render_profile_id: group.render_profile_id },
      })),
    }],
    assets: [...assetById.values()],
    references: [...referencesById.values()],
    asset_refs: Array.from(
      new Map(
        assetRefs.map((item) => [
          [item.owner_type, item.owner_id, item.asset_id, item.purpose].join("\u0000"),
          item,
        ]),
      ).values(),
    ),
    blobs: [],
  }
}

function clearLocalProjectDrafts() {
  invalidateRebuildPrompt()
  const alreadySuppressed = suppressRebuildPrompt.value
  suppressRebuildPrompt.value = true
  workspaceDraftPersistence.clearAllSnapshots()
  parameterPanel.discardDraft()
  editor.reset()
  resetDraft()
  if (!alreadySuppressed) {
    void nextTick(() => { suppressRebuildPrompt.value = false })
  }
}

const projectController = useProjectController()
const projectFileReadOnly = projectController.readOnly
const projectCapability = projectController.capability
const projectModelStatus = projectController.modelResolutionStatus
const projectModelDiagnostics = projectController.modelDiagnostics

async function restoreProjectIntoWorkspace(
  project: Record<string, unknown> | undefined,
  options?: { clearLocalDrafts?: boolean },
) {
  invalidateRebuildPrompt()
  suppressRebuildPrompt.value = true
  isRestoringProject.value = true
  restoredProjectSession.value = Boolean(
    project && typeof project === "object" && (
      typeof project.head_snapshot_id === "string" ||
      typeof project.baseline_snapshot_id === "string"
    ),
  )
  if (options?.clearLocalDrafts) {
    clearLocalProjectDrafts()
  }
  const hadLocalTextInput = text.value.trim().length > 0 && draftRevision.value > 0
  const hadLocalEditorDraft = editor.hasPendingChanges.value
  const rawDraft = project && typeof project.draft_payload === "object"
    ? project.draft_payload
    : null
  const restoredEnvelope = workspaceDraftPersistence.restoreEnvelope(rawDraft)
  // Load formal state first so segment/document compatibility is verified
  // before adopting any draft layers, and keep local drafts on conflict.
  try {
    await discoverSession()
    await editor.hydrateFromSession({ force: true, restoreLocalDraft: false })
    const currentDocumentId = snapshot.value?.document_id ?? null
    const isEnvelopeCompatible = Boolean(
      restoredEnvelope &&
      (!currentDocumentId || restoredEnvelope.documentId === currentDocumentId),
    )

    if (isEnvelopeCompatible && restoredEnvelope && !hadLocalTextInput) {
      setText(restoredEnvelope.inputDraft.text)
      const refDraft = restoredEnvelope.inputDraft.referenceDraft
      if (refDraft) {
        if (typeof refDraft.voice_id === "string" && refDraft.voice_id) {
          initParams.value.voice_id = refDraft.voice_id
        }
        if (refDraft.ref_source === "preset" || refDraft.ref_source === "custom") {
          initParams.value.ref_source = refDraft.ref_source
        }
        if (typeof refDraft.ref_text === "string") {
          initParams.value.ref_text = refDraft.ref_text
        }
        if (typeof refDraft.ref_lang === "string") {
          initParams.value.ref_lang = refDraft.ref_lang
        }
      }
    } else if (!restoredEnvelope && !hadLocalTextInput && appliedText.value) {
      backfillInputDraftFromAppliedText(appliedText.value)
    }

    if (isEnvelopeCompatible && restoredEnvelope && !hadLocalEditorDraft) {
      if (restoredEnvelope.segmentDiff) {
        editor.restoreDraftDiff(restoredEnvelope.segmentDiff)
      } else if (editor.baseline.value) {
        // 旧 Envelope 缺 segmentDiff 时一次性将 parameterPatch / stagedOrder 归一到 working
        const normalized = normalizeLegacyEnvelopeToWorking(
          editor.baseline.value,
          editor.working.value,
          restoredEnvelope.parameterPatch,
          restoredEnvelope.stagedOrder,
        )
        editor.doc.value = { ...editor.doc.value, working: normalized }
      }
    }
  } finally {
    // 等待 restore 触发的同步/异步 watcher（含编辑器草稿回灌）冲洗完成后再解除抑制，避免打开工程即标脏
    await nextTick()
    await nextTick()
    promptedRebuildRevision.value = draftRevision.value
    suppressRebuildPrompt.value = false
    isRestoringProject.value = false
  }
}

const unregisterProjectHooks = projectController.registerWorkspaceHooks({
  capture: buildProjectPayload,
  restore: restoreProjectIntoWorkspace,
  clearLocalDrafts: clearLocalProjectDrafts,
  resetSession: () => {
    invalidateRebuildPrompt()
    resetSessionState()
    editor.reset()
    restoredProjectSession.value = false
  },
})

// 工程标脏仅监听三个标量（draftRevision / documentVersion / editor.draftSignature），移除 8 源 deep watch
watch(
  [
    draftRevision,
    documentVersion,
    () => editor.draftSignature.value,
  ],
  () => {
    if (
      !isBootstrappingWorkspace.value &&
      !suppressRebuildPrompt.value &&
      !isRestoringProject.value &&
      !projectController.readOnly.value &&
      (sessionStatus.value !== "empty" || Boolean(projectController.projectId.value))
    ) {
      projectController.markDirty(true)
    }
  },
)

function applyVoiceDefaults(params: WorkspaceInitParams, voice: VoiceProfile | null): WorkspaceInitParams {
  if (!voice?.defaults) {
    return params
  }

  return {
    ...params,
    speed: voice.defaults.speed,
    temperature: voice.defaults.temperature,
    top_p: voice.defaults.top_p,
    top_k: voice.defaults.top_k,
    noise_scale: voice.defaults.noise_scale ?? 0.35,
    pause_length: voice.defaults.pause_length,
  }
}

function applyReferenceSelectionForVoice(
  params: WorkspaceInitParams,
  voiceId: string,
): WorkspaceInitParams {
  const { selection } = resolveReferenceSelectionForBinding({
    voiceId,
    voices: voices.value,
    selections: params.referenceSelectionsByBinding,
  })

  return {
    ...params,
    voice_id: voiceId,
    ref_source: selection.source,
    custom_ref_path: selection.custom_ref_path,
    ref_text: selection.ref_text,
    ref_lang: selection.ref_lang,
  }
}

function syncReferenceSelectionForCurrentVoice(
  params: WorkspaceInitParams,
): WorkspaceInitParams {
  if (!params.voice_id) {
    return params
  }

  const currentSelection = Object.entries(params.referenceSelectionsByBinding).find(
    ([key]) => key.startsWith(`${params.voice_id}:`),
  )?.[1]

  return {
    ...params,
    referenceSelectionsByBinding: upsertReferenceSelectionByBinding({
      selections: params.referenceSelectionsByBinding,
      voiceId: params.voice_id,
      entry: buildReferenceSelectionEntry({
        source: params.ref_source,
        sessionReferenceAssetId: params.ref_source === 'custom'
          ? currentSelection?.session_reference_asset_id ?? null
          : null,
        referenceAudioFingerprint: params.ref_source === 'custom'
          ? currentSelection?.reference_audio_fingerprint ?? null
          : null,
        referenceTextFingerprint: params.ref_source === 'custom'
          ? currentSelection?.reference_text_fingerprint ?? null
          : null,
        customRefPath: params.custom_ref_path,
        refText: params.ref_text,
        refLang: params.ref_lang,
      }),
    }),
  }
}

function buildCachePayload(): Record<string, unknown> {
  const syncedParams = syncReferenceSelectionForCurrentVoice({
    ...initParams.value,
    custom_ref_file: null,
  })

  return {
    voice_id: syncedParams.voice_id,
    speed: syncedParams.speed,
    temperature: syncedParams.temperature,
    top_p: syncedParams.top_p,
    top_k: syncedParams.top_k,
    noise_scale: syncedParams.noise_scale,
    pause_length: syncedParams.pause_length,
    text_lang: syncedParams.text_lang,
    text_split_method: syncedParams.text_split_method,
    referenceSelectionsByBinding: syncedParams.referenceSelectionsByBinding,
  }
}

watch(
  initParams,
  () => {
    if (isRestoring.value) return
    persistCacheWhenIdle(buildCachePayload())
  },
  { deep: true }
)

watch(
  textLanguage,
  (nextLanguage) => {
    if (initParams.value.text_lang !== nextLanguage) {
      initParams.value.text_lang = nextLanguage
    }
  },
)

async function hydrateWorkspaceRoute() {
  try {
    const pendingRestore = projectController.consumePendingRestore()
    const [, , loadedTree] = pendingRestore
      ? await Promise.all([
          Promise.resolve(null),
          Promise.resolve(),
          getModelCatalogTree(),
        ])
      : await Promise.all([
          projectController.hydrateState(),
          discoverSession(),
          getModelCatalogTree(),
        ])
    voices.value = buildVoiceProfilesFromCatalog(loadedTree)
    parameterPanel.setVoices(voices.value)
    await globalConfig.hydrateCatalogAndConfig()
    if (voices.value.length > 0) {
      isRestoring.value = true
      const cached = await restoreCache()
      const p = cached?.payload

      const cachedVoiceId = p && typeof p.voice_id === 'string'
        ? p.voice_id
        : p && typeof p.voice === 'string'
          ? p.voice
          : null
      const configModelId = globalConfig.config.value.model_id
      const initialVoiceId = configModelId && voices.value.some(v => v.name === configModelId)
        ? configModelId
        : cachedVoiceId && voices.value.some(v => v.name === cachedVoiceId)
          ? cachedVoiceId
          : voices.value[0].name

      let nextParams: WorkspaceInitParams = {
        ...initParams.value,
        voice_id: initialVoiceId,
        referenceSelectionsByBinding:
          p && typeof p.referenceSelectionsByBinding === 'object' && p.referenceSelectionsByBinding
            ? (p.referenceSelectionsByBinding as ReferenceSelectionByBinding)
            : {},
      }

      nextParams = applyVoiceDefaults(
        nextParams,
        voices.value.find(v => v.name === initialVoiceId) ?? null,
      )

      if (p) {
        if (typeof p.speed === 'number') nextParams.speed = p.speed
        if (typeof p.temperature === 'number') nextParams.temperature = p.temperature
        if (typeof p.top_p === 'number') nextParams.top_p = p.top_p
        if (typeof p.top_k === 'number') nextParams.top_k = p.top_k
        if (typeof p.noise_scale === 'number') nextParams.noise_scale = p.noise_scale
        if (typeof p.pause_length === 'number') nextParams.pause_length = p.pause_length
        if (typeof p.text_split_method === 'string') nextParams.text_split_method = p.text_split_method
      }

      nextParams.text_lang = textLanguage.value
      initParams.value = applyReferenceSelectionForVoice(nextParams, initialVoiceId)

      await nextTick()
      isRestoring.value = false
    }

    if (pendingRestore) {
      await restoreProjectIntoWorkspace(pendingRestore.project, {
        clearLocalDrafts: pendingRestore.clearLocalDrafts,
      })
    }
  } catch (err) {
    isRestoring.value = false
    console.error('Failed to fill init params', err)
  } finally {
    await nextTick()
    isBootstrappingWorkspace.value = false
  }
}


onMounted(() => {
  void hydrateWorkspaceRoute()
})

onBeforeUnmount(() => {
  globalConfig.consumeAutoStartGenerate()
  invalidateRebuildPrompt()
  unregisterProjectHooks()
  closeExportDialog()
})

watch(
  () => route.path,
  (path) => {
    if (path !== '/workspace') {
      closeExportDialog()
    }
  },
)

async function requestParameterDraftResolution(action: () => Promise<void>) {
  await action()
}

const handleInit = async () => {
  const hasModelIdentity =
    Boolean(globalConfig.config.value.model_id) || Boolean(initParams.value.voice_id)
  if (!hasModelIdentity || !text.value.trim()) return
  if (projectFileReadOnly.value) {
    ElMessage.error("当前项目处于只读降级状态，不能重新初始化")
    return
  }
  // A restored project must use its installed active session.  If hydration
  // raced with the initial route probe, retry discovery instead of posting a
  // new initialize request against the imported project.
  if (restoredProjectSession.value && sessionStatus.value !== "ready") {
    await discoverSession()
    const refreshedStatus: string = sessionStatus.value
    if (refreshedStatus !== "ready") {
      ElMessage.error("项目尚未恢复，已取消重新初始化")
      return
    }
  }
  if (sessionStatus.value === 'ready') {
    try {
      await clearSession()
    } catch (err) {
      presentError(err, { operation: '清理工作区', surface: 'toast' })
      return
    }
  }

  let customReferenceAudioPath: string | undefined
  const effectiveReferenceSelection =
    initParams.value.ref_source === 'preset'
      ? resolveReferenceSelectionBySource({
          voiceId: initParams.value.voice_id,
          source: 'preset',
          voices: voices.value,
          selections: initParams.value.referenceSelectionsByBinding,
        }).selection
      : buildReferenceSelectionEntry({
          source: 'custom',
          customRefPath: initParams.value.custom_ref_path,
          refText: initParams.value.ref_text,
          refLang: initParams.value.ref_lang,
        })

  try {
    customReferenceAudioPath = await resolveInitializeReferenceAudioPath({
      refSource: effectiveReferenceSelection.source,
      presetReferenceAudioPath: selectedVoice.value?.ref_audio,
      customReferenceAudioPath: effectiveReferenceSelection.custom_ref_path,
      customReferenceAudioFile: initParams.value.custom_ref_file,
      upload: uploadEditSessionReferenceAudio,
      onUploaded: (response) => {
        initParams.value = syncReferenceSelectionForCurrentVoice({
          ...initParams.value,
          custom_ref_path: response.reference_audio_path,
          referenceSelectionsByBinding: upsertReferenceSelectionByBinding({
            selections: initParams.value.referenceSelectionsByBinding,
            voiceId: initParams.value.voice_id,
            entry: buildReferenceSelectionEntry({
              source: "custom",
              sessionReferenceAssetId: response.reference_asset_id,
              customRefPath: response.reference_audio_path,
              refText: initParams.value.ref_text,
              refLang: initParams.value.ref_lang,
              referenceAudioFingerprint: response.reference_audio_fingerprint,
              referenceTextFingerprint: response.reference_text_fingerprint,
            }),
          }),
        })
      },
    })
  } catch (err) {
    presentError(err, { operation: '上传参考音频', surface: 'toast' })
    return
  }

  if (effectiveReferenceSelection.source === 'custom') {
    initParams.value = syncReferenceSelectionForCurrentVoice({
      ...initParams.value,
      custom_ref_path: customReferenceAudioPath ?? null,
    })
  } else {
    initParams.value = syncReferenceSelectionForCurrentVoice({
      ...initParams.value,
      ref_source: effectiveReferenceSelection.source,
      custom_ref_path: effectiveReferenceSelection.custom_ref_path,
      ref_text: effectiveReferenceSelection.ref_text,
      ref_lang: effectiveReferenceSelection.ref_lang,
      custom_ref_file: null,
    })
  }

  const initRequest = buildInitializeRequest({
    text: text.value,
    voiceId: globalConfig.config.value.model_id || initParams.value.voice_id,
    modelId: globalConfig.config.value.model_id || initParams.value.voice_id,
    modelRevision: globalConfig.config.value.model_revision,
    presetId: globalConfig.config.value.preset_id || null,
    presetRevision: globalConfig.config.value.preset_revision,
    textLang: initParams.value.text_lang,
    speed: globalConfig.config.value.speed,
    temperature: globalConfig.config.value.temperature,
    topP: globalConfig.config.value.top_p,
    topK: globalConfig.config.value.top_k,
    noiseScale: globalConfig.config.value.noise_scale,
    pauseLength: globalConfig.config.value.pause_length,
    refSource: effectiveReferenceSelection.source,
    refText: effectiveReferenceSelection.ref_text,
    refLang: effectiveReferenceSelection.ref_lang,
    customRefFile: initParams.value.custom_ref_file,
    customRefPath: customReferenceAudioPath ?? null,
  }, selectedVoice.value ? { refAudio: selectedVoice.value.ref_audio } : undefined)
  if (!appSettings.preferences.value) {
    await appSettings.loadAll(Boolean(appSettings.loadError.value))
  }
  const textDefaults = appSettings.preferences.value?.text_defaults
  if (!textDefaults) {
    presentError(
      new Error(appSettings.loadError.value || '全局切分设置不可用，请重试或检查设置后继续'),
      { operation: '读取切分设置', surface: 'toast' },
    )
    return
  }
  initRequest.split_soft_max_chars = textDefaults.soft_max_chars
  initRequest.split_hard_max_chars = textDefaults.hard_max_chars
  initRequest.split_merge_short_within_line = textDefaults.merge_short_within_line
  const accepted = await initialize(initRequest)

  if (accepted) {
    rememberSessionInitialText(text.value)
    backfillInputDraftFromAppliedText(text.value)
  }
}

async function promptWorkspaceRebuild(
  currentRevision: number,
  options: { explicitHandoff?: boolean } = {},
) {
  const ticket = rebuildPromptGate.begin(rebuildContext())
  if (!ticket) return
  rebuildTicket = ticket
  promptedRebuildRevision.value = currentRevision
  await requestParameterDraftResolution(async () => {
    if (!rebuildPromptGate.isCurrent(ticket, rebuildContext())) return
    rebuildExplicitHandoff.value = options.explicitHandoff ?? false
    rebuildConfirmVisible.value = true
  })
}

async function confirmWorkspaceRebuild() {
  const ticket = rebuildTicket
  const valid = ticket && rebuildPromptGate.isCurrent(ticket, rebuildContext())
  invalidateRebuildPrompt()
  if (!valid || projectFileReadOnly.value || projectController.renderJobActive.value) return
  await handleInit()
}

async function resumeCheckpoint() {
  try {
    if (editor.activePausedCheckpoint.value) {
      const ok = await editor.resumeCheckpoint()
      if (!ok && editor.lastError.value) {
        ElMessage.error(editor.lastError.value)
      }
      return
    }
    await resumeJob()
  } catch (error) {
    presentError(error, { operation: '继续生成' })
  }
}

async function abandonPausedCheckpoint() {
  const checkpoint = editor.activePausedCheckpoint.value ?? recoverableCheckpoint.value
  if (!checkpoint || isMaterializingCheckpoint.value || isResumingCheckpoint.value || projectFileReadOnly.value) {
    return
  }
  isMaterializingCheckpoint.value = true
  try {
    if (editor.activePausedCheckpoint.value) {
      const ok = await editor.abandonPausedCheckpoint()
      if (!ok && editor.lastError.value) {
        ElMessage.error(editor.lastError.value)
      }
      return
    }
    await materializeCheckpoint(checkpoint.checkpoint_id, {
      document_id: checkpoint.document_id,
      base_document_version: checkpoint.document_version,
      working_snapshot_id: checkpoint.working_snapshot_id,
    })
    await refreshFormalSessionState()
    clearPausedCheckpointState()
  } catch (error) {
    presentError(error, { operation: '放弃续跑' })
  } finally {
    isMaterializingCheckpoint.value = false
  }
}

watch(rebuildContext, () => invalidateRebuildPrompt(), { flush: 'sync' })

async function handlePresetSaved() {
  await globalConfig.hydrateCatalogAndConfig({ force: true })
  parameterPanel.refreshPresetTree(globalConfig.catalogTree.value)
}

async function handlePresetDelete(payload: { modelId: string; presetId: string }) {
  const ok = await parameterPanel.deletePresetInScope(payload.modelId, payload.presetId)
  if (ok) {
    ElMessage.success('预设已删除')
    await globalConfig.hydrateCatalogAndConfig({ force: true })
    parameterPanel.refreshPresetTree(globalConfig.catalogTree.value)
  }
}
watch(
  () => ({
    bootstrapping: isBootstrappingWorkspace.value,
    action: workspaceEntryAction.value,
    status: sessionStatus.value,
    revision: draftRevision.value,
  }),
  async ({ bootstrapping, action, status, revision }) => {
    if (bootstrapping) {
      return
    }
    if (status !== 'ready') {
      return
    }
    const explicitHandoff = consumeRebuildHandoff()
    if (!explicitHandoff && action !== 'rebuild') {
      return
    }
    if (!explicitHandoff && promptedRebuildRevision.value === revision) {
      return
    }
    if (projectFileReadOnly.value) {
      if (explicitHandoff) {
        ElMessage.warning('当前工程处于只读降级状态，不能重新初始化')
      }
      return
    }
    if (projectController.renderJobActive.value) {
      if (explicitHandoff) {
        ElMessage.warning('后台渲染任务进行中，请先暂停或取消后再重建')
      }
      return
    }

    await promptWorkspaceRebuild(revision, { explicitHandoff })
  },
  { immediate: true },
)

// 「开始生成」直达：/text-input 已配置好全局默认，进入工作区即启动首次渲染
let autoStartConsumed = false
watch(
  () => [isBootstrappingWorkspace.value, sessionStatus.value] as const,
  async ([bootstrapping, status]) => {
    if (bootstrapping) return
    if (autoStartConsumed) return
    if (!globalConfig.pendingAutoStartGenerate.value) return
    autoStartConsumed = true
    globalConfig.consumeAutoStartGenerate()
    if (status !== 'empty') return
    if (!text.value.trim()) {
      ElMessage.warning('正文为空，无法开始生成')
      return
    }
    if (projectFileReadOnly.value) {
      ElMessage.warning('当前工程处于只读降级状态，不能开始生成')
      return
    }
    if (projectController.renderJobActive.value) {
      ElMessage.warning('后台渲染任务进行中，请先暂停或取消后再开始生成')
      return
    }
    if (!globalConfig.canStartGenerate.value) {
      ElMessage.warning('请先在「项目默认配置」中选择可用的模型与预设')
      return
    }
    await handleInit()
  },
  { immediate: true },
)

</script>

<template>
  <div class="max-w-[1440px] mx-auto px-4 lg:px-8 py-6 h-[calc(100vh-3.5rem)] flex flex-col md:flex-row gap-6">
    <!-- Left panel: parameters -->
    <aside class="w-full md:w-[35%] lg:w-[30%] md:max-h-[calc(100vh-6.5rem)] md:overflow-y-auto space-y-5 scrollbar-thin scrollbar-thumb-border scrollbar-track-transparent pr-1">
      <div v-if="isBootstrappingWorkspace"></div>
      <ParameterPanelHost
        v-else-if="sessionStatus === 'ready'"
        :voices="voices"
      />
      <GlobalParameterPanel
        v-else
        :tree="globalConfig.catalogTree.value"
        :model-id="globalConfig.config.value.model_id"
        :preset-id="globalConfig.config.value.preset_id"
        :speed="globalConfig.config.value.speed"
        :temperature="globalConfig.config.value.temperature"
        :top-p="globalConfig.config.value.top_p"
        :top-k="globalConfig.config.value.top_k"
        :noise-scale="globalConfig.config.value.noise_scale"
        :pause-length="globalConfig.config.value.pause_length"
        :loading="globalConfig.isLoadingCatalog.value"
        :disabled="projectFileReadOnly || projectController.renderJobActive.value"
        @update:model="globalConfig.selectModel($event)"
        @update:preset="globalConfig.selectPreset($event.modelId, $event.presetId)"
        @update:param="
          globalConfig.updateParam(
            $event.field as 'speed' | 'temperature' | 'top_p' | 'top_k' | 'noise_scale' | 'pause_length',
            $event.value,
          )
        "
        @apply-preset-defaults="globalConfig.applyPresetDefaults()"
        @preset-saved="handlePresetSaved"
        @delete-preset="handlePresetDelete"
      />
    </aside>
    
    <!-- Right Panel: State Management -->
    <main class="w-full md:w-[65%] lg:w-[70%] flex flex-col min-w-0 min-h-0 overflow-hidden relative gap-3">
      <ReadOnlyCapabilityBanner
        :capability="projectCapability"
        :model-resolution-status="projectModelStatus"
        :diagnostics="projectModelDiagnostics"
        @save-as="projectController.handleSaveProjectAs()"
      />
      <div v-if="isBootstrappingWorkspace" class="h-full"></div>
      <div
        v-else-if="sessionStatus === 'empty'"
        class="h-full flex flex-col items-center justify-center gap-3 rounded-card border border-dashed border-border bg-card p-6 text-center"
      >
        <h2 class="text-lg font-semibold text-foreground">尚未开始生成</h2>
        <p class="max-w-md text-sm text-muted-fg">
          左侧已就绪的「项目默认配置」可以直接开始生成；也可以回到文本输入页调整正文与切分。
        </p>
        <div class="flex items-center gap-2">
          <el-button
            type="primary"
            :disabled="
              !globalConfig.canStartGenerate.value ||
              !text.trim() ||
              projectFileReadOnly ||
              projectController.renderJobActive.value
            "
            @click="handleInit"
          >
            开始生成
          </el-button>
          <el-button plain @click="router.push('/text-input')">返回文本输入</el-button>
        </div>
      </div>
      <WorkspaceFailedState v-else-if="sessionStatus === 'failed'" />
      
      <div v-else-if="sessionStatus === 'ready' || sessionStatus === 'initializing'" class="w-full flex-1 min-h-0 flex flex-col pt-2 gap-3">
        <!-- 主画布：统一 Editor -->
        <WorkspaceEditorHost />

        <!-- 波形可视化 -->
        <WaveformStrip />

        <!-- 底部传输控制 + 主按钮 -->
        <div v-if="recoverableCheckpoint && !currentRenderJob" class="mb-3 flex items-center justify-between gap-3 rounded border border-accent/30 px-4 py-3 text-sm" role="status">
          <span>发现可恢复的生成进度：已完成 {{ recoverableCheckpoint.completed_segment_ids.length }} / {{ recoverableCheckpoint.completed_segment_ids.length + recoverableCheckpoint.remaining_segment_ids.length }} 段</span>
          <div class="flex items-center gap-2 shrink-0">
            <el-button :loading="isMaterializingCheckpoint" :disabled="projectFileReadOnly || isResumingCheckpoint || isMaterializingCheckpoint" @click="abandonPausedCheckpoint">放弃续跑并继续编辑</el-button>
            <el-button type="primary" :loading="isResumingCheckpoint" :disabled="projectFileReadOnly || isResumingCheckpoint || isMaterializingCheckpoint" @click="resumeCheckpoint">继续生成</el-button>
          </div>
        </div>
        <div v-if="currentRenderJob?.status === 'failed'" class="shrink-0">
          <RenderJobProgressBar />
        </div>
        <div class="shrink-0 mb-4 flex items-center gap-3">
          <MainActionButton :session-status="sessionStatus" />

          <!-- 右侧进度/播放控制区域（去除了原本的外层包装 div） -->
          <div class="flex-1 min-w-0 flex">
            <RenderJobProgressBar v-if="currentRenderJob && !['completed', 'cancelled_partial', 'failed'].includes(currentRenderJob.status)" />
            <TransportControlBar v-else />
          </div>
        </div>
      </div>
    </main>
  </div>

  <ExportDialog v-model:visible="exportDialogVisible" />
  <el-dialog :model-value="rebuildConfirmVisible" :title="rebuildExplicitHandoff ? '结束当前工作区并重新初始化' : '用当前输入稿重建工作区'" width="480px" :close-on-click-modal="false" :close-on-press-escape="false" :lock-scroll="false" @update:model-value="invalidateRebuildPrompt">
    <p>{{ rebuildExplicitHandoff ? '当前已有活动工作区，将结束它并用文本输入页内容重新初始化，是否继续？' : '检测到文本输入页已有更新稿，是否用当前输入稿重建工作区？' }}</p>
    <template #footer>
      <el-button @click="invalidateRebuildPrompt">暂不重建</el-button>
      <el-button type="primary" @click="confirmWorkspaceRebuild">重建工作区</el-button>
    </template>
  </el-dialog>
</template>
