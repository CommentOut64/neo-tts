import { computed, ref } from "vue";
import {
  clearSystemCaches,
  getAppPreferences,
  getDiagnostics,
  updateAppPreferences,
} from "@/api/preferences";
import { getModelLoading, setModelLoading, type ModelLoadingState } from "@/api/system";
import {
  getProjectLibraryConfig,
  updateProjectLibraryConfig,
} from "@/api/projects";
import type {
  AppPreferencesPatch,
  AppPreferencesResponse,
  CacheClearResponse,
  DiagnosticsResponse,
  LocalAppPreferences,
  RuntimePreferences,
  TextDefaults,
  NewProjectDefaults,
  ProjectNamingRule,
  ExportNamingRules,
} from "@/types/preferences";
import type {
  ProjectLibraryConfigResponse,
  ProjectLibraryConfigUpdateBody,
} from "@/types/projects";

const LOCAL_STORAGE_KEY = "neo-tts-local-app-preferences";

const localPreferences = ref<LocalAppPreferences>(readLocalPreferences());
const preferences = ref<AppPreferencesResponse | null>(null);
const libraryConfig = ref<ProjectLibraryConfigResponse | null>(null);
const modelLoading = ref<ModelLoadingState | null>(null);
const diagnostics = ref<DiagnosticsResponse | null>(null);
const isLoading = ref(false);
const loadError = ref<string | null>(null);
const savingKeys = ref<Set<string>>(new Set());
const saveErrors = ref<Record<string, string>>({});
let loadPromise: Promise<void> | null = null;
let loadSequence = 0;
let saveQueue: Promise<void> = Promise.resolve();
let preferencesEpoch = 0;

function readLocalPreferences(): LocalAppPreferences {
  try {
    const raw = localStorage.getItem(LOCAL_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<LocalAppPreferences>;
      return {
        parameterPanelDefaultExpanded:
          parsed.parameterPanelDefaultExpanded !== false,
        autoCheckUpdate: parsed.autoCheckUpdate !== false,
      };
    }
  } catch {
    // Ignore malformed local preferences and fall back to defaults.
  }
  return {
    parameterPanelDefaultExpanded: true,
    autoCheckUpdate: true,
  };
}

function writeLocalPreferences(next: LocalAppPreferences): void {
  localPreferences.value = next;
  try {
    localStorage.setItem(LOCAL_STORAGE_KEY, JSON.stringify(next));
  } catch {
    // Storage quota/private mode failures should not break settings UI.
  }
}

function markSaving(key: string, saving: boolean): void {
  const next = new Set(savingKeys.value);
  if (saving) next.add(key);
  else next.delete(key);
  savingKeys.value = next;
}

function setSaveError(key: string, message: string | null): void {
  const next = { ...saveErrors.value };
  if (message) next[key] = message;
  else delete next[key];
  saveErrors.value = next;
}

async function loadAll(force = false): Promise<void> {
  if (loadPromise && !force) return loadPromise;
  isLoading.value = true;
  loadError.value = null;
  const loadId = ++loadSequence;
  const loadEpoch = preferencesEpoch;
  loadPromise = (async () => {
    try {
      const [appPrefs, library, loading] = await Promise.all([
        getAppPreferences(),
        getProjectLibraryConfig(),
        getModelLoading(),
      ]);
      if (loadSequence !== loadId) return;
      if (preferencesEpoch === loadEpoch) {
        preferences.value = appPrefs;
      }
      libraryConfig.value = library;
      modelLoading.value = loading;
      try {
        const nextDiagnostics = await getDiagnostics();
        if (loadSequence === loadId) {
          diagnostics.value = nextDiagnostics;
        }
      } catch {
        if (loadSequence === loadId) {
          diagnostics.value = null;
        }
      }
    } catch (error) {
      if (loadSequence === loadId) {
        loadError.value = error instanceof Error ? error.message : String(error);
      }
    } finally {
      if (loadSequence === loadId) {
        isLoading.value = false;
      }
    }
  })();
  return loadPromise;
}

async function refreshDiagnostics(): Promise<void> {
  try {
    diagnostics.value = await getDiagnostics();
  } catch {
    // Diagnostics is supplementary; leave the previous snapshot rather than
    // blocking settings pages.
  }
}

async function saveAppPatch(key: string, patch: AppPreferencesPatch): Promise<boolean> {
  markSaving(key, true);
  setSaveError(key, null);
  const run = saveQueue.then(async () => {
    preferencesEpoch += 1;
    preferences.value = await updateAppPreferences(patch);
    await refreshDiagnostics();
  });
  saveQueue = run.catch(() => {});
  try {
    await run;
    return true;
  } catch (error) {
    setSaveError(key, error instanceof Error ? error.message : String(error));
    return false;
  } finally {
    markSaving(key, false);
  }
}

async function saveTextDefaults(next: TextDefaults): Promise<boolean> {
  return saveAppPatch("text_defaults", { text_defaults: next });
}

async function saveNewProjectDefaults(next: NewProjectDefaults): Promise<boolean> {
  return saveAppPatch("new_project_defaults", { new_project_defaults: next });
}

async function saveProjectNaming(next: ProjectNamingRule): Promise<boolean> {
  return saveAppPatch("project_naming", { project_naming: next });
}

async function saveExportNaming(next: ExportNamingRules): Promise<boolean> {
  return saveAppPatch("export_naming", { export_naming: next });
}

async function saveRuntime(next: RuntimePreferences): Promise<boolean> {
  return saveAppPatch("runtime", { runtime: next });
}

async function saveLibraryConfig(
  body: ProjectLibraryConfigUpdateBody,
): Promise<boolean> {
  markSaving("library_config", true);
  setSaveError("library_config", null);
  try {
    const response = await updateProjectLibraryConfig(body);
    libraryConfig.value = response;
    return true;
  } catch (error) {
    setSaveError("library_config", error instanceof Error ? error.message : String(error));
    return false;
  } finally {
    markSaving("library_config", false);
  }
}

async function saveModelLoading(modelId: string | null): Promise<boolean> {
  markSaving("model_loading", true);
  setSaveError("model_loading", null);
  try {
    modelLoading.value = await setModelLoading(modelId);
    return true;
  } catch (error) {
    setSaveError("model_loading", error instanceof Error ? error.message : String(error));
    return false;
  } finally {
    markSaving("model_loading", false);
  }
}

async function clearCaches(): Promise<CacheClearResponse> {
  return clearSystemCaches();
}

function updateLocal<K extends keyof LocalAppPreferences>(
  key: K,
  value: LocalAppPreferences[K],
): void {
  writeLocalPreferences({ ...localPreferences.value, [key]: value });
}

export function useAppSettings() {
  return {
    localPreferences,
    preferences,
    libraryConfig,
    modelLoading,
    diagnostics,
    isLoading,
    loadError,
    savingKeys,
    saveErrors,
    saveErrorFor: (key: string) => saveErrors.value[key] ?? null,
    isSaving: (key: string) => savingKeys.value.has(key),
    loadAll,
    refreshDiagnostics,
    saveTextDefaults,
    saveNewProjectDefaults,
    saveProjectNaming,
    saveExportNaming,
    saveRuntime,
    saveLibraryConfig,
    saveModelLoading,
    clearCaches,
    updateLocal,
    runtimeEffective: computed(() => preferences.value?.runtime_effective ?? diagnostics.value?.runtime_effective ?? null),
  };
}
