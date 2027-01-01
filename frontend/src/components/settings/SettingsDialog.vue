<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { Icon } from "@iconify/vue";
import { openFolderDialog, openLogsFolder } from "@/api/system";
import { clearRecentProjects } from "@/api/projects";
import { getModelCatalogTree, type CatalogTreeItem } from "@/api/modelCatalog";
import { useTheme } from "@/composables/useTheme";
import { useAppSettings } from "@/composables/useAppSettings";
import { useAppUpdate } from "@/composables/useAppUpdate";
import UpdateDialog from "@/components/UpdateDialog.vue";
import type {
  ExportNamingRules,
  NewProjectDefaults,
  ProjectNamingRule,
  RuntimePreferences,
  TextDefaults,
} from "@/types/preferences";
import type { ProjectLibraryConfigUpdateBody } from "@/types/projects";

const visible = defineModel<boolean>("visible", { default: false });
const props = defineProps<{ initialGroup?: string }>();

type GroupKey = "general" | "text" | "inference" | "storage" | "defaults" | "advanced" | "about";

const groups: Array<{ key: GroupKey; label: string; icon: string }> = [
  { key: "general", label: "通用", icon: "uil:sliders-v-alt" },
  { key: "text", label: "文本", icon: "uil:file-edit-alt" },
  { key: "inference", label: "推理", icon: "uil:processor" },
  { key: "storage", label: "存储", icon: "uil:folder" },
  { key: "defaults", label: "默认值", icon: "uil:setting" },
  { key: "advanced", label: "高级", icon: "uil:wrench" },
  { key: "about", label: "关于", icon: "uil:info-circle" },
];

const active = ref<GroupKey>("general");
const app = useAppSettings();
watch(
  () => props.initialGroup,
  (value) => {
    if (value === "general" || value === "text" || value === "inference" || value === "storage" || value === "defaults" || value === "advanced" || value === "about") {
      active.value = value;
    }
  },
  { immediate: true },
);
watch(visible, (isVisible) => {
  if (isVisible && props.initialGroup && props.initialGroup !== active.value) {
    active.value = props.initialGroup as GroupKey;
  }
  if (isVisible) {
    void app.loadAll(true);
  }
});const { currentTheme, setTheme } = useTheme();
const {
  version,
  isCheckingUpdate,
  updateState,
  isUpdateDialogVisible,
  fetchVersion,
  handleCheckUpdate,
  startUpdateDownload,
  restartAndApplyUpdate,
  ignoreUpdate,
  dismissUpdateDialog,
} = useAppUpdate();

const catalog = ref<CatalogTreeItem[]>([]);
const updating = ref<Record<string, boolean>>({});
const localError = ref<Record<string, string>>({});

const textForm = reactive<TextDefaults>({
  text_language: "auto",
  soft_max_chars: 60,
  hard_max_chars: 100,
  merge_short_within_line: false,
});
const runtimeForm = reactive<RuntimePreferences>({
  inference_device: "auto",
  inference_dtype: "auto",
  allow_tf32: false,
  gpu_offload_enabled: true,
  gpu_min_free_mb: 2048,
  gpu_reserve_mb_for_load: 4096,
});
const libraryForm = reactive({
  default_projects_dir: "",
  scan_dirs: [] as string[],
  scan_depth: 1 as 1 | 2,
  show_welcome_on_clean_start: true,
});
const defaultsForm = reactive<NewProjectDefaults>({
  model_id: null,
  preset_id: null,
  speed: 1,
  temperature: 1,
  top_p: 1,
  top_k: 15,
  noise_scale: 0.35,
  pause_length: 0.3,
});
const projectNamingForm = reactive<ProjectNamingRule>({
  mode: "source_text",
  fixed_name: "",
  counter_padding: 2,
});
const exportNamingForm = reactive<ExportNamingRules>({
  wav: { mode: "current", fixed_name: "", counter_padding: 2 },
  srt: { mode: "current", fixed_name: "", counter_padding: 2 },
});
const preferredModel = ref("");

const showUpdateDialog = computed({
  get: () => isUpdateDialogVisible.value,
  set: (value: boolean) => {
    if (!value) dismissUpdateDialog();
  },
});

