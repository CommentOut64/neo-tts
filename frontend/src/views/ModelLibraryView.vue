<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useErrorPresenter } from "@/composables/useErrorPresenter";
import { Microphone, Plus, Refresh } from "@element-plus/icons-vue";

import FileUploader from "@/components/FileUploader.vue";
import ModelLoadingPreferences from "@/components/ModelLoadingPreferences.vue";
import {
  createModelPreset,
  deleteModel,
  getModelCatalogTree,
  importExternalModel,
  importManagedModel,
  relocateExternalModel,
  updateModelPreset,
  type CatalogTreeItem,
  type ModelCatalogModel,
  type ModelPreset,
} from "@/api/modelCatalog";
import {
  buildModelDeletionMessage,
  buildPresetUpdatePatch,
  buildRelocatePayload,
  IMPORTED_PRESET_DEFAULTS,
  modelSourceLabel,
  modelSourceTagType,
  referenceLanguageLabel,
  resolveModelRowSummary,
  usesManagedWeights,
  validateModelImportForm,
} from "@/features/modelLibrary";
import {
  formatPresetDuration,
  modelVersionLabel,
  pickDefaultPreset,
  presetDisplayName,
  presetReferenceSummary,
  REFERENCE_LANGUAGE_OPTIONS,
} from "@/features/modelPresetTree";

const tree = ref<CatalogTreeItem[]>([]);
const loading = ref(false);
const reloading = ref(false);
const { presentError } = useErrorPresenter();

function handleUploaderError(message: string) {
  ElMessage.error(message);
}

function firstValidationError(errors: Record<string, string | undefined>): string {
  return Object.values(errors).find((value) => Boolean(value)) ?? "请检查表单必填项。";
}

async function loadTree(): Promise<CatalogTreeItem[]> {
  loading.value = true;
  try {
    tree.value = await getModelCatalogTree();
    return tree.value;
  } catch (err: unknown) {
    presentError(err, { operation: "加载模型列表", surface: "toast" });
    return tree.value;
  } finally {
    loading.value = false;
  }
}

const missingModels = computed(() =>
  tree.value.filter((item) => item.model.version_status === "missing"),
);

function findItem(modelId: string): CatalogTreeItem | null {
  return tree.value.find((item) => item.model.model_id === modelId) ?? null;
}

// ---- 导入模型 ----

interface ImportFormState {
  name: string;
  copyWeightsIntoProject: boolean;
  gptFile: File | null;
  sovitsFile: File | null;
  gptPath: string;
  sovitsPath: string;
  referenceAudio: File | null;
  referenceText: string;
  referenceLanguage: string;
}

function createEmptyImportForm(): ImportFormState {
  return {
    name: "",
    // 默认托管复制：模型由模型库统一管理，避免外部绝对路径移动/换盘后静默失效。
    copyWeightsIntoProject: true,
    gptFile: null,
    sovitsFile: null,
    gptPath: "",
    sovitsPath: "",
    referenceAudio: null,
    referenceText: "",
    referenceLanguage: "auto",
  };
}

const importVisible = ref(false);
const importing = ref(false);
const importForm = ref<ImportFormState>(createEmptyImportForm());
// 重置时同步重挂 FileUploader，避免弹窗复用后残留上一次选择的文件
const importFormKey = ref(0);

function resetImportForm() {
  importForm.value = createEmptyImportForm();
  importFormKey.value += 1;
}

function openImportDialog() {
  resetImportForm();
  importVisible.value = true;
}

function updateExternalWeightPath(
  field: "gptPath" | "sovitsPath",
  selection: { absolutePath: string } | null,
) {
  importForm.value[field] = selection?.absolutePath ?? "";
}

function handleWeightFallback(field: "gpt" | "sovits", file: File | null) {
  if (!file) return;
  if (field === "gpt") importForm.value.gptFile = file; else importForm.value.sovitsFile = file;
  ElMessage.info("无法读取绝对路径，已读取文件；提交时将复制权重到模型库（托管导入）。");
}

