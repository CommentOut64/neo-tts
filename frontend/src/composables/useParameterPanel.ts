import { computed, ref } from "vue";
import { ElMessage } from "element-plus";

import {
  deleteModelPreset,
  getModelCatalogTree,
  type CatalogTreeItem,
} from "@/api/modelCatalog";
import { useErrorPresenter } from "@/composables/useErrorPresenter";
import { formatAppError } from "@/utils/appError";
import {
  pickDefaultPreset,
  resolvePresetsForModel,
} from "@/features/modelPresetTree";
import {
  MIXED_VALUE,
  type ResolvedParameterPanelValues,
  type ResolvedReferenceState,
} from "@/components/workspace/parameter-panel/resolveEffectiveParameters";
import {
  resolveParameterScope,
  type ParameterPanelScopeContext,
} from "@/components/workspace/parameter-panel/resolveParameterScope";
import { useWorkspaceEditor } from "@/composables/useWorkspaceEditor";
import { resolveBindingReferenceState } from "@/features/reference-binding";
import type {
  EdgeUpdateBody,
  ReferenceAudioUploadResponse,
  ReferenceBindingOverride,
  ReferenceBindingOverridePatch,
  RenderProfile,
  RenderProfilePatch,
  VoiceBinding,
  VoiceBindingPatch,
} from "@/types/editSession";
import type { VoiceProfile } from "@/types/tts";
import type { CommittedBaseline, WorkingSegment } from "@/types/workspaceEditor";
import { edgePairKey } from "@/utils/workspaceDocKernel";

export type ParameterPanelResolvedStatus = "ready" | "resolving" | "unresolved";
type ReferenceFieldKey =
  | "reference_audio_path"
  | "reference_text"
  | "reference_language";

const availableVoices = ref<VoiceProfile[]>([]);
const isResolvingVoice = ref(false);
const referenceSourceIntent = ref<"preset" | "custom" | null>(null);
const presetTree = ref<CatalogTreeItem[]>([]);
const isLoadingPresetTree = ref(false);
const presetTreeError = ref<string | null>(null);

function isMixedValue(value: unknown): value is typeof MIXED_VALUE {
  return value === MIXED_VALUE;
}

function isConcreteString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

function buildEmptyReferenceState(): ResolvedReferenceState {
  return {
    source: "preset",
    reference_scope: "voice_preset",
    binding_key: null,
    reference_identity: null,
    session_reference_asset_id: null,
    reference_audio_fingerprint: null,
    reference_audio_path: null,
    reference_text: null,
    reference_text_fingerprint: null,
    reference_language: null,
    preset_audio_path: null,
    preset_text: null,
    preset_language: null,
  };
}

function buildEmptyResolvedValues(): ResolvedParameterPanelValues {
  return {
    renderProfile: {
      speed: null,
      top_k: null,
      top_p: null,
      temperature: null,
      noise_scale: null,
    },
    voiceBinding: {
      voice_id: null,
      model_key: null,
      sovits_path: null,
      gpt_path: null,
    },
    edge: null,
    reference: buildEmptyReferenceState(),
  };
}

function applyReferenceOverrideToProfile(
  profile: RenderProfile | null,
  overridePatch: ReferenceBindingOverridePatch | null | undefined,
): RenderProfile | null {
  if (!profile || !overridePatch) return profile;
  const nextOverrides: Record<string, ReferenceBindingOverride> = {
    ...(profile.reference_overrides_by_binding ?? {}),
  };
  if (overridePatch.operation === "clear") {
    delete nextOverrides[overridePatch.binding_key];
  } else {
    nextOverrides[overridePatch.binding_key] = {
      session_reference_asset_id: overridePatch.session_reference_asset_id ?? null,
      reference_identity: overridePatch.reference_identity ?? null,
      reference_audio_fingerprint: overridePatch.reference_audio_fingerprint ?? null,
      reference_audio_path: overridePatch.reference_audio_path ?? null,
      reference_text: overridePatch.reference_text ?? null,
      reference_text_fingerprint: overridePatch.reference_text_fingerprint ?? null,
      reference_language: overridePatch.reference_language ?? null,
    };
  }
  return {
    ...profile,
    reference_overrides_by_binding: nextOverrides,
  };
}