const selectedModelPresets = computed(
  () => catalog.value.find((item) => item.model.model_id === defaultsForm.model_id)?.presets ?? [],
);
const diagnostics = computed(() => app.diagnostics.value);
const runtimeEffective = computed(() => app.runtimeEffective.value);

function syncTextForm(): void {
  const prefs = app.preferences.value;
  if (prefs) Object.assign(textForm, prefs.text_defaults);
}

function syncRuntimeForm(): void {
  const prefs = app.preferences.value;
  if (prefs) Object.assign(runtimeForm, prefs.runtime);
}

function syncDefaultsForm(): void {
  const prefs = app.preferences.value;
  if (prefs) Object.assign(defaultsForm, prefs.new_project_defaults);
}

function syncProjectNamingForm(): void {
  const prefs = app.preferences.value;
  if (prefs) Object.assign(projectNamingForm, prefs.project_naming);
}

function syncExportNamingForm(): void {
  const prefs = app.preferences.value;
  if (prefs) {
    exportNamingForm.wav = { ...prefs.export_naming.wav };
    exportNamingForm.srt = { ...prefs.export_naming.srt };
  }
}

function syncLibraryForm(): void {
  const library = app.libraryConfig.value;
  if (library) {
    libraryForm.default_projects_dir = library.default_projects_dir;
    libraryForm.scan_dirs = [...library.scan_dirs];
    libraryForm.scan_depth = library.scan_depth;
    libraryForm.show_welcome_on_clean_start = library.show_welcome_on_clean_start;
  }
}

function syncModelLoadingForm(): void {
  preferredModel.value = app.modelLoading.value?.preferred_model_id ?? "";
}

function syncForms(): void {
  syncTextForm();
  syncRuntimeForm();
  syncDefaultsForm();
  syncProjectNamingForm();
  syncExportNamingForm();
  syncLibraryForm();
  syncModelLoadingForm();
}

function sectionChanged<T>(next: T | undefined, prev: T | undefined): boolean {
  if (!next) return false;
  if (!prev) return true;
  return JSON.stringify(next) !== JSON.stringify(prev);
}

watch(
  () => app.preferences.value?.text_defaults,
  (next, prev) => {
    if (sectionChanged(next, prev)) syncTextForm();
  },
  { deep: true, immediate: true },
);
watch(
  () => app.preferences.value?.runtime,
  (next, prev) => {
    if (sectionChanged(next, prev)) syncRuntimeForm();
  },
  { deep: true, immediate: true },
);
watch(
  () => app.preferences.value?.new_project_defaults,
  (next, prev) => {
    if (sectionChanged(next, prev)) syncDefaultsForm();
  },
  { deep: true, immediate: true },
);
watch(
  () => app.preferences.value?.project_naming,
  (next, prev) => {
    if (sectionChanged(next, prev)) syncProjectNamingForm();
  },
  { deep: true, immediate: true },
);
watch(
  () => app.preferences.value?.export_naming,
  (next, prev) => {
    if (sectionChanged(next, prev)) syncExportNamingForm();
  },
  { deep: true, immediate: true },
);
watch(() => app.libraryConfig.value, syncLibraryForm, { deep: true, immediate: true });
watch(() => app.modelLoading.value, syncModelLoadingForm, { deep: true, immediate: true });

onMounted(async () => {
  await app.loadAll(true);
  syncForms();
  void fetchVersion();
  try {
    catalog.value = await getModelCatalogTree();
  } catch {
    catalog.value = [];
  }
});

function setBusy(key: string, value: boolean): void {
  updating.value = { ...updating.value, [key]: value };
}

function setError(key: string, value: string | null): void {
  const next = { ...localError.value };
  if (value) next[key] = value;
  else delete next[key];
  localError.value = next;
}

async function saveText(): Promise<void> {
  if (textForm.hard_max_chars < textForm.soft_max_chars) {
    setError("text", "硬切阈值必须大于或等于软切阈值");
    return;
  }
  setBusy("text", true);
  setError("text", null);
  const ok = await app.saveTextDefaults({ ...textForm });
  setBusy("text", false);
  if (!ok) setError("text", app.saveErrorFor("text_defaults") ?? "保存失败");
  else ElMessage.success("文本默认值已保存");
}

