export interface ProjectNamingRule {
  mode: "source_text" | "fixed_counter";
  fixed_name: string;
  counter_padding: number;
}

export interface ExportFileNamingRule {
  mode: "current" | "fixed_counter";
  fixed_name: string;
  counter_padding: number;
}

export interface ExportNamingRules {
  wav: ExportFileNamingRule;
  srt: ExportFileNamingRule;
}

export interface TextDefaults {
  text_language: "auto" | "zh" | "ja" | "en";
  soft_max_chars: number;
  hard_max_chars: number;
  merge_short_within_line: boolean;
}

export interface NewProjectDefaults {
  model_id: string | null;
  preset_id: string | null;
  speed: number;
  temperature: number;
  top_p: number;
  top_k: number;
  noise_scale: number;
  pause_length: number;
}

export interface RuntimePreferences {
  inference_device: "auto" | "cpu" | "cuda";
  inference_dtype: "auto" | "float32" | "float16" | "bfloat16";
  allow_tf32: boolean;
  gpu_offload_enabled: boolean;
  gpu_min_free_mb: number;
  gpu_reserve_mb_for_load: number;
}

export interface RuntimeEffectivePreferences {
  inference_device: string;
  inference_dtype: string;
  allow_tf32: boolean;
  gpu_offload_enabled: boolean;
  gpu_min_free_mb: number;
  gpu_reserve_mb_for_load: number;
  env_locked: string[];
  restart_required: boolean;
}

export interface AppPreferences {
  schema_version: 1;
  text_defaults: TextDefaults;
  new_project_defaults: NewProjectDefaults;
  project_naming: ProjectNamingRule;
  export_naming: ExportNamingRules;
  runtime: RuntimePreferences;
}

export interface AppPreferencesResponse extends AppPreferences {
  runtime_effective: RuntimeEffectivePreferences;
}

export type AppPreferencesPatch = Partial<{
  text_defaults: TextDefaults;
  new_project_defaults: NewProjectDefaults;
  project_naming: ProjectNamingRule;
  export_naming: ExportNamingRules;
  runtime: RuntimePreferences;
}>;

export interface DiagnosticsResponse {
  logs_dir: string;
  cache_entries: number;
  cache_bytes: number;
  staging_entries: number;
  preview_entries: number;
  model_loading: Record<string, unknown>;
  resources: Record<string, { path: string; exists: boolean }>;
  runtime_effective: RuntimeEffectivePreferences;
}

export interface CacheClearResponse {
  staging_removed: number;
  previews_removed: number;
  message: string;
}

export interface ProjectNameSuggestionRequest {
  target_dir: string;
  source_text: string;
  rule: ProjectNamingRule;
  existing_name?: string | null;
  is_save_as?: boolean;
}

export interface ProjectNameSuggestionResponse {
  suggested_name: string;
}

export interface LocalAppPreferences {
  parameterPanelDefaultExpanded: boolean;
  autoCheckUpdate: boolean;
}
