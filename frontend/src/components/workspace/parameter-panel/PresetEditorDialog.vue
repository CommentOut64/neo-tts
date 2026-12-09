<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage } from "element-plus";

import FileUploader from "@/components/FileUploader.vue";
import {
  createModelPreset,
  extractCatalogError,
  updateModelPreset,
  type ModelPreset,
  type PresetDefaults,
} from "@/api/modelCatalog";
import {
  presetDisplayName,
  REFERENCE_LANGUAGE_OPTIONS,
  validatePresetTriplet,
} from "@/features/modelPresetTree";

const props = withDefaults(
  defineProps<{
    visible: boolean;
    modelId: string;
    preset?: ModelPreset | null;
    defaultLanguage?: string;
    defaultDefaults?: PresetDefaults | null;
    saving?: boolean;
  }>(),
  {
    preset: null,
    defaultLanguage: "auto",
    defaultDefaults: null,
    saving: false,
  },
);

const emit = defineEmits<{
  "update:visible": [value: boolean];
  saved: [payload: { preset: ModelPreset; mode: "create" | "edit" }];
}>();

const isEditMode = computed(() => Boolean(props.preset));

const name = ref("");
const referenceText = ref("");
const referenceLanguage = ref("auto");
const emotionLabel = ref("");
const audioFile = ref<File | null>(null);
const audioPathHint = ref<string | null>(null);
const defaultsSpeed = ref<number | null>(1);
const uploaderKey = ref(0);
const internalSaving = ref(false);
const submitAttempted = ref(false);

const isBusy = computed(() => props.saving || internalSaving.value);

const currentAudioFilename = computed(() => {
  if (!audioPathHint.value) return "";
  return audioPathHint.value.split(/[/\\]/).pop() ?? audioPathHint.value;
});

function resetForm() {
  submitAttempted.value = false;
  uploaderKey.value += 1;
  if (props.preset) {
    name.value = presetDisplayName(props.preset);
    referenceText.value = props.preset.speaker_reference_text ?? "";
    referenceLanguage.value =
      props.preset.speaker_reference_language || props.defaultLanguage;
    emotionLabel.value = props.preset.emotion_label ?? "";
    audioFile.value = null;
    audioPathHint.value = props.preset.speaker_reference_audio_path ?? null;
    defaultsSpeed.value =
      typeof props.preset.defaults?.speed === "number"
        ? props.preset.defaults.speed
        : 1;
    return;
  }
  name.value = "";
  referenceText.value = "";
  referenceLanguage.value = props.defaultLanguage || "auto";
  emotionLabel.value = "";
  audioFile.value = null;
  audioPathHint.value = null;
  defaultsSpeed.value =
    typeof props.defaultDefaults?.speed === "number"
      ? props.defaultDefaults.speed
      : 1;
}

watch(
  () => [props.visible, props.preset, props.modelId] as const,
  ([visible]) => {
    if (visible) resetForm();
  },
  { immediate: true },
);

const validation = computed(() =>
  validatePresetTriplet({
    audioFile: audioFile.value,
    audioPath: audioPathHint.value,
    referenceText: referenceText.value,
    referenceLanguage: referenceLanguage.value,
    name: name.value,
  }),
);

const canSubmit = computed(() => validation.value.valid && !isBusy.value);

function handleAudioFileChange(file: File | null) {
  audioFile.value = file;
  if (file && !name.value.trim()) {
    const stem = file.name.replace(/\.[^.]+$/, "").trim();
    if (stem) name.value = stem;
  }
}

function handleUploaderError(message: string) {
  ElMessage.error(message);
}

function handleClose() {
  if (isBusy.value) return;
  emit("update:visible", false);
}

function buildDefaultsPayload(): Record<string, number> | undefined {
  if (typeof defaultsSpeed.value !== "number" || !Number.isFinite(defaultsSpeed.value)) {
    return undefined;
  }
  const base: Record<string, number> = props.preset?.defaults
    ? { ...(props.preset.defaults as Record<string, number>) }
    : { ...((props.defaultDefaults as Record<string, number>) ?? {}) };
  base.speed = defaultsSpeed.value;
  return base;
}

