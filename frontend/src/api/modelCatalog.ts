import http from "./http";

export interface PresetDefaults {
  speed?: number;
  top_k?: number;
  top_p?: number;
  temperature?: number;
  noise_scale?: number;
  pause_length?: number;
  [key: string]: number | undefined;
}

export interface ModelCatalogModel {
  model_id: string;
  model_revision: string;
  source?: "builtin" | "external" | "managed";
  gpt_path_hint: string;
  sovits_path_hint: string;
  gpt_content_sha256?: string;
  sovits_content_sha256?: string;
  version_status: string;
  capabilities?: string[];
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ExternalModelImportPayload {
  model_id: string;
  gpt_path: string;
  sovits_path: string;
  capabilities?: string[];
}

export interface ModelPreset {
  preset_id: string;
  preset_revision: string;
  metadata_revision?: number;
  model_id: string;
  model_revision: string;
  source?: "builtin" | "managed" | "external";
  is_default?: boolean;
  name?: string;
  emotion_label?: string | null;
  speaker_reference_audio_path?: string;
  speaker_reference_audio_sha256?: string;
  speaker_reference_text?: string;
  speaker_reference_language?: string;
  speaker_audio_duration_ms?: number | null;
  speaker_audio_sample_rate?: number | null;
  speaker_audio_channels?: number | null;
  defaults?: PresetDefaults;
  status?: "ready" | "missing" | "invalid";
  speaker_audio_url?: string | null;
}

export interface CatalogTreeItem {
  model: ModelCatalogModel;
  presets: ModelPreset[];
}

export interface PresetCreatePayload {
  preset_id?: string;
  name: string;
  speaker_reference_text: string;
  speaker_reference_language: string;
  emotion_label?: string | null;
  defaults?: Record<string, number>;
  is_default?: boolean;
  audio_file?: File;
  speaker_reference_audio_path?: string;
}

export interface PresetPatchPayload {
  name?: string;
  speaker_reference_text?: string;
  speaker_reference_language?: string;
  emotion_label?: string | null;
  defaults?: Record<string, number>;
  is_default?: boolean;
  audio_file?: File;
  speaker_reference_audio_path?: string;
}

export function extractCatalogError(error: unknown): {
  code: string | null;
  message: string;
} {
  if (error && typeof error === "object") {
    const rec = error as {
      response?: {
        data?: {
          error?: { code?: unknown; message?: unknown };
          detail?: unknown;
        };
      };
      message?: unknown;
    };
    const apiErr = rec.response?.data?.error;
    if (apiErr && typeof apiErr === "object") {
      return {
        code: typeof apiErr.code === "string" ? apiErr.code : null,
        message:
          typeof apiErr.message === "string"
            ? apiErr.message
            : "模型预设请求失败",
      };
    }
    if (typeof rec.response?.data?.detail === "string") {
      return { code: null, message: rec.response.data.detail };
    }
    if (typeof rec.message === "string" && rec.message) {
      return { code: null, message: rec.message };
    }
  }
  return { code: null, message: "模型预设请求失败" };
}

export async function getModelCatalogTree(): Promise<CatalogTreeItem[]> {
  const { data } = await http.get<CatalogTreeItem[]>("/v1/model-catalog/tree");
  return data;
}

export async function listModelPresets(modelId: string): Promise<ModelPreset[]> {
  const { data } = await http.get<ModelPreset[]>(
    `/v1/models/${encodeURIComponent(modelId)}/presets`,
  );
  return data;
}

export function getPresetAudioUrl(modelId: string, presetId: string): string {
  const base = (http.defaults.baseURL ?? "").replace(/\/$/, "");
  return `${base}/v1/models/${encodeURIComponent(modelId)}/presets/${encodeURIComponent(presetId)}/audio`;
}

export async function createModelPreset(
  modelId: string,
  payload: PresetCreatePayload,
): Promise<ModelPreset> {
  const form = new FormData();
  form.append("name", payload.name);
  form.append("speaker_reference_text", payload.speaker_reference_text);
  form.append("speaker_reference_language", payload.speaker_reference_language);
  if (payload.preset_id) form.append("preset_id", payload.preset_id);
  if (payload.emotion_label != null && payload.emotion_label.trim() !== "") {
    form.append("emotion_label", payload.emotion_label.trim());
  }
  if (payload.defaults) {
    form.append("defaults_json", JSON.stringify(payload.defaults));
  }
  if (payload.is_default !== undefined) {
    form.append("is_default", String(payload.is_default));
  }
  if (payload.audio_file) {
    form.append("audio_file", payload.audio_file);
  } else if (payload.speaker_reference_audio_path) {
    form.append("speaker_reference_audio_path", payload.speaker_reference_audio_path);
  }

  const { data } = await http.post<ModelPreset>(
    `/v1/models/${encodeURIComponent(modelId)}/presets`,
    form,
    { headers: { "Content-Type": "multipart/form-data" } },
  );
  return data;
}

export async function updateModelPreset(
  modelId: string,
  presetId: string,
  payload: PresetPatchPayload,
): Promise<ModelPreset> {
  const form = new FormData();
  if (payload.name !== undefined) form.append("name", payload.name);
  if (payload.speaker_reference_text !== undefined) {
    form.append("speaker_reference_text", payload.speaker_reference_text);
  }
  if (payload.speaker_reference_language !== undefined) {
    form.append("speaker_reference_language", payload.speaker_reference_language);
  }
  if (payload.emotion_label !== undefined) {
    form.append("emotion_label", payload.emotion_label ?? "");
  }
  if (payload.defaults !== undefined) {
    form.append("defaults_json", JSON.stringify(payload.defaults));
  }
  if (payload.is_default !== undefined) {
    form.append("is_default", String(payload.is_default));
  }
  if (payload.audio_file) {
    form.append("audio_file", payload.audio_file);
  } else if (payload.speaker_reference_audio_path !== undefined) {
    form.append("speaker_reference_audio_path", payload.speaker_reference_audio_path);
  }

  const { data } = await http.patch<ModelPreset>(
    `/v1/models/${encodeURIComponent(modelId)}/presets/${encodeURIComponent(presetId)}`,
    form,
    { headers: { "Content-Type": "multipart/form-data" } },
  );
  return data;
}

export async function deleteModelPreset(
  modelId: string,
  presetId: string,
): Promise<{ status: string; preset_id: string }> {
  const { data } = await http.delete<{ status: string; preset_id: string }>(
    `/v1/models/${encodeURIComponent(modelId)}/presets/${encodeURIComponent(presetId)}`,
  );
  return data;
}

export async function prewarmModelPreset(
  modelId: string,
  presetId: string,
): Promise<void> {
  await http.post(
    `/v1/models/${encodeURIComponent(modelId)}/presets/${encodeURIComponent(presetId)}/prewarm`,
  );
}

/**
 * 外部路径引用导入：只记录权重绝对路径，不复制文件。
 */
export async function importExternalModel(
  payload: ExternalModelImportPayload,
): Promise<ModelCatalogModel> {
  const { data } = await http.post<ModelCatalogModel>(
    "/v1/models/import",
    payload,
  );
  return data;
}

/**
 * 托管导入：把 GPT/SoVITS 权重复制进用户数据目录。
 */
export async function importManagedModel(
  modelId: string,
  gptFile: File,
  sovitsFile: File,
): Promise<ModelCatalogModel> {
  const form = new FormData();
  form.append("model_id", modelId);
  form.append("gpt_file", gptFile);
  form.append("sovits_file", sovitsFile);
  const { data } = await http.post<ModelCatalogModel>(
    "/v1/models/import-managed",
    form,
    { headers: { "Content-Type": "multipart/form-data" } },
  );
  return data;
}

/**
 * 重定位外部模型权重路径（内容 revision 必须保持一致）。
 */
export async function relocateExternalModel(
  modelId: string,
  payload: { gpt_path: string; sovits_path: string },
): Promise<ModelCatalogModel> {
  const { data } = await http.patch<ModelCatalogModel>(
    `/v1/models/${encodeURIComponent(modelId)}`,
    {
      model_id: modelId,
      gpt_path: payload.gpt_path,
      sovits_path: payload.sovits_path,
    },
  );
  return data;
}

export async function deleteModel(
  modelId: string,
): Promise<{ status: string; model_id: string }> {
  const { data } = await http.delete<{ status: string; model_id: string }>(
    `/v1/models/${encodeURIComponent(modelId)}`,
  );
  return data;
}
