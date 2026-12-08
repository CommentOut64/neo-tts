import { computed, ref } from 'vue'
import {
  deleteSession,
  getEditorState,
  getSnapshot,
  initializeSession,
} from '@/api/editSession'
import type {
  EditSessionSnapshot,
  EditorStateResponse,
  TimelineManifest,
  RenderJobSummary,
  InitializeRequest,
  RenderJobResponse,
  EditableSegment,
  EditableEdge,
  SegmentGroup,
  RenderProfile,
  VoiceBinding,
  CheckpointState,
  CheckpointWorkingSnapshotProjection,
  PlaybackCoverage,
} from '@/types/editSession'
import { useRuntimeState } from './useRuntimeState'
import { extractStatusCode } from '@/api/requestSupport'
import { useTimeline } from "./useTimeline";
import { useInputDraft, type InputDraftSource } from './useInputDraft'
import { useWorkspaceDraftPersistence } from './useWorkspaceDraftPersistence'
import { buildSessionHeadText } from '@/components/workspace/sessionHandoff'
export type SessionStatus = 'empty' | 'initializing' | 'ready' | 'failed'
export type EndSessionInputSource = InputDraftSource | 'manual'
export type FormalStateStatus = 'idle' | 'refreshing' | 'ready' | 'error'

export interface ResolveInputDraftSyncActionInput {
  sessionHeadText: string | null
  inputText: string
  inputSource: InputDraftSource
  isInputEmpty: boolean
  draftRevision: number
  lastSentToSessionRevision: number | null
  sourceDraftRevision: number | null
}

export function resolveInputDraftSyncAction(
  input: ResolveInputDraftSyncActionInput,
): 'backfill' | 'adopt' | 'noop' {
  if (!input.sessionHeadText) {
    return 'noop'
  }

  const isExplicitManualDraft =
    input.inputSource === 'manual' &&
    (
      input.draftRevision > 0 ||
      input.lastSentToSessionRevision !== null ||
      input.sourceDraftRevision !== null
    )

  if (input.isInputEmpty) {
    if (isExplicitManualDraft) {
      return 'noop'
    }
    return 'backfill'
  }

  if (input.inputSource === 'input_handoff') {
    return 'noop'
  }

  if (input.inputText === input.sessionHeadText && input.sourceDraftRevision === null) {
    return 'adopt'
  }

  const isTrackingSessionDraft = input.inputSource === 'applied_text'
    && input.sourceDraftRevision !== null
    && input.draftRevision === input.sourceDraftRevision
    && input.lastSentToSessionRevision === input.draftRevision

  if (isTrackingSessionDraft && input.inputText !== input.sessionHeadText) {
    return 'backfill'
  }

  return 'noop'
}

const sessionStatus = ref<SessionStatus>('empty')
const snapshot = ref<EditSessionSnapshot | null>(null)
const timeline = ref<TimelineManifest | null>(null)
const documentVersion = ref<number | null>(null)
const activeJob = ref<RenderJobSummary | null>(null)
const sourceDraftRevision = ref<number | null>(null)
const lastInitParams = ref<InitializeRequest | null>(null)
const segments = ref<EditableSegment[]>([])
const segmentsLoaded = ref(false)
const edges = ref<EditableEdge[]>([])
const edgesLoaded = ref(false)
const groups = ref<SegmentGroup[]>([])
const renderProfiles = ref<RenderProfile[]>([])
const voiceBindings = ref<VoiceBinding[]>([])
const sessionResourcesLoaded = ref(false)
const formalStateStatus = ref<FormalStateStatus>('idle')
const formalStateEpoch = ref(0)
const stateRevision = ref<number>(0)
const editorProjectId = ref<string | null>(null)
const editorWorkspaceId = ref<string | null>(null)
const currentCheckpoint = ref<CheckpointState | null>(null)
const checkpointWorkingSnapshot = ref<CheckpointWorkingSnapshotProjection | null>(null)
const playbackCoverage = ref<PlaybackCoverage>('none')
// Project open and initial route hydration can overlap.  A stale snapshot
// response must never replace the session installed by the newer project.
let discoverSessionEpoch = 0

