import axios from "./http";
import type {
  AppPreferencesPatch,
  AppPreferencesResponse,
  CacheClearResponse,
  DiagnosticsResponse,
  ProjectNameSuggestionRequest,
  ProjectNameSuggestionResponse,
  RuntimePreferences,
} from "@/types/preferences";

export async function getAppPreferences(): Promise<AppPreferencesResponse> {
  const { data } = await axios.get<AppPreferencesResponse>("/v1/system/app-preferences");
  return data;
}

export async function updateAppPreferences(
  patch: AppPreferencesPatch,
): Promise<AppPreferencesResponse> {
  const { data } = await axios.put<AppPreferencesResponse>(
    "/v1/system/app-preferences",
    patch,
  );
  return data;
}

export async function getRuntimePreferences(): Promise<{
  effective: Record<string, unknown>;
  preferences: RuntimePreferences;
}> {
  const { data } = await axios.get("/v1/system/runtime-preferences");
  return data;
}

export async function updateRuntimePreferences(
  preferences: RuntimePreferences,
): Promise<{
  effective: Record<string, unknown>;
  preferences: RuntimePreferences;
}> {
  const { data } = await axios.put("/v1/system/runtime-preferences", preferences);
  return data;
}

export async function getDiagnostics(): Promise<DiagnosticsResponse> {
  const { data } = await axios.get<DiagnosticsResponse>("/v1/system/diagnostics");
  return data;
}

export async function clearSystemCaches(): Promise<CacheClearResponse> {
  const { data } = await axios.post<CacheClearResponse>(
    "/v1/system/maintenance/clear-caches",
  );
  return data;
}

export async function suggestProjectFileName(
  body: ProjectNameSuggestionRequest,
): Promise<ProjectNameSuggestionResponse> {
  const { data } = await axios.post<ProjectNameSuggestionResponse>(
    "/v1/projects/suggest-name",
    body,
  );
  return data;
}