async function saveRuntime(): Promise<void> {
  setBusy("runtime", true);
  setError("runtime", null);
  const ok = await app.saveRuntime({ ...runtimeForm });
  setBusy("runtime", false);
  if (!ok) setError("runtime", app.saveErrorFor("runtime") ?? "保存失败");
  else ElMessage.success("推理设置已保存；标记“重启生效”的项将在下次启动生效");
}

async function saveLibrary(): Promise<void> {
  if (!libraryForm.default_projects_dir.trim()) {
    setError("library", "请选择默认项目目录");
    return;
  }
  setBusy("library", true);
  setError("library", null);
  const body: ProjectLibraryConfigUpdateBody = {
    default_projects_dir: libraryForm.default_projects_dir.trim(),
    scan_dirs: [...libraryForm.scan_dirs],
    scan_depth: libraryForm.scan_depth,
    show_welcome_on_clean_start: libraryForm.show_welcome_on_clean_start,
  };
  const ok = await app.saveLibraryConfig(body);
  setBusy("library", false);
  if (!ok) setError("library", app.saveErrorFor("library_config") ?? "保存失败");
  else ElMessage.success("存储设置已保存");
}

async function saveDefaults(): Promise<void> {
  setBusy("defaults", true);
  setError("defaults", null);
  const results = await Promise.all([
    app.saveNewProjectDefaults({ ...defaultsForm }),
    app.saveProjectNaming({ ...projectNamingForm }),
    app.saveExportNaming({
      wav: { ...exportNamingForm.wav },
      srt: { ...exportNamingForm.srt },
    }),
  ]);
  setBusy("defaults", false);
  if (results.some((item) => !item)) {
    setError("defaults", "部分默认值保存失败，请查看本页错误提示");
  } else {
    ElMessage.success("默认值已保存，仅影响新建项目与新导出");
  }
}

async function savePreferredModel(value: string): Promise<void> {
  preferredModel.value = value;
  setBusy("model_loading", true);
  const ok = await app.saveModelLoading(value || null);
  setBusy("model_loading", false);
  if (!ok) ElMessage.error(app.saveErrorFor("model_loading") ?? "启动预加载设置保存失败");
  else ElMessage.success("启动预加载设置已保存");
}

async function browseDirectory(target: "default" | "scan"): Promise<void> {
  const selected = await openFolderDialog(
    target === "default" ? libraryForm.default_projects_dir : undefined,
  );
  if (!selected) return;
  if (target === "default") {
    libraryForm.default_projects_dir = selected;
    if (!libraryForm.scan_dirs.some((dir) => dir.toLowerCase() === selected.toLowerCase())) {
      libraryForm.scan_dirs = [selected, ...libraryForm.scan_dirs].slice(0, 10);
    }
  } else if (!libraryForm.scan_dirs.some((dir) => dir.toLowerCase() === selected.toLowerCase())) {
    libraryForm.scan_dirs = [...libraryForm.scan_dirs, selected].slice(0, 10);
  }
}

function removeScanDir(dir: string): void {
  if (dir.toLowerCase() === libraryForm.default_projects_dir.toLowerCase()) return;
  libraryForm.scan_dirs = libraryForm.scan_dirs.filter((item) => item !== dir);
}

async function clearRecent(): Promise<void> {
  try {
    await ElMessageBox.confirm(
      "只清理最近工程列表，不会删除任何 .neo 文件。",
      "清理最近项目列表",
      { type: "warning", confirmButtonText: "清理", cancelButtonText: "取消" },
    );
  } catch {
    return;
  }
  try {
    const result = await clearRecentProjects();
    ElMessage.success(`已清理 ${result.removed_count} 条最近项目记录`);
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : String(error));
  }
}

async function clearCaches(): Promise<void> {
  try {
    await ElMessageBox.confirm(
      "将清理过期临时缓存与过期试听结果，不会删除工程文件或当前生成结果。",
      "安全清理缓存",
      { type: "warning", confirmButtonText: "清理", cancelButtonText: "取消" },
    );
  } catch {
    return;
  }
  setBusy("caches", true);
  try {
    const result = await app.clearCaches();
    ElMessage.success(result.message || "缓存已清理");
    await app.refreshDiagnostics();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : String(error));
  } finally {
    setBusy("caches", false);
  }
}

async function openLogs(): Promise<void> {
  try {
    await openLogsFolder();
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : String(error));
  }
}