async function handleImportSubmit() {
  const form = importForm.value;
  const validation = validateModelImportForm(form);
  if (!validation.valid) {
    ElMessage.warning(firstValidationError(validation.errors));
    return;
  }

  importing.value = true;
  try {
    const modelId = form.name.trim();
    let imported: ModelCatalogModel;
    try {
      imported = usesManagedWeights(form)
        ? await importManagedModel(modelId, form.gptFile as File, form.sovitsFile as File)
        : await importExternalModel({
            model_id: modelId,
            gpt_path: form.gptPath,
            sovits_path: form.sovitsPath,
          });
    } catch (importErr: unknown) {
      presentError(importErr, { operation: "导入模型", surface: "toast" });
      return;
    }

    // 权重导入成功后再补默认预设；两步失败要分开提示，避免用户误以为模型没导进来。
    const currentTree = await loadTree();
    const item = currentTree.find((entry) => entry.model.model_id === imported.model_id);
    if (item && item.presets.length > 0) {
      ElMessage.success(`模型已存在，保留原有预设: ${imported.model_id}`);
    } else {
      try {
        if (!form.referenceAudio) throw new Error("missing reference audio");
        await createModelPreset(imported.model_id, {
          preset_id: `${imported.model_id}:default`,
          name: "default",
          speaker_reference_text: form.referenceText.trim(),
          speaker_reference_language: form.referenceLanguage,
          is_default: true,
          defaults: { ...IMPORTED_PRESET_DEFAULTS },
          audio_file: form.referenceAudio,
        });
        ElMessage.success(`导入成功: ${imported.model_id}`);
      } catch (presetErr: unknown) {
        const normalized = presentError(presetErr, {
          operation: "创建导入模型的默认预设",
          silent: true,
        });
        ElMessage.warning({
          message: `模型「${imported.model_id}」权重已导入，但默认预设创建失败（${normalized.message}）。请到「语音合成 → 模型 → 预设」中为该模型新建预设。`,
          showClose: true,
          duration: 10000,
        });
      }
    }

    importVisible.value = false;
    resetImportForm();
    await loadTree();
  } finally {
    importing.value = false;
  }
}

// ---- 编辑模型 ----

interface EditFormState {
  gptPath: string;
  sovitsPath: string;
  referenceAudio: File | null;
  referenceText: string;
  referenceLanguage: string;
}

const editVisible = ref(false);
const editSaving = ref(false);
const editingModel = ref<ModelCatalogModel | null>(null);
const editingPreset = ref<ModelPreset | null>(null);
const editForm = ref<EditFormState>({
  gptPath: "",
  sovitsPath: "",
  referenceAudio: null,
  referenceText: "",
  referenceLanguage: "auto",
});
const editFormKey = ref(0);

function openEditDialog(item: CatalogTreeItem) {
  const preset = pickDefaultPreset(item.model.model_id, item.presets);
  editingModel.value = item.model;
  editingPreset.value = preset;
  editForm.value = {
    gptPath: "",
    sovitsPath: "",
    referenceAudio: null,
    referenceText: preset?.speaker_reference_text ?? "",
    referenceLanguage: preset?.speaker_reference_language ?? "auto",
  };
  editFormKey.value += 1;
  editVisible.value = true;
}

async function handleEditSubmit() {
  const model = editingModel.value;
  if (!model) return;

  editSaving.value = true;
  try {
    let changed = false;

    const relocate = buildRelocatePayload(model, editForm.value.gptPath, editForm.value.sovitsPath);
    if (relocate) {
      await relocateExternalModel(model.model_id, relocate);
      changed = true;
    }

    const patch = buildPresetUpdatePatch(editingPreset.value, {
      audioFile: editForm.value.referenceAudio,
      referenceText: editForm.value.referenceText,
      referenceLanguage: editForm.value.referenceLanguage,
    });
    if (patch && editingPreset.value) {
      await updateModelPreset(model.model_id, editingPreset.value.preset_id, patch);
      changed = true;
    }

    if (!changed) {
      ElMessage.info("没有检测到需要保存的修改。");
      return;
    }

    ElMessage.success(`更新成功: ${model.model_id}`);
    editVisible.value = false;
    await loadTree();
  } catch (err: unknown) {
    presentError(err, { operation: "更新模型", surface: "toast" });
  } finally {
    editSaving.value = false;
  }
}