function resolveSegmentEffectiveProfile(
  baseline: CommittedBaseline,
  seg: WorkingSegment,
): RenderProfile | null {
  let baseProfile: RenderProfile | null = null;
  if (!seg.clearRenderProfileOverride && seg.renderProfileId && baseline.renderProfilesById[seg.renderProfileId]) {
    baseProfile = baseline.renderProfilesById[seg.renderProfileId];
  } else if (seg.groupId) {
    const group = baseline.groupsById[seg.groupId];
    if (group?.render_profile_id && baseline.renderProfilesById[group.render_profile_id]) {
      baseProfile = baseline.renderProfilesById[group.render_profile_id];
    }
  }
  if (!baseProfile && baseline.defaultRenderProfileId) {
    baseProfile = baseline.renderProfilesById[baseline.defaultRenderProfileId] ?? null;
  }
  if (!baseProfile) return null;

  const patch = seg.renderProfileOverride;
  if (!patch) return baseProfile;
  const withRef = applyReferenceOverrideToProfile(baseProfile, patch.reference_override) ?? baseProfile;
  return {
    ...withRef,
    ...(patch.speed !== undefined && patch.speed !== null ? { speed: patch.speed } : {}),
    ...(patch.top_k !== undefined && patch.top_k !== null ? { top_k: patch.top_k } : {}),
    ...(patch.top_p !== undefined && patch.top_p !== null ? { top_p: patch.top_p } : {}),
    ...(patch.temperature !== undefined && patch.temperature !== null ? { temperature: patch.temperature } : {}),
    ...(patch.noise_scale !== undefined && patch.noise_scale !== null ? { noise_scale: patch.noise_scale } : {}),
  };
}

function resolveSegmentEffectiveBinding(
  baseline: CommittedBaseline,
  seg: WorkingSegment,
): VoiceBinding | null {
  let baseBinding: VoiceBinding | null = null;
  if (!seg.clearBindingOverride && seg.voiceBindingId && baseline.voiceBindingsById[seg.voiceBindingId]) {
    baseBinding = baseline.voiceBindingsById[seg.voiceBindingId];
  } else if (seg.groupId) {
    const group = baseline.groupsById[seg.groupId];
    if (group?.voice_binding_id && baseline.voiceBindingsById[group.voice_binding_id]) {
      baseBinding = baseline.voiceBindingsById[group.voice_binding_id];
    }
  }
  if (!baseBinding && baseline.defaultVoiceBindingId) {
    baseBinding = baseline.voiceBindingsById[baseline.defaultVoiceBindingId] ?? null;
  }
  if (!baseBinding) return null;

  const patch = seg.bindingOverride;
  if (!patch) return baseBinding;
  return {
    ...baseBinding,
    ...(patch.voice_id ? { voice_id: patch.voice_id } : {}),
    ...(patch.model_key ? { model_key: patch.model_key } : {}),
    ...(patch.model_id !== undefined ? { model_id: patch.model_id } : {}),
    ...(patch.model_revision !== undefined ? { model_revision: patch.model_revision ?? undefined } : {}),
    ...(patch.preset_id !== undefined ? { preset_id: patch.preset_id } : {}),
    ...(patch.preset_revision !== undefined ? { preset_revision: patch.preset_revision ?? undefined } : {}),
    ...(patch.gpt_path !== undefined ? { gpt_path: patch.gpt_path } : {}),
    ...(patch.sovits_path !== undefined ? { sovits_path: patch.sovits_path } : {}),
  };
}

function mergeField<T>(values: Array<T | null | undefined>): T | typeof MIXED_VALUE | null {
  if (values.length === 0) return null;
  const first = values[0] ?? null;
  for (let i = 1; i < values.length; i += 1) {
    const cur = values[i] ?? null;
    if (cur !== first) return MIXED_VALUE;
  }
  return first;
}