function openExternal(url: string): void {
  if (typeof window !== "undefined" && typeof window.neoTTS?.openExternalUrl === "function") {
    void window.neoTTS.openExternalUrl(url);
    return;
  }
  window.open(url, "_blank", "noopener,noreferrer");
}

function triggerCheckUpdate(): void {
  void handleCheckUpdate(false);
}

function clearIgnoredUpdate(): void {
  try {
    localStorage.removeItem("neo-tts-ignored-update-release-id");
    ElMessage.success("已清除忽略的更新版本");
  } catch {
    ElMessage.error("清除失败，请检查浏览器存储权限");
  }
}

async function copyDiagnostics(): Promise<void> {
  const payload = JSON.stringify(
    {
      runtime: runtimeEffective.value,
      diagnostics: diagnostics.value,
    },
    null,
    2,
  );
  try {
    await navigator.clipboard.writeText(payload);
    ElMessage.success("诊断信息已复制");
  } catch {
    ElMessage.error("复制失败，请检查剪贴板权限");
  }
}

function formatBytes(value: number): string {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  return `${(value / 1024 / 1024 / 1024).toFixed(1)} GB`;
}
</script>

<template>
  <el-dialog
    v-model="visible"
    title="设置"
    width="960px"
    top="8vh"
    append-to-body
    :lock-scroll="false"
    :close-on-click-modal="false"
    class="settings-dialog"
  >
    <div v-loading="app.isLoading.value" class="settings-shell">
      <aside class="settings-nav">
        <button
          v-for="group in groups"
          :key="group.key"
          class="settings-nav__item"
          :class="{ 'is-active': active === group.key }"
          @click="active = group.key"
        >
          <Icon :icon="group.icon" width="16" height="16" />
          <span>{{ group.label }}</span>
        </button>
        <div class="settings-nav__footer">设置会即时保存；标有“重启生效”的项在下次启动生效。</div>
      </aside>

      <section class="settings-content">
        <div v-if="app.loadError.value" class="settings-error" role="alert">
          {{ app.loadError.value }}
        </div>

        <template v-if="active === 'general'">
          <header class="settings-page-header">
            <h2>通用</h2>
            <p>主题、工作区初始状态与启动行为。</p>
          </header>
          <div class="settings-card">
            <div class="settings-row">
              <div><div class="settings-row__label">主题</div><div class="settings-row__desc">与顶栏快捷按钮共享同一主题状态。</div></div>
              <el-segmented :model-value="currentTheme" :options="[{label:'亮色',value:'light'},{label:'暗色',value:'dark'}]" @update:model-value="setTheme" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">参数面板默认展开</div><div class="settings-row__desc">进入工作区时是否默认展开推理参数。</div></div>
              <el-switch
                :model-value="app.localPreferences.value.parameterPanelDefaultExpanded"
                @update:model-value="(value: boolean) => app.updateLocal('parameterPanelDefaultExpanded', value)"
              />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">启动时显示项目启动台</div><div class="settings-row__desc">无未结束工作区时，启动直接进入项目页。</div></div>
              <el-switch
                v-model="libraryForm.show_welcome_on_clean_start"
                @change="saveLibrary"
              />
            </div>
          </div>
        </template>

        <template v-else-if="active === 'text'">
          <header class="settings-page-header">
            <h2>文本</h2>
            <p>仅作为新建项目的初始切分默认值，不重切已有项目。</p>
          </header>
          <div class="settings-card">
            <div class="settings-row">
              <div><div class="settings-row__label">新建项目默认语言</div><div class="settings-row__desc">用于新项目初始语言策略。</div></div>
              <el-select v-model="textForm.text_language" style="width: 150px" @change="saveText">
                <el-option label="自动" value="auto" /><el-option label="中文" value="zh" />
                <el-option label="日文" value="ja" /><el-option label="英文" value="en" />
              </el-select>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">软切阈值</div><div class="settings-row__desc">接近中点的弱标点处优先切分。</div></div>
              <el-input-number v-model="textForm.soft_max_chars" :min="1" :max="1000" @change="saveText" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">硬切阈值</div><div class="settings-row__desc">无标点超长文本的强制切分上限。</div></div>
              <el-input-number v-model="textForm.hard_max_chars" :min="1" :max="4000" @change="saveText" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">同行短句合并</div><div class="settings-row__desc">合并同一行内过短的分句。</div></div>
              <el-switch v-model="textForm.merge_short_within_line" @change="saveText" />
            </div>
            <div v-if="localError.text" class="settings-error">{{ localError.text }}</div>
          </div>
        </template>

        <template v-else-if="active === 'inference'">
          <header class="settings-page-header">
            <h2>推理</h2>
            <p>设备/精度类设置需要重启后端；当前生效值与待重启值会分开显示。</p>
          </header>
          <div class="settings-card">
            <div class="settings-row">
              <div><div class="settings-row__label">启动预加载模型</div><div class="settings-row__desc">下次启动时后台预热指定模型。</div></div>
              <el-select :model-value="preferredModel" style="width: 220px" :disabled="updating.model_loading" @change="savePreferredModel">
                <el-option label="自动：上次使用的模型" value="" />
                <el-option v-for="item in catalog" :key="item.model.model_id" :label="item.model.model_id" :value="item.model.model_id" />
              </el-select>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">推理设备</div><div class="settings-row__desc">Auto / CPU / CUDA。</div></div>
              <el-select v-model="runtimeForm.inference_device" style="width: 150px" :disabled="runtimeEffective?.env_locked.includes('inference_device')" @change="saveRuntime">
                <el-option label="Auto" value="auto" /><el-option label="CPU" value="cpu" /><el-option label="CUDA" value="cuda" />
              </el-select>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">推理精度</div><div class="settings-row__desc">Auto / float32 / float16 / bfloat16。</div></div>
              <el-select v-model="runtimeForm.inference_dtype" style="width: 170px" :disabled="runtimeEffective?.env_locked.includes('inference_dtype')" @change="saveRuntime">
                <el-option label="Auto" value="auto" /><el-option label="float32" value="float32" />
                <el-option label="float16" value="float16" /><el-option label="bfloat16" value="bfloat16" />
              </el-select>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">TF32</div><div class="settings-row__desc">仅 CUDA 有效。</div></div>
              <el-switch v-model="runtimeForm.allow_tf32" :disabled="runtimeForm.inference_device === 'cpu'" @change="saveRuntime" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">当前生效 / 待重启</div><div class="settings-row__desc">来自后端当前进程与已保存偏好。</div></div>
              <div class="settings-value">
                <span>{{ runtimeEffective?.inference_device }} / {{ runtimeEffective?.inference_dtype }}</span>
                <span v-if="runtimeEffective?.restart_required" class="settings-badge">重启生效</span>
              </div>
            </div>
            <div v-if="localError.runtime" class="settings-error">{{ localError.runtime }}</div>
          </div>
          <div class="settings-card">
            <div class="settings-card__title">公共资源健康</div>
            <div v-if="diagnostics" class="settings-resource-list">
              <div v-for="(item, key) in diagnostics.resources" :key="key" class="settings-resource-item">
                <span>{{ key }}</span>
                <span :class="item.exists ? 'text-green-500' : 'text-red-500'">{{ item.exists ? '可用' : '缺失' }}</span>
              </div>
            </div>
          </div>
        </template>

        <template v-else-if="active === 'storage'">
          <header class="settings-page-header">
            <h2>存储</h2>
            <p>项目库目录、扫描范围与安全清理。</p>
          </header>
          <div class="settings-card">
            <div class="settings-row">
              <div><div class="settings-row__label">默认项目目录</div><div class="settings-row__desc">新建工程默认保存位置。</div></div>
              <div class="settings-inline">
                <el-input v-model="libraryForm.default_projects_dir" style="width: 360px" />
                <el-button @click="browseDirectory('default')">选择</el-button>
              </div>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">自动扫描目录</div><div class="settings-row__desc">最多 10 个目录。</div></div>
              <el-button @click="browseDirectory('scan')" :disabled="libraryForm.scan_dirs.length >= 10">添加目录</el-button>
            </div>
            <div v-if="libraryForm.scan_dirs.length" class="settings-tags">
              <el-tag v-for="dir in libraryForm.scan_dirs" :key="dir" closable @close="removeScanDir(dir)">{{ dir }}</el-tag>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">扫描深度</div><div class="settings-row__desc">扫描当前目录或含一级子目录。</div></div>
              <el-select v-model="libraryForm.scan_depth" style="width: 150px" @change="saveLibrary">
                <el-option label="当前目录" :value="1" /><el-option label="含一级子目录" :value="2" />
              </el-select>
            </div>
            <div class="settings-actions">
              <el-button type="primary" :loading="updating.library" @click="saveLibrary">保存存储设置</el-button>
              <el-button :loading="updating.caches" @click="clearCaches">安全清理缓存</el-button>
              <el-button @click="clearRecent">清理最近项目列表</el-button>
            </div>
            <div v-if="localError.library" class="settings-error">{{ localError.library }}</div>
          </div>
          <div class="settings-card">
            <div class="settings-card__title">缓存状态</div>
            <p class="settings-muted">临时文件 {{ diagnostics?.staging_entries ?? 0 }} 个，过期试听 {{ diagnostics?.preview_entries ?? 0 }} 个，缓存总量 {{ formatBytes(diagnostics?.cache_bytes ?? 0) }}。</p>
          </div>
        </template>

        <template v-else-if="active === 'defaults'">
          <header class="settings-page-header">
            <h2>默认值</h2>
            <p>只作为新建项目与新导出的默认建议；不覆盖已有项目。</p>
          </header>
          <div class="settings-card">
            <div class="settings-card__title">新项目默认</div>
            <div class="settings-row">
              <div><div class="settings-row__label">默认模型</div><div class="settings-row__desc">新项目初始模型。</div></div>
              <el-select v-model="defaultsForm.model_id" clearable style="width: 220px" @change="defaultsForm.preset_id = null">
                <el-option v-for="item in catalog" :key="item.model.model_id" :label="item.model.model_id" :value="item.model.model_id" />
              </el-select>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">默认预设</div><div class="settings-row__desc">默认模型下的初始预设。</div></div>
              <el-select v-model="defaultsForm.preset_id" clearable style="width: 220px">
                <el-option v-for="preset in selectedModelPresets" :key="preset.preset_id" :label="preset.name || preset.preset_id" :value="preset.preset_id" />
              </el-select>
            </div>
            <div class="settings-grid">
              <label>语速 <el-input-number v-model="defaultsForm.speed" :min="0.5" :max="2" :step="0.05" /></label>
              <label>温度 <el-input-number v-model="defaultsForm.temperature" :min="0.1" :max="2" :step="0.05" /></label>
              <label>Top P <el-input-number v-model="defaultsForm.top_p" :min="0" :max="1" :step="0.05" /></label>
              <label>Top K <el-input-number v-model="defaultsForm.top_k" :min="1" :max="100" /></label>
              <label>Noise <el-input-number v-model="defaultsForm.noise_scale" :min="0" :max="1" :step="0.05" /></label>
              <label>段间停顿 <el-input-number v-model="defaultsForm.pause_length" :min="0" :max="10" :step="0.1" /></label>
            </div>
          </div>
          <div class="settings-card">
            <div class="settings-card__title">.neo 文件默认命名规则</div>
            <div class="settings-row">
              <div><div class="settings-row__label">命名方式</div><div class="settings-row__desc">默认为截取输入文本；也可固定名称 + 自增编号。</div></div>
              <el-segmented v-model="projectNamingForm.mode" :options="[{label:'截取输入文本',value:'source_text'},{label:'固定名称 + 编号',value:'fixed_counter'}]" />
            </div>
            <div v-if="projectNamingForm.mode === 'fixed_counter'" class="settings-row">
              <div><div class="settings-row__label">固定名称</div><div class="settings-row__desc">例如“我的配音”生成 我的配音-01.neo。</div></div>
              <el-input v-model="projectNamingForm.fixed_name" style="width: 260px" placeholder="未填写时回退为截取输入文本" />
            </div>
          </div>
          <div class="settings-card">
            <div class="settings-card__title">导出文件默认命名规则</div>
            <div class="settings-row">
              <div><div class="settings-row__label">WAV 命名</div><div class="settings-row__desc">默认沿用当前时间戳命名。</div></div>
              <el-segmented v-model="exportNamingForm.wav.mode" :options="[{label:'当前时间戳',value:'current'},{label:'固定名称 + 编号',value:'fixed_counter'}]" />
            </div>
            <div v-if="exportNamingForm.wav.mode === 'fixed_counter'" class="settings-row">
              <div><div class="settings-row__label">WAV 固定名称</div></div>
              <el-input v-model="exportNamingForm.wav.fixed_name" style="width: 260px" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">SRT 命名</div><div class="settings-row__desc">WAV 与 SRT 独立计数、独立规则。</div></div>
              <el-segmented v-model="exportNamingForm.srt.mode" :options="[{label:'当前时间戳',value:'current'},{label:'固定名称 + 编号',value:'fixed_counter'}]" />
            </div>
            <div v-if="exportNamingForm.srt.mode === 'fixed_counter'" class="settings-row">
              <div><div class="settings-row__label">SRT 固定名称</div></div>
              <el-input v-model="exportNamingForm.srt.fixed_name" style="width: 260px" />
            </div>
          </div>
          <div class="settings-actions">
            <el-button type="primary" :loading="updating.defaults" @click="saveDefaults">保存默认值</el-button>
          </div>
          <div v-if="localError.defaults" class="settings-error">{{ localError.defaults }}</div>
        </template>

        <template v-else-if="active === 'advanced'">
          <header class="settings-page-header">
            <h2>高级</h2>
            <p>GPU 资源与诊断。普通用户通常无需修改。</p>
          </header>
          <div class="settings-card">
            <div class="settings-row">
              <div><div class="settings-row__label">GPU 卸载策略</div><div class="settings-row__desc">显存不足时自动卸载部分模型。</div></div>
              <el-switch v-model="runtimeForm.gpu_offload_enabled" @change="saveRuntime" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">GPU 最小空闲显存</div><div class="settings-row__desc">低于该值触发释放/拒绝加载。</div></div>
              <el-input-number v-model="runtimeForm.gpu_min_free_mb" :min="0" :step="256" @change="saveRuntime" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">GPU 加载预留显存</div><div class="settings-row__desc">模型加载前预留的显存容量。</div></div>
              <el-input-number v-model="runtimeForm.gpu_reserve_mb_for_load" :min="0" :step="256" @change="saveRuntime" />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">静态 KV / CUDA Graph</div><div class="settings-row__desc">待专项验证稳定后开放。</div></div>
              <el-tag type="info">暂不开放</el-tag>
            </div>
          </div>
          <div class="settings-card">
            <div class="settings-card__title">诊断</div>
            <div class="settings-row">
              <div><div class="settings-row__label">日志目录</div><div class="settings-row__desc settings-path">{{ diagnostics?.logs_dir || '读取中...' }}</div></div>
              <el-button @click="openLogs">打开日志目录</el-button>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">最近错误</div><div class="settings-row__desc">设置页保存失败会显示行内错误；统一诊断由全局错误弹窗提供。</div></div>
              <div class="settings-inline">
                <el-button @click="app.refreshDiagnostics">刷新诊断</el-button>
                <el-button @click="copyDiagnostics">复制诊断信息</el-button>
              </div>
            </div>
          </div>
        </template>

        <template v-else>
          <header class="settings-page-header">
            <h2>关于</h2>
            <p>版本、更新与项目链接。</p>
          </header>
          <div class="settings-card settings-about">
            <div class="settings-about__icon">
              <Icon icon="uil:headphones" width="42" height="42" />
            </div>
            <div class="settings-about__name">Neo TTS</div>
            <div class="settings-muted">版本 {{ version }}</div>
            <el-button plain :loading="isCheckingUpdate" @click="triggerCheckUpdate">检查更新</el-button>
            <div class="settings-row">
              <div><div class="settings-row__label">启动时自动检查更新</div><div class="settings-row__desc">下次启动时检查新版本。</div></div>
              <el-switch
                :model-value="app.localPreferences.value.autoCheckUpdate"
                @update:model-value="(value: boolean) => app.updateLocal('autoCheckUpdate', value)"
              />
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">更新通道</div><div class="settings-row__desc">当前仅稳定通道。</div></div>
              <el-tag>stable</el-tag>
            </div>
            <div class="settings-row">
              <div><div class="settings-row__label">清除已忽略的更新版本</div><div class="settings-row__desc">清除后重新接收该版本的更新提示。</div></div>
              <el-button @click="clearIgnoredUpdate">清除</el-button>
            </div>
            <div class="settings-links">
              <el-button text @click="openExternal('https://github.com/CommentOut64/neo-tts')">GitHub</el-button>
              <el-button text @click="openExternal('https://space.bilibili.com/515407408')">Bilibili</el-button>
            </div>
          </div>
        </template>
      </section>
    </div>

    <UpdateDialog
      v-model:visible="showUpdateDialog"
      :state="updateState"
      @ignore="ignoreUpdate"
      @start-download="startUpdateDownload"
      @restart-now="restartAndApplyUpdate"
      @retry="handleCheckUpdate(false)"
    />
  </el-dialog>
