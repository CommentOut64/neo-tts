import type {
  InitializeRequest,
  RenderJobAcceptedResponse,
  RenderJobResponse,
  ExportJobAcceptedResponse,
  ExportJobResponse,
} from "../types/editSession";

export interface WorkspaceInitializeDraft {
  text: string;
  voiceId?: string;
  modelId?: string;
  modelRevision?: string;
  presetId?: string | null;
  presetRevision?: string;
  textLang: string;
  speed: number;
  temperature: number;
  topP: number;
  topK: number;
  noiseScale: number;
  pauseLength: number;
  refSource?: "preset" | "custom";
  refText?: string;
  refLang?: string;
  customRefFile?: File | null;
  customRefPath?: string | null;
}

export interface VoiceReferenceSource {
  refAudio?: string | null;
}

export const WORKSPACE_SEGMENT_BOUNDARY_MODE = "raw_strong_punctuation" as const;

export function buildInitializeRequest(
  draft: WorkspaceInitializeDraft,
  voice?: VoiceReferenceSource,
): InitializeRequest {
  const resolvedVoiceId = draft.voiceId || draft.modelId || "";
  const resolvedRefSource = draft.refSource ?? "preset";
  const payload: InitializeRequest = {
    raw_text: draft.text,
    text_language: draft.textLang,
    voice_id: resolvedVoiceId,
    ...(draft.modelId ? { model_id: draft.modelId } : {}),
    ...(draft.modelRevision ? { model_revision: draft.modelRevision } : {}),
    ...(draft.presetId ? { preset_id: draft.presetId } : {}),
    ...(draft.presetRevision ? { preset_revision: draft.presetRevision } : {}),
    reference_source: resolvedRefSource,
    speed: draft.speed,
    temperature: draft.temperature,
    top_p: draft.topP,
    top_k: draft.topK,
    noise_scale: draft.noiseScale,
    pause_duration_seconds: draft.pauseLength,
    segment_boundary_mode: WORKSPACE_SEGMENT_BOUNDARY_MODE,
  };

  if (resolvedRefSource === "preset" && voice?.refAudio) {
    payload.reference_audio_path = voice.refAudio;
  }

  if (resolvedRefSource === "custom" && draft.customRefPath) {
    payload.reference_audio_path = draft.customRefPath;
  }

  if (draft.refText && draft.refText.trim().length > 0) {
    payload.reference_text = draft.refText;
  }

  if (draft.refLang && draft.refLang.trim().length > 0) {
    payload.reference_language = draft.refLang;
  }

  return payload;
}

export function unwrapAcceptedRenderJob(
  response: RenderJobAcceptedResponse,
): RenderJobResponse {
  return response.job;
}

export function unwrapAcceptedExportJob(
  response: ExportJobAcceptedResponse,
): ExportJobResponse {
  return response.job;
}
