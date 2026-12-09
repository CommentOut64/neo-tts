import { ref } from "vue";

export type SettingsGroupKey =
  | "general"
  | "text"
  | "inference"
  | "storage"
  | "defaults"
  | "advanced"
  | "about";

const settingsVisible = ref(false);
const settingsInitialGroup = ref<SettingsGroupKey>("general");

export function useSettingsDialog() {
  function openSettings(group: SettingsGroupKey = "general"): void {
    settingsInitialGroup.value = group;
    settingsVisible.value = true;
  }

  function closeSettings(): void {
    settingsVisible.value = false;
  }

  return {
    settingsVisible,
    settingsInitialGroup,
    openSettings,
    closeSettings,
  };
}