</template>

<style scoped>
.settings-shell {
  display: flex;
  min-height: 520px;
  max-height: 72vh;
  border: 1px solid var(--color-border);
  border-radius: 10px;
  overflow: hidden;
  background: var(--color-card);
}
.settings-nav {
  width: 168px;
  flex: 0 0 168px;
  padding: 10px;
  border-right: 1px solid var(--color-border);
  background: color-mix(in srgb, var(--color-secondary) 65%, transparent);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.settings-nav__item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border-radius: 7px;
  color: var(--color-muted-fg);
  font-size: 13px;
  text-align: left;
  transition: background-color 0.15s, color 0.15s;
}
.settings-nav__item:hover { color: var(--color-foreground); background: var(--color-secondary); }
.settings-nav__item.is-active { color: var(--color-cta); background: var(--color-secondary); font-weight: 600; }
.settings-nav__footer { margin-top: auto; padding: 8px 10px 2px; color: var(--color-muted-fg); font-size: 11px; line-height: 1.5; }
.settings-content { flex: 1; min-width: 0; overflow-y: auto; padding: 22px 26px; }
.settings-page-header { margin-bottom: 16px; }
.settings-page-header h2 { margin: 0 0 4px; font-size: 18px; font-weight: 600; color: var(--color-foreground); }
.settings-page-header p { margin: 0; font-size: 12px; color: var(--color-muted-fg); }
.settings-card { background: var(--color-card); border: 1px solid var(--color-border); border-radius: 9px; padding: 4px 14px; margin-bottom: 14px; }
.settings-card__title { padding: 10px 0 6px; font-size: 13px; font-weight: 600; color: var(--color-foreground); }
.settings-row { display: flex; align-items: center; justify-content: space-between; gap: 20px; padding: 12px 0; border-bottom: 1px solid var(--color-border); }
.settings-row:last-child { border-bottom: none; }
.settings-row__label { font-size: 13px; font-weight: 500; color: var(--color-foreground); }
.settings-row__desc { margin-top: 3px; font-size: 11px; color: var(--color-muted-fg); }
.settings-inline { display: flex; align-items: center; gap: 8px; }
.settings-value { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--color-muted-fg); }
.settings-badge { padding: 2px 7px; border-radius: 999px; background: var(--color-secondary); color: var(--color-cta); font-size: 11px; }
.settings-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; padding: 12px 0; }
.settings-grid label { display: flex; flex-direction: column; gap: 5px; font-size: 12px; color: var(--color-muted-fg); }
.settings-tags { display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 0 12px; }
.settings-actions { display: flex; gap: 10px; padding: 10px 0 6px; }
.settings-error { margin: 8px 0; padding: 8px 10px; border: 1px solid color-mix(in srgb, var(--el-color-danger) 35%, transparent); border-radius: 7px; color: var(--el-color-danger); background: color-mix(in srgb, var(--el-color-danger) 8%, transparent); font-size: 12px; }
.settings-muted { color: var(--color-muted-fg); font-size: 12px; line-height: 1.6; }
.settings-path { word-break: break-all; }
.settings-resource-list { padding: 4px 0 10px; }
.settings-resource-item { display: flex; justify-content: space-between; padding: 5px 0; font-size: 12px; color: var(--color-muted-fg); }
.settings-about { text-align: center; padding: 28px; }
.settings-about__icon { color: var(--color-cta); display: flex; justify-content: center; }
.settings-about__name { margin: 8px 0 2px; font-size: 20px; font-weight: 600; color: var(--color-foreground); }
.settings-about .settings-row { text-align: left; }
.settings-links { display: flex; justify-content: center; gap: 8px; padding-top: 8px; }
</style>