export function useEditSession() {
  const runtimeState = useRuntimeState()
  const inputDraft = useInputDraft()
  const workspaceDraftPersistence = useWorkspaceDraftPersistence()

  function getSnapshotHeadText(data: EditSessionSnapshot | null): string | null {
    if (!data || data.segments.length === 0) {
      return null
    }
    return buildSessionHeadText(data.segments)
  }

  const sourceText = computed(() => {
    return snapshot.value?.source_text ?? lastInitParams.value?.raw_text ?? null
  })
  const sessionInitialText = computed(() => sourceText.value)
  const appliedText = computed(() => getSnapshotHeadText(snapshot.value))

  function markDraftAsSyncedToSession() {
    sourceDraftRevision.value = inputDraft.draftRevision.value
    inputDraft.markSentToSession(inputDraft.draftRevision.value)
  }

  function backfillInputDraftFromAppliedText(sessionHeadText: string) {
    inputDraft.backfillFromAppliedText(sessionHeadText)
    markDraftAsSyncedToSession()
  }

  function rememberSessionInitialText(nextText: string) {
    inputDraft.rememberLastSessionInitialText(nextText)
  }

  function syncDraftRevisionFromSnapshot(data: EditSessionSnapshot) {
    const sessionHeadText = getSnapshotHeadText(data)
    const action = resolveInputDraftSyncAction({
      sessionHeadText,
      inputText: inputDraft.text.value,
      inputSource: inputDraft.source.value,
      isInputEmpty: inputDraft.isEmpty.value,
      draftRevision: inputDraft.draftRevision.value,
      lastSentToSessionRevision: inputDraft.lastSentToSessionRevision.value,
      sourceDraftRevision: sourceDraftRevision.value,
    })

    if ((action === 'backfill' || action === 'adopt') && sessionHeadText) {
      backfillInputDraftFromAppliedText(sessionHeadText)
    }
  }

  function resetSessionState() {
    discoverSessionEpoch += 1
    formalStateEpoch.value += 1
    runtimeState.resetSessionRuntime()
    const { setTimeline } = useTimeline()
    sessionStatus.value = 'empty'
    snapshot.value = null
    timeline.value = null
    setTimeline(null)
    documentVersion.value = null
    activeJob.value = null
    lastInitParams.value = null
    segments.value = []
    segmentsLoaded.value = false
    edges.value = []
    edgesLoaded.value = false
    groups.value = []
    renderProfiles.value = []
    voiceBindings.value = []
    sessionResourcesLoaded.value = false
    formalStateStatus.value = 'idle'
    sourceDraftRevision.value = null
    currentCheckpoint.value = null
    checkpointWorkingSnapshot.value = null
    playbackCoverage.value = 'none'
  }

  function clearFormalResources() {
    const { setTimeline } = useTimeline()
    timeline.value = null
    setTimeline(null)
    segments.value = []
    segmentsLoaded.value = false
    edges.value = []
    edgesLoaded.value = false
    groups.value = []
    renderProfiles.value = []
    voiceBindings.value = []
    sessionResourcesLoaded.value = false
    sourceDraftRevision.value = null
    currentCheckpoint.value = null
    checkpointWorkingSnapshot.value = null
    playbackCoverage.value = 'none'
  }

  function applySnapshotMeta(data: EditSessionSnapshot) {
    snapshot.value = data
    sessionStatus.value = data.session_status || 'empty'
    documentVersion.value = data.document_version
    activeJob.value = data.active_job
  }

  function buildCurrentFormalSessionResult() {
    return {
      snapshot: snapshot.value,
      timeline: timeline.value,
      edges: edges.value,
    }
  }

  function applyEditorStateBundle(state: EditorStateResponse) {
    const { setTimeline } = useTimeline()
    const validCheckpoint =
      state.checkpoint && state.checkpoint.document_id === state.document_id
        ? state.checkpoint
        : null

    stateRevision.value = state.state_revision
    editorProjectId.value = state.project_id
    editorWorkspaceId.value = state.workspace_id
    applySnapshotMeta(state.snapshot)
    timeline.value = state.timeline
    setTimeline(state.timeline)
    segments.value = state.segments
    segmentsLoaded.value = true
    edges.value = state.edges
    edgesLoaded.value = true
    groups.value = state.groups
    renderProfiles.value = state.render_profiles
    voiceBindings.value = state.voice_bindings
    sessionResourcesLoaded.value = true
    currentCheckpoint.value = validCheckpoint
    checkpointWorkingSnapshot.value = validCheckpoint ? state.checkpoint_working_snapshot : null
    playbackCoverage.value = state.playback_coverage
    runtimeState.installRecoverableCheckpoint(validCheckpoint)
  }

  async function discoverSession() {
    const requestEpoch = ++discoverSessionEpoch
    formalStateEpoch.value += 1
    try {
      const state = await getEditorState()
      if (requestEpoch !== discoverSessionEpoch) {
        return
      }
      stateRevision.value = state.state_revision
      editorProjectId.value = state.project_id
      editorWorkspaceId.value = state.workspace_id
      const data = state.snapshot
      if (snapshot.value?.document_id && snapshot.value.document_id !== data.document_id) {
        runtimeState.resetSessionRuntime()
      }

      if (state.session_status === 'initializing' && data.active_job) {
        applySnapshotMeta(data)
        formalStateStatus.value = 'idle'
        clearFormalResources()
        runtimeState.trackJob(data.active_job, { initialRendering: true })
      } else if (state.session_status === 'ready') {
        if (
          data.active_job &&
          !['completed', 'failed', 'paused', 'cancelled_partial'].includes(data.active_job.status) &&
          runtimeState.currentRenderJob.value?.job_id !== data.active_job.job_id
        ) {
          runtimeState.trackJob(data.active_job)
        }
        applyEditorStateBundle(state)
        syncDraftRevisionFromSnapshot(state.snapshot)
        formalStateStatus.value = 'ready'
      } else if (state.session_status === 'empty') {
        resetSessionState()
      } else {
        applySnapshotMeta(data)
        formalStateStatus.value = 'idle'
        clearFormalResources()
      }
    } catch (err) {
      if (requestEpoch !== discoverSessionEpoch) {
        return
      }
      if (extractStatusCode(err) === 404) {
        resetSessionState()
      } else {
        sessionStatus.value = 'failed'
      }
    }
  }

  async function initialize(params: InitializeRequest): Promise<RenderJobResponse | null> {
    try {
      lastInitParams.value = params
      sessionStatus.value = 'initializing'
      const response = await initializeSession(params)
      runtimeState.trackJob(response, { initialRendering: true })
      return response
    } catch (err) {
      sessionStatus.value = 'failed'
      console.error(err)
      return null
    }
  }

  async function refreshSnapshot() {
    const data = await getSnapshot()
    applySnapshotMeta(data)
    if (sessionStatus.value === 'ready') {
      syncDraftRevisionFromSnapshot(data)
      return
    }

    if (sessionStatus.value === 'empty') {
      resetSessionState()
    } else {
      formalStateStatus.value = 'idle'
      clearFormalResources()
    }
  }

  async function refreshTimeline() {
    await refreshFormalSessionState()
  }

  async function refreshFormalSessionState() {
    const requestEpoch = formalStateEpoch.value + 1
    formalStateEpoch.value = requestEpoch
    formalStateStatus.value = 'refreshing'

    try {
      const state = await getEditorState()
      if (requestEpoch !== formalStateEpoch.value) {
        return buildCurrentFormalSessionResult()
      }

      const nextStatus = state.session_status || 'empty'
      stateRevision.value = state.state_revision
      editorProjectId.value = state.project_id
      editorWorkspaceId.value = state.workspace_id

      if (nextStatus !== 'ready') {
        applySnapshotMeta(state.snapshot)
        if (nextStatus === 'empty') {
          resetSessionState()
        } else {
          clearFormalResources()
          formalStateStatus.value = 'idle'
        }
        return buildCurrentFormalSessionResult()
      }

      applyEditorStateBundle(state)
      syncDraftRevisionFromSnapshot(state.snapshot)
      formalStateStatus.value = 'ready'
      return buildCurrentFormalSessionResult()
    } catch (error) {
      if (requestEpoch === formalStateEpoch.value) {
        formalStateStatus.value = 'error'
      }
      throw error
    }
  }

  async function clearSession() {
    const documentIdToClear = snapshot.value?.document_id ?? segments.value[0]?.document_id ?? null
    await deleteSession()
    if (documentIdToClear) {
      workspaceDraftPersistence.clearSnapshot(documentIdToClear)
    }
    resetSessionState()
  }

  async function endSession(target?: {
    nextInputText: string
    nextInputSource: EndSessionInputSource
  }) {
    await clearSession()

    if (!target) {
      return
    }

    if (target.nextInputSource === 'applied_text') {
      inputDraft.backfillFromAppliedText(target.nextInputText)
      return
    }

    if (target.nextInputSource === 'input_handoff') {
      inputDraft.handoffFromWorkspace(target.nextInputText)
      return
    }

    inputDraft.setText(target.nextInputText)
  }

  function syncFromEditorState(state: EditorStateResponse) {
    stateRevision.value = state.state_revision
    editorProjectId.value = state.project_id
    editorWorkspaceId.value = state.workspace_id
    const nextStatus = state.session_status || 'empty'
    if (nextStatus === 'ready') {
      applyEditorStateBundle(state)
      formalStateStatus.value = 'ready'
      return
    }
    if (nextStatus === 'empty') {
      const { setTimeline } = useTimeline()
      sessionStatus.value = 'empty'
      snapshot.value = null
      documentVersion.value = null
      activeJob.value = null
      clearFormalResources()
      setTimeline(null)
      formalStateStatus.value = 'idle'
      return
    }
    applySnapshotMeta(state.snapshot)
    clearFormalResources()
    formalStateStatus.value = 'idle'
  }

  return {
    sessionStatus,
    snapshot,
    sourceText,
    sessionInitialText,
    appliedText,
    timeline,
    documentVersion,
    activeJob,
    sourceDraftRevision,
    lastInitParams,
    segments,
    segmentsLoaded,
    edges,
    edgesLoaded,
    groups,
    renderProfiles,
    voiceBindings,
    sessionResourcesLoaded,
    formalStateStatus,
    isFormalStateRefreshing: computed(() => formalStateStatus.value === 'refreshing'),
    formalStateEpoch,
    stateRevision,
    editorProjectId,
    editorWorkspaceId,
    currentCheckpoint,
    checkpointWorkingSnapshot,
    playbackCoverage,

    discoverSession,
    initialize,
    refreshSnapshot,
    refreshTimeline,
    refreshFormalSessionState,
    syncFromEditorState,
    backfillInputDraftFromAppliedText,
    rememberSessionInitialText,
    endSession,
    clearSession,
    resetSessionState,
  }
}
