<script setup lang="ts">
import { ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { Icon } from "@iconify/vue";
import { openFolderDialog } from "@/api/system";
import { useErrorPresenter } from "@/composables/useErrorPresenter";
import { useProjectController } from "@/composables/useProjectController";

const props = defineProps<{
  visible: boolean;
}>();

const emit = defineEmits<{
  "update:visible": [value: boolean];
  saved: [];
}>();

const controller = useProjectController();
const { presentError } = useErrorPresenter();

const defaultProjectsDirInput = ref("");
const scanDirsInput = ref<string[]>([]);
const scanDepthInput = ref<1 | 2>(1);
const isLoading = ref(false);
const isSaving = ref(false);
const isBrowsing = ref(false);

function normalizeCompareKey(dir: string): string {
  return dir.trim().replace(/[\\/]+$/, "").toLowerCase();
}

function isSameDir(left: string, right: string): boolean {
  return normalizeCompareKey(left) === normalizeCompareKey(right);
}

async function hydrateForm() {
  isLoading.value = true;
  try {
    const config = await controller.loadLibraryConfig();
    if (config) {
      defaultProjectsDirInput.value = config.default_projects_dir;
      scanDirsInput.value = [...config.scan_dirs];
      scanDepthInput.value = config.scan_depth;
    }
  } catch (error) {
    presentError(error, { operation: "工程目录设置", surface: "toast" });
  } finally {
    isLoading.value = false;
  }
}

watch(
  () => props.visible,
  (visible) => {
    if (visible) {
      void hydrateForm();
    }
  },
);

async function browseDefaultDir() {
  if (isBrowsing.value) return;
  isBrowsing.value = true;
  try {
    const selected = await openFolderDialog(defaultProjectsDirInput.value || undefined);
    if (!selected) return;
    defaultProjectsDirInput.value = selected;
    if (!scanDirsInput.value.some((dir) => isSameDir(dir, selected))) {
      scanDirsInput.value = [selected, ...scanDirsInput.value].slice(0, 10);
    }
  } catch (error) {
    presentError(error, { operation: "工程目录设置", surface: "toast" });
  } finally {
    isBrowsing.value = false;
  }
}

async function addScanDir() {
  if (isBrowsing.value || scanDirsInput.value.length >= 10) return;
  isBrowsing.value = true;
  try {
    const selected = await openFolderDialog(defaultProjectsDirInput.value || undefined);
    if (!selected) return;
    if (scanDirsInput.value.some((dir) => isSameDir(dir, selected))) {
      ElMessage.info("该目录已在扫描列表中");
      return;
    }
    scanDirsInput.value = [...scanDirsInput.value, selected];
  } catch (error) {
    presentError(error, { operation: "工程目录设置", surface: "toast" });
  } finally {
    isBrowsing.value = false;
  }
}

function removeScanDir(dirToRemove: string) {
  if (isSameDir(dirToRemove, defaultProjectsDirInput.value)) {
    return;
  }
  scanDirsInput.value = scanDirsInput.value.filter((dir) => !isSameDir(dir, dirToRemove));
}

async function handleSave() {
  const trimmedDefault = defaultProjectsDirInput.value.trim();
  if (!trimmedDefault) {
    ElMessage.warning("请输入或选择默认保存目录");
    return;
  }
  isSaving.value = true;
  try {
    await controller.saveLibraryConfig({
      default_projects_dir: trimmedDefault,
      scan_dirs: scanDirsInput.value,
      scan_depth: scanDepthInput.value,
    });
    ElMessage.success("工程目录设置已保存");
    emit("saved");
    emit("update:visible", false);
  } catch (error) {
    presentError(error, { operation: "工程目录设置", surface: "toast" });
  } finally {
    isSaving.value = false;
  }
}
</script>

<template>
  <el-dialog
    :model-value="visible"
    title="工程目录设置"
    width="560px"
    :close-on-click-modal="false"
    :lock-scroll="false"
    @update:model-value="emit('update:visible', $event)"
  >
    <div v-loading="isLoading" class="space-y-5 py-1 text-xs">
      <section class="space-y-2">
        <div class="flex items-center justify-between">
          <label class="text-sm font-medium text-foreground">默认保存目录</label>
          <span class="text-[11px] text-muted-fg">首次保存 .neo 时的默认目录</span>
        </div>
        <div class="flex items-center gap-2">
          <el-input
            v-model="defaultProjectsDirInput"
            placeholder="请输入绝对路径或点击右侧浏览"
            size="small"
          />
          <el-button size="small" :disabled="isBrowsing" @click="browseDefaultDir">
            浏览...
          </el-button>
        </div>
      </section>

      <section class="space-y-2">
        <div class="flex items-center justify-between">
          <div>
            <span class="text-sm font-medium text-foreground">自动检测目录</span>
            <span class="ml-2 text-[11px] text-muted-fg">
              ({{ scanDirsInput.length }} / 10)
            </span>
          </div>
          <el-button
            size="small"
            :disabled="isBrowsing || scanDirsInput.length >= 10"
            @click="addScanDir"
          >
            添加目录
          </el-button>
        </div>

        <div class="max-h-44 space-y-1.5 overflow-y-auto rounded-md border border-border bg-secondary/30 p-2 scrollbar-thin">
          <div
            v-for="dir in scanDirsInput"
            :key="dir"
            class="flex items-center justify-between gap-2 rounded px-2 py-1.5 bg-card/70 border border-border/60"
          >
            <div class="flex min-w-0 items-center gap-2">
              <Icon icon="uil:folder" width="14" height="14" class="shrink-0 text-muted-fg" />
              <span class="truncate font-mono text-[11px] text-foreground" :title="dir">
                {{ dir }}
              </span>
            </div>
            <div class="flex shrink-0 items-center gap-1.5">
              <span
                v-if="isSameDir(dir, defaultProjectsDirInput)"
                class="rounded bg-cta/10 px-1.5 py-0.5 text-[10px] font-medium text-cta"
              >
                默认
              </span>
              <button
                v-else
                type="button"
                class="rounded p-1 text-muted-fg transition-colors hover:bg-destructive/10 hover:text-destructive"
                title="移除扫描目录"
                @click="removeScanDir(dir)"
              >
                <Icon icon="uil:times" width="14" height="14" />
              </button>
            </div>
          </div>
        </div>
      </section>

      <section class="space-y-2">
        <label class="text-sm font-medium text-foreground block">扫描深度</label>
        <el-radio-group v-model="scanDepthInput" size="small">
          <el-radio :value="1">仅当前目录 (1 层)</el-radio>
          <el-radio :value="2">包含一级子文件夹 (2 层)</el-radio>
        </el-radio-group>
      </section>
    </div>

    <template #footer>
      <div class="flex justify-end gap-2">
        <el-button size="small" :disabled="isSaving" @click="emit('update:visible', false)">
          取消
        </el-button>
        <el-button
          size="small"
          type="primary"
          :loading="isSaving"
          :disabled="isLoading || isSaving"
          @click="handleSave"
        >
          保存设置
        </el-button>
      </div>
    </template>
  </el-dialog>
</template>