// ---- 详情 ----

const detailVisible = ref(false);
const detailModelId = ref("");

const detailItem = computed(() => (detailModelId.value ? findItem(detailModelId.value) : null));
const detailModel = computed(() => detailItem.value?.model ?? null);
const detailPresets = computed(() => detailItem.value?.presets ?? []);

function openDetail(item: CatalogTreeItem) {
  detailModelId.value = item.model.model_id;
  detailVisible.value = true;
}

// ---- 删除 ----

async function handleDelete(item: CatalogTreeItem) {
  if (!item) return;
  try {
    await ElMessageBox.confirm(
      buildModelDeletionMessage(item.model, item.presets.length),
      "确认删除",
      { confirmButtonText: "删除", cancelButtonText: "取消", type: "warning", lockScroll: false },
    );
  } catch {
    return;
  }
  try {
    const result = await deleteModel(item.model.model_id);
    ElMessage.success(
      result.status === "retiring"
        ? `模型 ${item.model.model_id} 已标记为待回收`
        : `已删除模型: ${item.model.model_id}`,
    );
    if (detailModelId.value === item.model.model_id) {
      detailVisible.value = false;
    }
    await loadTree();
  } catch (err: unknown) {
    presentError(err, { operation: "删除模型", surface: "toast" });
  }
}

// ---- 刷新 ----

async function handleReload() {
  reloading.value = true;
  try {
    await loadTree();
    ElMessage.success(`刷新成功，共 ${tree.value.length} 个模型`);
  } finally {
    reloading.value = false;
  }
}

onMounted(loadTree);
</script>