function toResolvedReferenceState(
  state: ReturnType<typeof resolveBindingReferenceState>,
  sourceOverride: "preset" | "custom" | null,
): ResolvedReferenceState {
  const effectiveSource = sourceOverride ?? state.source;
  return {
    source: effectiveSource,
    reference_scope: effectiveSource === "custom" ? "session_override" : "voice_preset",
    binding_key: state.binding_key,
    reference_identity: state.reference_identity,
    session_reference_asset_id: state.session_reference_asset_id,
    reference_audio_fingerprint: state.reference_audio_fingerprint,
    reference_audio_path:
      effectiveSource === "custom" ? state.reference_audio_path : state.preset_audio_path,
    reference_text:
      effectiveSource === "custom" ? state.reference_text : state.preset_text,
    reference_text_fingerprint: state.reference_text_fingerprint,
    reference_language:
      effectiveSource === "custom" ? state.reference_language : state.preset_language,
    preset_audio_path: state.preset_audio_path,
    preset_text: state.preset_text,
    preset_language: state.preset_language,
  };
}

function setVoices(voices: VoiceProfile[]) {
  availableVoices.value = [...voices];
}

export function useParameterPanel() {
  const editor = useWorkspaceEditor();
  const { presentError } = useErrorPresenter();

  async function loadPresetTree(force = false): Promise<void> {
    if (isLoadingPresetTree.value) return;
    if (!force && presetTree.value.length > 0) return;
    isLoadingPresetTree.value = true;
    presetTreeError.value = null;
    try {
      const nextTree = await getModelCatalogTree();
      presetTree.value = nextTree;
      editor.reconcileWorkingPresetsWithCatalog(nextTree);
    } catch (error) {
      presetTreeError.value = formatAppError(error).title;
      presentError(error, { operation: "加载预设列表", surface: "toast" });
    } finally {
      isLoadingPresetTree.value = false;
    }
  }

  function refreshPresetTree(tree: CatalogTreeItem[]) {
    presetTree.value = tree;
    editor.reconcileWorkingPresetsWithCatalog(tree);
  }

  function applyPresetDefaultsToCurrentScope(
    defaults: Record<string, unknown>,
    historyLabel: string,
  ) {
    const patch: RenderProfilePatch = {};
    for (const key of ["speed", "top_k", "top_p", "temperature", "noise_scale"] as const) {
      const value = defaults[key];
      if (typeof value === "number" && Number.isFinite(value)) {
        patch[key] = value;
      }
    }
    const hasProfilePatch = Object.keys(patch).length > 0;
    if (scopeContext.value.scope === "session") {
      const pauseLength =
        typeof defaults.pause_length === "number" && Number.isFinite(defaults.pause_length)
          ? defaults.pause_length
          : undefined;
      if (!hasProfilePatch && pauseLength === undefined) return false;
      return editor.patchProjectDefaults(
        {
          ...(hasProfilePatch ? { renderProfilePatch: patch } : {}),
          ...(pauseLength !== undefined ? { defaultPauseDurationSeconds: pauseLength } : {}),
        },
        { historyLabel },
      );
    }
    if (scopeContext.value.scope === "segment" || scopeContext.value.scope === "batch") {
      if (!hasProfilePatch) return false;
      return editor.patchSegmentsConfig(
        scopeContext.value.segmentIds,
        { renderProfilePatch: patch },
        { historyLabel },
      );
    }
    return false;
  }

   const scopeContext = computed<ParameterPanelScopeContext>(() => {
    const sel = editor.selection.value;
    if (sel.kind === "edge") {
      return resolveParameterScope({ selectedSegmentIds: new Set(), selectedEdgeId: sel.edgeKey });
    }
    if (sel.kind === "segments") {
      return resolveParameterScope({ selectedSegmentIds: new Set(sel.uids), selectedEdgeId: null });
    }
    return resolveParameterScope({ selectedSegmentIds: new Set(), selectedEdgeId: null });
  });

  const resolvedStatus = computed<ParameterPanelResolvedStatus>(() => {
    if (!editor.baseline.value) return "unresolved";
    if (scopeContext.value.scope === "edge") {
      const key = scopeContext.value.edgeId;
      const found = editor.edges.value.some((e) => edgePairKey(e.leftUid, e.rightUid) === key);
      return found ? "ready" : "unresolved";
    }
    return "ready";
  });

  const displayValues = computed<ResolvedParameterPanelValues>(() => {
    const base = editor.baseline.value;
    if (!base) return buildEmptyResolvedValues();

    const scope = scopeContext.value;
    if (scope.scope === "edge") {
      const edge = editor.edges.value.find(
        (e) => edgePairKey(e.leftUid, e.rightUid) === scope.edgeId,
      );
      return {
        ...buildEmptyResolvedValues(),
        edge: edge
          ? {
              pause_duration_seconds: edge.pauseDurationSeconds,
              boundary_strategy: edge.boundaryStrategy,
              boundary_strategy_locked: edge.boundaryStrategyLocked,
              effective_boundary_strategy: edge.effectiveBoundaryStrategy ?? edge.boundaryStrategy,
            }
          : null,
      };
    }

    if (scope.scope === "session") {
      const baseDefaultProfile = base.defaultRenderProfileId
        ? base.renderProfilesById[base.defaultRenderProfileId] ?? null
        : null;
      const baseDefaultBinding = base.defaultVoiceBindingId
        ? base.voiceBindingsById[base.defaultVoiceBindingId] ?? null
        : null;
      const dp = editor.projectDefaults.value.renderProfilePatch;
      const db = editor.projectDefaults.value.voiceBindingPatch;

      const voiceId = db.voice_id ?? baseDefaultBinding?.voice_id ?? null;
      const modelKey = db.model_key ?? baseDefaultBinding?.model_key ?? null;
      const effectiveProfile = applyReferenceOverrideToProfile(baseDefaultProfile, dp.reference_override);
      const refState = resolveBindingReferenceState({
        binding: {
          voice_id: isConcreteString(voiceId) ? voiceId : "",
          model_key: isConcreteString(modelKey) ? modelKey : "",
        },
        profile: effectiveProfile,
        voices: availableVoices.value,
      });

      return {
        renderProfile: {
          speed: dp.speed ?? baseDefaultProfile?.speed ?? null,
          top_k: dp.top_k ?? baseDefaultProfile?.top_k ?? null,
          top_p: dp.top_p ?? baseDefaultProfile?.top_p ?? null,
          temperature: dp.temperature ?? baseDefaultProfile?.temperature ?? null,
          noise_scale: dp.noise_scale ?? baseDefaultProfile?.noise_scale ?? null,
        },
        voiceBinding: {
          voice_id: voiceId,
          model_key: modelKey,
          sovits_path: db.sovits_path ?? baseDefaultBinding?.sovits_path ?? null,
          gpt_path: db.gpt_path ?? baseDefaultBinding?.gpt_path ?? null,
        },
        edge: null,
        reference: toResolvedReferenceState(refState, referenceSourceIntent.value),
      };
    }

    // segment / batch 作用域
    const targetSegs = scope.segmentIds
      .map((uid) => editor.segments.value.find((s) => s.uid === uid || s.serverId === uid))
      .filter((s): s is WorkingSegment => Boolean(s));
    if (targetSegs.length === 0) return buildEmptyResolvedValues();

    const profiles = targetSegs.map((s) => resolveSegmentEffectiveProfile(base, s));
    const bindings = targetSegs.map((s) => resolveSegmentEffectiveBinding(base, s));
    const voiceId = mergeField(bindings.map((b) => b?.voice_id ?? null));
    const modelKey = mergeField(bindings.map((b) => b?.model_key ?? null));

    const firstRef = resolveBindingReferenceState({
      binding: {
        voice_id: isConcreteString(voiceId) ? voiceId : "",
        model_key: isConcreteString(modelKey) ? modelKey : "",
      },
      profile: profiles[0] ?? null,
      voices: availableVoices.value,
    });

    return {
      renderProfile: {
        speed: mergeField(profiles.map((p) => p?.speed ?? null)),
        top_k: mergeField(profiles.map((p) => p?.top_k ?? null)),
        top_p: mergeField(profiles.map((p) => p?.top_p ?? null)),
        temperature: mergeField(profiles.map((p) => p?.temperature ?? null)),
        noise_scale: mergeField(profiles.map((p) => p?.noise_scale ?? null)),
      },
      voiceBinding: {
        voice_id: voiceId,
        model_key: modelKey,
        // 段级/批量作用域也必须投影完整 catalog 身份，否则「模型 → 预设」无法回显当前选择
        model_id: mergeField(bindings.map((b) => b?.model_id ?? null)),
        model_revision: mergeField(bindings.map((b) => b?.model_revision ?? null)),
        preset_id: mergeField(bindings.map((b) => b?.preset_id ?? null)),
        preset_revision: mergeField(bindings.map((b) => b?.preset_revision ?? null)),
        sovits_path: mergeField(bindings.map((b) => b?.sovits_path ?? null)),
        gpt_path: mergeField(bindings.map((b) => b?.gpt_path ?? null)),
      },
      edge: null,
      reference: toResolvedReferenceState(firstRef, referenceSourceIntent.value),
    };
  });

  const dirtyFields = computed<ReadonlySet<string>>(() => {
    const result = new Set<string>();
    const base = editor.baseline.value;
    if (!base) return result;
    const scope = scopeContext.value;

    if (scope.scope === "edge" && scope.edgeId) {
      const edge = editor.edges.value.find((e) => edgePairKey(e.leftUid, e.rightUid) === scope.edgeId);
      if (edge && editor.derivedDiff.value.edgeDirtyByKey[scope.edgeId]) {
        const left = editor.segments.value.find((s) => s.uid === edge.leftUid);
        const right = editor.segments.value.find((s) => s.uid === edge.rightUid);
        const baseEdge =
          left?.serverId && right?.serverId
            ? base.edgesByPairKey[edgePairKey(left.serverId, right.serverId)]
            : undefined;
        if (!baseEdge || Math.abs(edge.pauseDurationSeconds - baseEdge.pauseDurationSeconds) > 1e-6) {
          result.add("edge.pause_duration_seconds");
        }
        if (!baseEdge || edge.boundaryStrategy !== baseEdge.boundaryStrategy) {
          result.add("edge.boundary_strategy");
        }
      }
      return result;
    }

    if (scope.scope === "session") {
      const dp = editor.projectDefaults.value.renderProfilePatch;
      const db = editor.projectDefaults.value.voiceBindingPatch;
      for (const key of Object.keys(dp)) {
        if (key === "reference_override") {
          result.add("reference.source");
          result.add("reference.reference_audio_path");
          result.add("reference.reference_text");
          result.add("reference.reference_language");
        } else {
          result.add(`renderProfile.${key}`);
        }
      }
      for (const key of Object.keys(db)) {
        result.add(`voiceBinding.${key}`);
      }
      return result;
    }

    for (const uid of scope.segmentIds) {
      const seg = editor.segments.value.find((s) => s.uid === uid || s.serverId === uid);
      if (!seg) continue;
      if (seg.renderProfileOverride) {
        for (const key of Object.keys(seg.renderProfileOverride)) {
          if (key === "reference_override") {
            result.add("reference.source");
            result.add("reference.reference_audio_path");
            result.add("reference.reference_text");
            result.add("reference.reference_language");
          } else {
            result.add(`renderProfile.${key}`);
          }
        }
      }
      if (seg.bindingOverride) {
        for (const key of Object.keys(seg.bindingOverride)) {
          result.add(`voiceBinding.${key}`);
        }
      }
    }
    return result;
  });

  const hasDirty = computed(() => dirtyFields.value.size > 0);
  const isSubmitting = computed(() => editor.isBusy.value);

  function updateRenderProfileField<K extends keyof RenderProfilePatch>(
    field: K,
    value: RenderProfilePatch[K],
  ) {
    const patch: RenderProfilePatch = { [field]: value };
    if (scopeContext.value.scope === "session") {
      editor.patchProjectDefaults({ renderProfilePatch: patch }, { historyLabel: "调整全局采样参数" });
    } else if (scopeContext.value.scope === "segment" || scopeContext.value.scope === "batch") {
      editor.patchSegmentsConfig(
        scopeContext.value.segmentIds,
        { renderProfilePatch: patch },
        { historyLabel: "调整段采样参数" },
      );
    }
  }

  async function selectVoice(voiceId: string) {
    if (!voiceId || !editor.canWriteLocal.value) return;
    const capturedEpoch = editor.bumpVoiceEpoch();
    const capturedScope = { ...scopeContext.value, segmentIds: [...scopeContext.value.segmentIds] };
    const voice = availableVoices.value.find((v) => v.name === voiceId) ?? null;

    isResolvingVoice.value = true;
    try {
      let modelId: string | null = null;
      let modelRevision: string | null = null;
      let presetId: string | null = null;
      let presetRevision: string | null = null;
      try {
        const tree = await getModelCatalogTree();
        const matched = tree.find(
          (item) =>
            item.model.model_id === voiceId ||
            (voice?.name && item.model.model_id === voice.name) ||
            (voice?.gpt_path && item.model.gpt_path_hint === voice.gpt_path),
        );
        if (matched) {
          modelId = matched.model.model_id;
          modelRevision = matched.model.model_revision;
          const preset = matched.presets[0] ?? null;
          if (preset) {
            presetId = preset.preset_id;
            presetRevision = preset.preset_revision;
          }
        }
      } catch {
        // 目录树不可用时回退到 voice 基本信息
      }

      if (capturedEpoch !== editor.getVoiceEpoch() || !editor.canWriteLocal.value) {
        return;
      }

      const bindingPatch: VoiceBindingPatch = {
        voice_id: voiceId,
        model_key: voiceId,
        ...(voice?.gpt_path ? { gpt_path: voice.gpt_path } : {}),
        ...(voice?.sovits_path ? { sovits_path: voice.sovits_path } : {}),
        ...(modelId && modelRevision && presetId && presetRevision
          ? {
              model_id: modelId,
              model_revision: modelRevision,
              preset_id: presetId,
              preset_revision: presetRevision,
            }
          : {}),
      };

      referenceSourceIntent.value = null;
      if (capturedScope.scope === "session") {
        editor.patchProjectDefaults(
          { voiceBindingPatch: bindingPatch },
          { historyLabel: "切换默认音色", expectedVoiceEpoch: capturedEpoch },
        );
      } else if (capturedScope.scope === "segment" || capturedScope.scope === "batch") {
        editor.patchSegmentsConfig(
          capturedScope.segmentIds,
          { voiceBindingPatch: bindingPatch },
          { historyLabel: "切换段音色", expectedVoiceEpoch: capturedEpoch },
        );
      }
    } catch (error) {
      presentError(error, { operation: "切换音色", surface: "toast" });
    } finally {
      if (capturedEpoch === editor.getVoiceEpoch()) {
        isResolvingVoice.value = false;
      }
    }
  }

  function resolveCurrentModelPreset(): {
    modelId: string | null;
    presetId: string | null;
  } {
    const vb = displayValues.value.voiceBinding;
    const rawModel = vb.model_id;
    const rawPreset = vb.preset_id;
    const rawVoice = vb.voice_id;

    let modelId =
      rawModel !== MIXED_VALUE && isConcreteString(rawModel) ? rawModel : null;
    const presetId =
      rawPreset !== MIXED_VALUE && isConcreteString(rawPreset) ? rawPreset : null;

    // 兼容旧绑定：后端历史记录可能只带 voice_id/model_key 而无 model_id，
    // 此时若 voice_id 恰好等于目录树中的模型标识，则用它回填以正确回显。
    if (!modelId && rawVoice !== MIXED_VALUE && isConcreteString(rawVoice)) {
      const matchesCatalog = presetTree.value.some(
        (item) => item.model.model_id === rawVoice,
      );
      if (matchesCatalog) modelId = rawVoice;
    }

    return { modelId, presetId };
  }

  async function selectModelPreset(modelId: string, presetId: string) {
    if (!modelId || !presetId || !editor.canWriteLocal.value) return;
    const capturedEpoch = editor.bumpVoiceEpoch();
    const capturedScope = {
      ...scopeContext.value,
      segmentIds: [...scopeContext.value.segmentIds],
    };

    isResolvingVoice.value = true;
    try {
      let tree = presetTree.value;
      if (tree.length === 0) {
        tree = await getModelCatalogTree();
        presetTree.value = tree;
      }
      const item = tree.find((entry) => entry.model.model_id === modelId) ?? null;
      if (!item) {
        ElMessage.error("未找到该模型，无法切换预设。");
        return;
      }
      const presets = resolvePresetsForModel(tree, modelId);
      const preset = presets.find((p) => p.preset_id === presetId) ?? null;
      if (!preset) {
        ElMessage.error("该预设不属于当前模型，已取消切换。");
        return;
      }
      if (capturedEpoch !== editor.getVoiceEpoch() || !editor.canWriteLocal.value) {
        return;
      }

      const bindingPatch: VoiceBindingPatch = {
        model_id: item.model.model_id,
        model_revision: item.model.model_revision,
        preset_id: preset.preset_id,
        preset_revision: preset.preset_revision,
        voice_id: item.model.model_id,
        model_key: item.model.model_id,
      };

      referenceSourceIntent.value = null;
      if (capturedScope.scope === "session") {
        editor.patchProjectDefaults(
          { voiceBindingPatch: bindingPatch },
          { historyLabel: "切换默认预设", expectedVoiceEpoch: capturedEpoch },
        );
      } else if (capturedScope.scope === "segment" || capturedScope.scope === "batch") {
        editor.patchSegmentsConfig(
          capturedScope.segmentIds,
          { voiceBindingPatch: bindingPatch },
          { historyLabel: "切换段预设", expectedVoiceEpoch: capturedEpoch },
        );
      }
    } catch (error) {
      presentError(error, { operation: "切换预设", surface: "toast" });
    } finally {
      if (capturedEpoch === editor.getVoiceEpoch()) {
        isResolvingVoice.value = false;
      }
    }
  }

  async function deletePresetInScope(modelId: string, presetId: string): Promise<boolean> {
    try {
      await deleteModelPreset(modelId, presetId);
    } catch (error) {
      presentError(error, { operation: "删除预设", surface: "toast" });
      return false;
    }
    const remaining = resolvePresetsForModel(presetTree.value, modelId).filter(
      (p) => p.preset_id !== presetId,
    );
    presetTree.value = presetTree.value.map((item) =>
      item.model.model_id === modelId
        ? { ...item, presets: remaining }
        : item,
    );
    editor.reconcileWorkingPresetsWithCatalog(presetTree.value);
    const current = resolveCurrentModelPreset();
    if (current.modelId === modelId && current.presetId === presetId) {
      const fallback = pickDefaultPreset(modelId, remaining);
      if (fallback) {
        await selectModelPreset(modelId, fallback.preset_id);
      }
    }
    return true;
  }

  function applyPresetDefaultsOfCurrentPreset(): boolean {
    const current = resolveCurrentModelPreset();
    if (!current.modelId || !current.presetId) return false;
    const preset =
      resolvePresetsForModel(presetTree.value, current.modelId).find(
        (p) => p.preset_id === current.presetId,
      ) ?? null;
    if (!preset?.defaults) return false;
    return applyPresetDefaultsToCurrentScope(
      preset.defaults as Record<string, unknown>,
      "应用预设默认参数",
    );
  }

  function applyReferenceOverridePatch(overridePatch: ReferenceBindingOverridePatch, label: string) {
    const patch: RenderProfilePatch = { reference_override: overridePatch };
    if (scopeContext.value.scope === "session") {
      editor.patchProjectDefaults({ renderProfilePatch: patch }, { historyLabel: label });
    } else if (scopeContext.value.scope === "segment" || scopeContext.value.scope === "batch") {
      editor.patchSegmentsConfig(
        scopeContext.value.segmentIds,
        { renderProfilePatch: patch },
        { historyLabel: label },
      );
    }
  }

  function resolveCurrentBindingKey(): string {
    const rawKey = displayValues.value.reference.binding_key;
    if (isConcreteString(rawKey)) return rawKey;
    const rawVoice = displayValues.value.voiceBinding.voice_id;
    return isConcreteString(rawVoice) ? rawVoice : "";
  }

  function updateReferenceSource(source: "preset" | "custom") {
    referenceSourceIntent.value = source;
    const bindingKey = resolveCurrentBindingKey();
    if (!bindingKey) return;
    if (source === "preset") {
      applyReferenceOverridePatch({ binding_key: bindingKey, operation: "clear" }, "恢复预设参考音频");
    } else {
      const refVal = displayValues.value.reference;
      applyReferenceOverridePatch(
        {
          binding_key: bindingKey,
          operation: "upsert",
          reference_audio_path: isConcreteString(refVal.reference_audio_path)
            ? refVal.reference_audio_path
            : isConcreteString(refVal.preset_audio_path)
              ? refVal.preset_audio_path
              : null,
          reference_text: isConcreteString(refVal.reference_text)
            ? refVal.reference_text
            : isConcreteString(refVal.preset_text)
              ? refVal.preset_text
              : null,
          reference_language: isConcreteString(refVal.reference_language)
            ? refVal.reference_language
            : isConcreteString(refVal.preset_language)
              ? refVal.preset_language
              : null,
        },
        "切换自定义参考音频",
      );
    }
  }

  function updateReferenceField(field: ReferenceFieldKey, value: string | null) {
    const bindingKey = resolveCurrentBindingKey();
    if (!bindingKey) return;
    referenceSourceIntent.value = "custom";
    const refVal = displayValues.value.reference;
    applyReferenceOverridePatch(
      {
        binding_key: bindingKey,
        operation: "upsert",
        reference_audio_path:
          field === "reference_audio_path"
            ? value
            : isConcreteString(refVal.reference_audio_path)
              ? refVal.reference_audio_path
              : null,
        reference_text:
          field === "reference_text"
            ? value
            : isConcreteString(refVal.reference_text)
              ? refVal.reference_text
              : null,
        reference_language:
          field === "reference_language"
            ? value
            : isConcreteString(refVal.reference_language)
              ? refVal.reference_language
              : null,
      },
      "更新参考音频配置",
    );
  }

  function applyUploadedReferenceAudio(response: ReferenceAudioUploadResponse) {
    const bindingKey = resolveCurrentBindingKey();
    if (!bindingKey) return;
    referenceSourceIntent.value = "custom";
    const refVal = displayValues.value.reference;
    applyReferenceOverridePatch(
      {
        binding_key: bindingKey,
        operation: "upsert",
        session_reference_asset_id: response.reference_asset_id,
        reference_identity: response.reference_identity,
        reference_audio_fingerprint: response.reference_audio_fingerprint,
        reference_text_fingerprint: response.reference_text_fingerprint,
        reference_audio_path: response.reference_audio_path,
        reference_text: isConcreteString(refVal.reference_text) ? refVal.reference_text : null,
        reference_language: isConcreteString(refVal.reference_language) ? refVal.reference_language : null,
      },
      "上传自定义参考音频",
    );
  }

  function updateEdgeField<K extends keyof EdgeUpdateBody>(field: K, value: EdgeUpdateBody[K]) {
    if (scopeContext.value.scope !== "edge" || !scopeContext.value.edgeId) return;
    const edge = editor.edges.value.find((e) => edgePairKey(e.leftUid, e.rightUid) === scopeContext.value.edgeId);
    if (!edge) return;
    if (field === "pause_duration_seconds" && typeof value === "number") {
      editor.patchEdge(scopeContext.value.edgeId, { pauseDurationSeconds: value });
    } else if (field === "boundary_strategy" && typeof value === "string") {
      if (edge.boundaryStrategyLocked) return;
      editor.patchEdge(scopeContext.value.edgeId, { boundaryStrategy: value });
    }
  }

  function beginParameterGesture(label?: string) {
    const resolvedLabel =
      label ??
      (scopeContext.value.scope === "session"
        ? "调整全局采样参数"
        : scopeContext.value.scope === "edge"
          ? "调整段间停顿"
          : "调整段采样参数");
    editor.beginSliderGesture(resolvedLabel);
  }

  function commitParameterGesture() {
    editor.commitSliderGesture();
  }

  function discardDraft() {
    referenceSourceIntent.value = null;
  }

  return {
    scopeContext,
    resolvedStatus,
    displayValues,
    dirtyFields,
    hasDirty,
    isSubmitting,
    isResolvingVoice,
    isMixedValue,
    presetTree,
    isLoadingPresetTree,
    presetTreeError,
    loadPresetTree,
    refreshPresetTree,
    resolveCurrentModelPreset,
    setVoices,
    beginParameterGesture,
    commitParameterGesture,
    updateRenderProfileField,
    selectVoice,
    selectModelPreset,
    deletePresetInScope,
    applyPresetDefaultsOfCurrentPreset,
    applyPresetDefaultsToCurrentScope,
    updateReferenceSource,
    updateReferenceField,
    applyUploadedReferenceAudio,
    updateEdgeField,
    discardDraft,
  };
}