async function handleSubmit() {
  submitAttempted.value = true;
  if (!validation.value.valid) return;
  if (!props.modelId) {
    ElMessage.error("缺少模型标识，无法保存预设。");
    return;
  }

  internalSaving.value = true;
  try {
    if (isEditMode.value && props.preset) {
      const updated = await updateModelPreset(
        props.modelId,
        props.preset.preset_id,
        {
          name: name.value.trim(),
          speaker_reference_text: referenceText.value.trim(),
          speaker_reference_language: referenceLanguage.value.trim(),
          emotion_label: emotionLabel.value.trim(),
          defaults: buildDefaultsPayload(),
          ...(audioFile.value
            ? { audio_file: audioFile.value }
            : audioPathHint.value
              ? { speaker_reference_audio_path: audioPathHint.value }
              : {}),
        },
      );
      ElMessage.success("预设已更新。");
      emit("saved", { preset: updated, mode: "edit" });
    } else {
      const created = await createModelPreset(props.modelId, {
        name: name.value.trim(),
        speaker_reference_text: referenceText.value.trim(),
        speaker_reference_language: referenceLanguage.value.trim(),
        emotion_label: emotionLabel.value.trim(),
        defaults: buildDefaultsPayload(),
        ...(audioFile.value ? { audio_file: audioFile.value } : {}),
      });
      ElMessage.success("预设已创建。");
      emit("saved", { preset: created, mode: "create" });
    }
    emit("update:visible", false);
  } catch (error) {
    const extracted = extractCatalogError(error);
    ElMessage.error(extracted.message);
  } finally {
    internalSaving.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="visible"
    :title="isEditMode ? '编辑预设' : '新建预设'"
    width="520px"
    class="preset-editor-dialog"
    append-to-body
    :close-on-click-modal="false"
    :close-on-press-escape="!isBusy"
    :show-close="!isBusy"
    :lock-scroll="false"
    @update:model-value="handleClose"
  >
    <div class="preset-form">
      <div class="preset-field">
        <label class="preset-label">
          预设名称 <span class="preset-required">*</span>
        </label>
        <el-input v-model="name" placeholder="例如：温柔女声" maxlength="60" />
        <p v-if="submitAttempted && validation.errors.name" class="preset-error">
          {{ validation.errors.name }}
        </p>
      </div>

      <div class="preset-field">
        <label class="preset-label">
          参考音频 <span class="preset-required">*</span>
        </label>
        <FileUploader
          :key="uploaderKey"
          accept=".wav,.mp3,.flac,.ogg,.m4a"
          :max-size="20 * 1024 * 1024"
          :disabled="isBusy"
          :placeholder="
            isEditMode
              ? '选择新的参考音频（留空则保留当前文件）'
              : '选择参考音频文件（< 30s）'
          "
          :hint="
            isEditMode && currentAudioFilename
              ? `当前：${currentAudioFilename}`
              : undefined
          "
          @change="handleAudioFileChange"
          @error="handleUploaderError"
        />
        <p v-if="submitAttempted && validation.errors.audio" class="preset-error">
          {{ validation.errors.audio }}
        </p>
      </div>

      <div class="preset-field">
        <label class="preset-label">
          参考文本 <span class="preset-required">*</span>
        </label>
        <el-input
          v-model="referenceText"
          type="textarea"
          :rows="3"
          placeholder="与参考音频内容一致的文本"
        />
        <p v-if="submitAttempted && validation.errors.referenceText" class="preset-error">
          {{ validation.errors.referenceText }}
        </p>
      </div>

      <div class="preset-grid">
        <div class="preset-field">
          <label class="preset-label">
            参考语言 <span class="preset-required">*</span>
          </label>
          <el-select v-model="referenceLanguage" class="preset-full" :disabled="isBusy">
            <el-option
              v-for="option in REFERENCE_LANGUAGE_OPTIONS"
              :key="option.value"
              :value="option.value"
              :label="option.label"
            />
          </el-select>
          <p v-if="submitAttempted && validation.errors.referenceLanguage" class="preset-error">
            {{ validation.errors.referenceLanguage }}
          </p>
        </div>
        <div class="preset-field">
          <label class="preset-label">情绪标签</label>
          <el-input v-model="emotionLabel" placeholder="可选，例如：平静" maxlength="30" />
        </div>
        <div class="preset-field">
          <label class="preset-label">默认语速</label>
          <el-input-number
            v-model="defaultsSpeed"
            :min="0.5"
            :max="2"
            :step="0.05"
            :controls="false"
            class="preset-full"
          />
        </div>
      </div>
    </div>

    <template #footer>
      <div class="flex justify-end gap-2">
        <el-button :disabled="isBusy" @click="handleClose">取消</el-button>
        <el-button
          type="primary"
          :loading="isBusy"
          :disabled="!canSubmit"
          @click="handleSubmit"
        >
          {{ isEditMode ? "保存修改" : "创建预设" }}
        </el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.preset-form {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.preset-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.preset-label {
  display: block;
  font-size: 13px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--color-foreground);
}

.preset-required {
  color: var(--color-destructive);
}

.preset-error {
  margin: 0;
  font-size: 12px;
  line-height: 1.4;
  color: var(--color-destructive);
}

.preset-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.preset-full {
  width: 100%;
}

@media (max-width: 520px) {
  .preset-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