<template>
  <div class="max-w-[1440px] mx-auto px-8 py-8">
    <!-- Page header -->
    <div class="flex items-center justify-between mb-6">
      <h1 class="text-2xl font-bold text-foreground">模型库</h1>
      <div class="flex items-center gap-3">
        <el-button :icon="Refresh" :loading="reloading" @click="handleReload">刷新</el-button>
        <el-button type="primary" :icon="Plus" @click="openImportDialog">导入模型</el-button>
      </div>
    </div>

    <ModelLoadingPreferences class="mb-6 max-w-lg" />

    <!-- Model list header -->
    <div class="mb-4 flex items-center justify-between">
      <h2 class="text-lg font-semibold text-foreground">已导入模型</h2>
      <span class="text-sm text-muted-fg">共 {{ tree.length }} 个</span>
    </div>

    <!-- Missing weight warning -->
    <section
      v-if="missingModels.length > 0"
      class="mb-4 rounded-card border border-amber-500/30 bg-amber-500/10 px-4 py-3 text-xs text-muted-fg animate-fall"
    >
      <p class="font-medium text-foreground mb-1">以下模型的权重文件已不在原路径：</p>
      <p class="break-all">
        {{ missingModels.map(item => item.model.model_id).join("、") }}
      </p>
      <p class="mt-1">
        请点「编辑」重新定位外部权重路径，或重新导入；在修复前该模型不可用于生成。
      </p>
    </section>

    <!-- Card list：与全局 bg-card/rounded-card/shadow-card 列表样式一致 -->
    <section
      v-if="tree.length > 0"
      v-loading="loading"
      class="bg-card rounded-card border border-border dark:border-transparent shadow-card animate-fall overflow-hidden"
    >
      <div
        class="flex items-center gap-3 border-b border-border/70 px-4 py-2 text-[11px] text-muted-fg"
      >
        <span class="flex-1 min-w-0">模型</span>
        <span class="w-24 shrink-0 text-center">状态</span>
        <span class="w-16 shrink-0 text-center">语言</span>
        <span class="w-16 shrink-0 text-center">预设</span>
        <span class="w-[176px] shrink-0 text-right">操作</span>
      </div>
      <div
        v-for="item in tree"
        :key="item.model.model_id"
        class="flex items-center gap-3 border-b border-border/50 px-4 py-3 transition-colors last:border-b-0 hover:bg-secondary/40"
      >
        <div class="flex-1 min-w-0">
          <div class="flex items-center gap-2">
            <span class="truncate font-medium text-foreground">{{ item.model.model_id }}</span>
            <el-tag
              size="small"
              effect="plain"
              :type="modelSourceTagType(item.model.source)"
            >
              {{ modelSourceLabel(item.model.source) }}
            </el-tag>
          </div>
          <p class="mt-0.5 truncate text-xs text-muted-fg">
            {{ resolveModelRowSummary(item).referenceSummary || "暂无参考文本" }}
          </p>
        </div>
        <div class="w-24 shrink-0 text-center">
          <el-tag
            size="small"
            :type="item.model.version_status === 'supported' ? 'success' : item.model.version_status === 'missing' ? 'danger' : 'warning'"
          >
            {{ modelVersionLabel(item.model) }}
          </el-tag>
        </div>
        <div class="w-16 shrink-0 text-center text-sm text-foreground">
          {{ resolveModelRowSummary(item).languageLabel || "—" }}
        </div>
        <div class="w-16 shrink-0 text-center text-sm text-foreground">
          {{ item.presets.length }}
        </div>
        <div class="flex w-[176px] shrink-0 items-center justify-end gap-1">
          <el-button size="small" text type="primary" @click="openDetail(item)">详情</el-button>
          <el-button size="small" text type="primary" @click="openEditDialog(item)">编辑</el-button>
          <el-button size="small" text type="danger" @click="handleDelete(item)">删除</el-button>
        </div>
      </div>
    </section>

    <!-- Empty state -->
    <div
      v-else-if="!loading"
      class="flex flex-col items-center justify-center py-20 rounded-card bg-card border border-border dark:border-transparent shadow-card animate-fall"
    >
      <div class="w-16 h-16 rounded-full bg-muted flex items-center justify-center mb-4">
        <el-icon :size="28" class="text-muted-fg"><Microphone /></el-icon>
      </div>
      <p class="text-lg text-muted-fg mb-2">还没有导入任何模型</p>
      <p class="text-sm text-muted-fg/70">
        点击"导入模型"按钮，选择 GPT-SoVITS 权重与参考音频；导入后会为该模型创建默认预设。
      </p>
    </div>

    <!-- Import dialog -->
    <el-dialog
      :lock-scroll="false"
      v-model="importVisible"
      title="导入模型"
      width="540px"
      @close="resetImportForm"
    >
      <div class="space-y-4">
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">模型名称 *</label>
          <el-input v-model="importForm.name" placeholder="唯一标识，如 neuro1" />
          <p class="text-xs text-muted-fg mt-1">模型标识创建后不可修改；更换权重请用新标识导入。</p>
        </div>
        <div>
          <el-checkbox v-model="importForm.copyWeightsIntoProject">复制权重到模型库（推荐，可移植）</el-checkbox>
          <p class="text-xs text-muted-fg mt-1">
            复制后模型由模型库统一管理，换盘或移机都不受影响；大体积权重可取消勾选改用外部引用。
          </p>
          <p
            v-if="!importForm.copyWeightsIntoProject"
            class="mt-1 rounded border border-amber-500/30 bg-amber-500/10 px-2 py-1 text-xs text-amber-600 dark:text-amber-400"
          >
            外部引用不会复制文件：一旦权重路径被移动、盘符变化或外置盘未接，模型会显示「缺少权重」并无法生成。
          </p>
        </div>
        <template v-if="importForm.copyWeightsIntoProject">
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">GPT 权重 (.ckpt) *</label>
            <FileUploader
              :key="`${importFormKey}-gpt`"
              accept=".ckpt"
              :max-size="500 * 1024 * 1024"
              placeholder="选择 GPT 权重文件"
              @change="importForm.gptFile = $event"
              @error="handleUploaderError"
            />
          </div>
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">SoVITS 权重 (.pth) *</label>
            <FileUploader
              :key="`${importFormKey}-sovits`"
              accept=".pth"
              :max-size="500 * 1024 * 1024"
              placeholder="选择 SoVITS 权重文件"
              @change="importForm.sovitsFile = $event"
              @error="handleUploaderError"
            />
          </div>
        </template>
        <template v-else>
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">GPT 权重 (.ckpt) *</label>
            <el-input
              v-model="importForm.gptPath"
              class="mb-2"
              clearable
              placeholder="可直接粘贴绝对路径，如 D:\models\voice.ckpt"
            />
            <FileUploader
              :key="`${importFormKey}-gpt-path`"
              selection-mode="path"
              accept=".ckpt"
              :max-size="500 * 1024 * 1024"
              placeholder="选择外部 GPT 权重文件"
              hint="不会复制文件，只记录该文件的绝对路径"
              path-fallback-to-file
              @path-change="updateExternalWeightPath('gptPath', $event)"
              @change="handleWeightFallback('gpt', $event)"
              @error="handleUploaderError"
            />
            <p v-if="importForm.gptFile" class="text-xs text-emerald-500 mt-1">
              已读取：{{ importForm.gptFile.name }}（提交时将托管复制）
            </p>
          </div>
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">SoVITS 权重 (.pth) *</label>
            <el-input
              v-model="importForm.sovitsPath"
              class="mb-2"
              clearable
              placeholder="可直接粘贴绝对路径，如 D:\models\voice.pth"
            />
            <FileUploader
              :key="`${importFormKey}-sovits-path`"
              selection-mode="path"
              accept=".pth"
              :max-size="500 * 1024 * 1024"
              placeholder="选择外部 SoVITS 权重文件"
              hint="不会复制文件，只记录该文件的绝对路径"
              path-fallback-to-file
              @path-change="updateExternalWeightPath('sovitsPath', $event)"
              @change="handleWeightFallback('sovits', $event)"
              @error="handleUploaderError"
            />
            <p v-if="importForm.sovitsFile" class="text-xs text-emerald-500 mt-1">
              已读取：{{ importForm.sovitsFile.name }}（提交时将托管复制）
            </p>
            <p class="text-xs text-muted-fg mt-1">
              浏览器预览下拖入文件会自动改为托管复制（无需绝对路径）；也可直接粘贴路径，或点击选择外部文件（桌面版支持拖拽）。
            </p>
          </div>
        </template>
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">参考音频 *</label>
          <FileUploader
            :key="`${importFormKey}-ref`"
            accept=".wav,.mp3,.flac,.ogg,.m4a"
            :max-size="20 * 1024 * 1024"
            placeholder="选择参考音频文件（< 30s）"
            @change="importForm.referenceAudio = $event"
            @error="handleUploaderError"
          />
        </div>
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">参考文本 *</label>
          <el-input v-model="importForm.referenceText" type="textarea" :rows="2" placeholder="参考音频对应的文本内容" />
        </div>
        <div class="flex items-center gap-2">
          <label class="text-[13px] font-semibold text-foreground whitespace-nowrap">参考语言</label>
          <el-select v-model="importForm.referenceLanguage" size="small" class="w-32">
            <el-option
              v-for="option in REFERENCE_LANGUAGE_OPTIONS"
              :key="option.value"
              :value="option.value"
              :label="option.label"
            />
          </el-select>
        </div>
      </div>
      <template #footer>
        <el-button :disabled="importing" @click="importVisible = false">取消</el-button>
        <el-button type="primary" :loading="importing" @click="handleImportSubmit">
          {{ importing ? "导入中..." : "确认导入" }}
        </el-button>
      </template>
    </el-dialog>

    <!-- Edit dialog -->
    <el-dialog
      :lock-scroll="false"
      v-model="editVisible"
      title="编辑模型"
      width="540px"
    >
      <div v-if="editingModel" class="space-y-4">
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">模型名称</label>
          <el-input :model-value="editingModel.model_id" disabled />
        </div>
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">来源</label>
          <p class="text-sm text-foreground">
            {{ modelSourceLabel(editingModel.source) }} · {{ modelVersionLabel(editingModel) }}
          </p>
        </div>

        <template v-if="editingModel.source === 'external'">
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">GPT 外部路径</label>
            <p class="text-xs font-mono break-all text-muted-fg bg-muted/30 px-2 py-1 rounded">
              {{ editingModel.gpt_path_hint }}
            </p>
            <el-input
              v-model="editForm.gptPath"
              class="mb-2"
              clearable
              placeholder="留空保留当前路径，或粘贴新的绝对路径"
            />
            <FileUploader
              :key="`${editFormKey}-gpt`"
              selection-mode="path"
              accept=".ckpt"
              :max-size="500 * 1024 * 1024"
              placeholder="选择新的外部 GPT 权重（留空则保留当前路径）"
              hint="不会复制文件，只记录该文件的绝对路径"
              @path-change="editForm.gptPath = $event?.absolutePath ?? ''"
              @error="handleUploaderError"
            />
          </div>
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">SoVITS 外部路径</label>
            <p class="text-xs font-mono break-all text-muted-fg bg-muted/30 px-2 py-1 rounded">
              {{ editingModel.sovits_path_hint }}
            </p>
            <el-input
              v-model="editForm.sovitsPath"
              class="mb-2"
              clearable
              placeholder="留空保留当前路径，或粘贴新的绝对路径"
            />
            <FileUploader
              :key="`${editFormKey}-sovits`"
              selection-mode="path"
              accept=".pth"
              :max-size="500 * 1024 * 1024"
              placeholder="选择新的外部 SoVITS 权重（留空则保留当前路径）"
              hint="不会复制文件，只记录该文件的绝对路径"
              @path-change="editForm.sovitsPath = $event?.absolutePath ?? ''"
              @error="handleUploaderError"
            />
          </div>
        </template>
        <template v-else>
          <div>
            <p class="text-xs text-muted-fg">
              托管/内置模型的权重路径不可在此替换；如需更换权重，请用新的模型名称重新导入。
            </p>
            <p class="text-xs font-mono break-all text-muted-fg bg-muted/30 px-2 py-1 rounded mt-1">
              {{ editingModel.gpt_path_hint }}
            </p>
            <p class="text-xs font-mono break-all text-muted-fg bg-muted/30 px-2 py-1 rounded mt-1">
              {{ editingModel.sovits_path_hint }}
            </p>
          </div>
        </template>

        <template v-if="editingPreset">
          <div class="border-t border-border pt-3">
            <p class="text-[13px] font-semibold text-foreground mb-2">
              默认预设：{{ presetDisplayName(editingPreset) }}
            </p>
            <div class="space-y-3">
              <div>
                <label class="text-[13px] font-semibold text-foreground block mb-1.5">参考音频</label>
                <FileUploader
                  :key="`${editFormKey}-ref`"
                  accept=".wav,.mp3,.flac,.ogg,.m4a"
                  :max-size="20 * 1024 * 1024"
                  placeholder="选择新的参考音频（留空则保留当前文件）"
                  hint="留空表示保留当前文件"
                  @change="editForm.referenceAudio = $event"
                  @error="handleUploaderError"
                />
              </div>
              <div>
                <label class="text-[13px] font-semibold text-foreground block mb-1.5">参考文本</label>
                <el-input v-model="editForm.referenceText" type="textarea" :rows="2" />
              </div>
              <div class="flex items-center gap-2">
                <label class="text-[13px] font-semibold text-foreground whitespace-nowrap">参考语言</label>
                <el-select v-model="editForm.referenceLanguage" size="small" class="w-32">
                  <el-option
                    v-for="option in REFERENCE_LANGUAGE_OPTIONS"
                    :key="option.value"
                    :value="option.value"
                    :label="option.label"
                  />
                </el-select>
              </div>
            </div>
          </div>
        </template>
        <template v-else>
          <p class="text-xs text-muted-fg border-t border-border pt-3">
            该模型还没有预设，无法编辑参考信息；请到「语音合成 → 模型 → 预设」中新建预设。
          </p>
        </template>
      </div>
      <template #footer>
        <el-button :disabled="editSaving" @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editSaving" @click="handleEditSubmit">
          {{ editSaving ? "保存中..." : "确认保存" }}
        </el-button>
      </template>
    </el-dialog>

    <!-- Detail drawer -->
    <el-drawer v-model="detailVisible" title="模型详情" size="420px">
      <div v-if="detailModel" class="space-y-4 text-sm">
        <div>
          <label class="text-muted-fg text-xs block mb-1">名称</label>
          <p class="text-foreground font-medium break-all">{{ detailModel.model_id }}</p>
        </div>
        <div class="flex gap-4">
          <div>
            <label class="text-muted-fg text-xs block mb-1">来源</label>
            <p class="text-foreground">{{ modelSourceLabel(detailModel.source) }}</p>
          </div>
          <div>
            <label class="text-muted-fg text-xs block mb-1">状态</label>
            <p class="text-foreground">{{ modelVersionLabel(detailModel) }}</p>
          </div>
          <div>
            <label class="text-muted-fg text-xs block mb-1">预设数</label>
            <p class="text-foreground">{{ detailPresets.length }}</p>
          </div>
        </div>
        <div>
          <label class="text-muted-fg text-xs block mb-1">模型 revision</label>
          <p class="text-foreground break-all text-xs font-mono bg-muted/30 px-2 py-1 rounded">
            {{ detailModel.model_revision }}
          </p>
        </div>
        <div>
          <label class="text-muted-fg text-xs block mb-1">GPT 路径</label>
          <p class="text-foreground break-all text-xs font-mono bg-muted/30 px-2 py-1 rounded">
            {{ detailModel.gpt_path_hint }}
          </p>
        </div>
        <div>
          <label class="text-muted-fg text-xs block mb-1">SoVITS 路径</label>
          <p class="text-foreground break-all text-xs font-mono bg-muted/30 px-2 py-1 rounded">
            {{ detailModel.sovits_path_hint }}
          </p>
        </div>
        <div v-if="detailModel.created_at || detailModel.updated_at" class="flex gap-4">
          <div v-if="detailModel.created_at">
            <label class="text-muted-fg text-xs block mb-1">创建时间</label>
            <p class="text-foreground text-xs">{{ detailModel.created_at }}</p>
          </div>
          <div v-if="detailModel.updated_at">
            <label class="text-muted-fg text-xs block mb-1">更新时间</label>
            <p class="text-foreground text-xs">{{ detailModel.updated_at }}</p>
          </div>
        </div>

        <div class="border-t border-border pt-3">
          <p class="text-muted-fg text-xs mb-2">预设</p>
          <p v-if="detailPresets.length === 0" class="text-xs text-muted-fg">
            该模型还没有预设；到「语音合成 → 模型 → 预设」中新建后可生成音频。
          </p>
          <div v-else class="space-y-2">
            <div
              v-for="preset in detailPresets"
              :key="preset.preset_id"
              class="rounded border border-border bg-muted/20 px-3 py-2"
            >
              <div class="flex items-center gap-2">
                <span class="text-foreground font-medium">{{ presetDisplayName(preset) }}</span>
                <el-tag v-if="preset.is_default" size="small">默认</el-tag>
                <span class="text-xs text-muted-fg">
                  {{ referenceLanguageLabel(preset.speaker_reference_language) }}
                </span>
                <span class="text-xs text-muted-fg tabular-nums">
                  {{ formatPresetDuration(preset.speaker_audio_duration_ms) }}
                </span>
              </div>
              <p class="text-xs text-muted-fg mt-1 break-words">
                {{ presetReferenceSummary(preset, 80) || "（无参考文本）" }}
              </p>
              <p class="text-[11px] text-muted-fg/70 font-mono break-all mt-1">
                {{ preset.speaker_reference_audio_path }}
              </p>
            </div>
          </div>
        </div>
      </div>
    </el-drawer>
  </div>
</template>
