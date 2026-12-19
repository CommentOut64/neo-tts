<script setup lang="ts">
import { ref, watch } from 'vue'
import { Delete, Upload } from '@element-plus/icons-vue'
import { useInputDraft } from '@/composables/useInputDraft'
import { useProjectController } from '@/composables/useProjectController'
import FileImportZone from './FileImportZone.vue'

const draft = useInputDraft()
const projectController = useProjectController()

const importDialogVisible = ref(false)
const fileImportZoneRef = ref<InstanceType<typeof FileImportZone> | null>(null)

function syncDraftDirtyState() {
  if (projectController.readOnly.value || !projectController.hasActiveProject.value) {
    return
  }
  // 尚未绑定磁盘文件的空起稿清空后恢复为干净态，避免关闭空项目弹出保存确认
  if (!projectController.hasBoundFile.value && draft.isEmpty.value) {
    projectController.markDirty(false)
    return
  }
  projectController.markDirty(true)
}

function openImportDialog() {
  importDialogVisible.value = true
}

function handleImported() {
  importDialogVisible.value = false
  syncDraftDirtyState()
}

function handleImportDialogClose() {
  fileImportZoneRef.value?.cancelPendingRead()
}

function cancelImportDialog() {
  handleImportDialogClose()
  importDialogVisible.value = false
}

watch(importDialogVisible, (visible) => {
  if (!visible) {
    handleImportDialogClose()
  }
})

function handleClear() {
  if (draft.isEmpty.value) return
  // 起稿态以输入框为唯一真源，清空仅清草稿文本，不触发任何后端会话销毁
  draft.resetDraft()
  syncDraftDirtyState()
}

function handleInput(val: string) {
  draft.setText(val)
  syncDraftDirtyState()
}
</script>

<template>
  <div class="flex flex-col bg-card rounded-card shadow-card p-4 border border-border dark:border-transparent animate-fall">
    <div class="flex items-center justify-between mb-3 shrink-0">
      <h3 class="text-[13px] font-semibold text-foreground">输入文本</h3>
      <div class="flex items-center gap-2">
        <el-button
          text
          size="small"
          :icon="Upload"
          @click="openImportDialog"
        >
          导入文件
        </el-button>
        <el-button 
          type="danger" text size="small" :icon="Delete" 
          :disabled="draft.isEmpty.value"
          @click="handleClear"
        >
          清空
        </el-button>
      </div>
    </div>
    <el-input
      :model-value="draft.text.value"
      type="textarea"
      class="flex-1 min-h-[220px] w-full text-input-textarea"
      :input-style="{ resize: 'vertical' }"
      placeholder="在此处输入要合成的文本..."
      @update:model-value="handleInput"
    />
    <div class="mt-2 flex items-center justify-between gap-3 shrink-0 text-xs text-muted-fg">
      <span class="ml-auto">{{ draft.text.value.length }} 字</span>
    </div>

    <el-dialog
      v-model="importDialogVisible"
      title="导入 .txt 文件"
      width="480px"
      append-to-body
      :close-on-click-modal="false"
      :lock-scroll="false"
      @close="handleImportDialogClose"
    >
      <FileImportZone ref="fileImportZoneRef" @imported="handleImported" />
      <template #footer>
        <el-button @click="cancelImportDialog">取消</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.text-input-textarea :deep(.el-textarea__inner) {
  height: 100%;
  min-height: 100% !important;
  padding: 16px 18px; /* 增加内边距，让文本远离左上角边界 */
  line-height: 1.6;
  scrollbar-width: thin;
  scrollbar-color: var(--color-border) transparent;
  /* limit maximum resize so it doesn't push the bottom bar offscreen */
  max-height: 50vh !important; 
}
.text-input-textarea :deep(.el-textarea__inner)::-webkit-scrollbar {
  width: 8px;
}
.text-input-textarea :deep(.el-textarea__inner)::-webkit-scrollbar-thumb {
  background-color: var(--color-border);
  border-radius: 9999px;
}
.text-input-textarea :deep(.el-textarea__inner)::-webkit-scrollbar-track {
  background: transparent;
}
</style>
