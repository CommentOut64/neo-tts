import type { CatalogTreeItem, ModelPreset } from "@/api/modelCatalog";
import type { VoiceDefaults, VoiceProfile } from "@/types/tts";
import { pickDefaultPreset } from "@/features/modelPresetTree";

const FALLBACK_DEFAULTS: VoiceDefaults = {
  speed: 1.0,
  top_k: 15,
  top_p: 1.0,
  temperature: 1.0,
  noise_scale: 0.35,
  pause_length: 0.3,
};

function toVoiceDefaults(preset: ModelPreset | null): VoiceDefaults {
  const defaults = preset?.defaults ?? {};
  return {
    speed: typeof defaults.speed === "number" ? defaults.speed : FALLBACK_DEFAULTS.speed,
    top_k: typeof defaults.top_k === "number" ? defaults.top_k : FALLBACK_DEFAULTS.top_k,
    top_p: typeof defaults.top_p === "number" ? defaults.top_p : FALLBACK_DEFAULTS.top_p,
    temperature:
      typeof defaults.temperature === "number"
        ? defaults.temperature
        : FALLBACK_DEFAULTS.temperature,
    noise_scale:
      typeof defaults.noise_scale === "number"
        ? defaults.noise_scale
        : FALLBACK_DEFAULTS.noise_scale,
    pause_length:
      typeof defaults.pause_length === "number"
        ? defaults.pause_length
        : FALLBACK_DEFAULTS.pause_length,
  };
}

/**
 * 旧工作区/旧版试听页仍以 VoiceProfile 形状消费「模型 + 参考三元组」。
 * 数据源统一改为新的 model-catalog 树（模型 + 默认预设），不再请求 /v1/voices。
 * 没有可用预设的模型无法构造旧形状，直接跳过。
 */
export function buildVoiceProfilesFromCatalog(tree: CatalogTreeItem[]): VoiceProfile[] {
  const profiles: VoiceProfile[] = [];
  for (const item of tree) {
    const preset = pickDefaultPreset(item.model.model_id, item.presets);
    if (!preset?.speaker_reference_audio_path) continue;
    profiles.push({
      name: item.model.model_id,
      gpt_path: item.model.gpt_path_hint,
      sovits_path: item.model.sovits_path_hint,
      weight_storage_mode: item.model.source === "managed" ? "managed" : "external",
      gpt_fingerprint: item.model.gpt_content_sha256 ?? "",
      sovits_fingerprint: item.model.sovits_content_sha256 ?? "",
      ref_audio: preset.speaker_reference_audio_path,
      ref_text: preset.speaker_reference_text ?? "",
      ref_lang: preset.speaker_reference_language ?? "auto",
      description: "",
      defaults: toVoiceDefaults(preset),
      managed: item.model.source === "builtin",
      created_at: item.model.created_at ?? null,
      updated_at: item.model.updated_at ?? null,
    });
  }
  return profiles;
}
