<script setup lang="ts">
import { onBeforeUnmount } from 'vue'
import { UploadFilled } from '@element-plus/icons-vue'
import { ElMessageBox, ElMessage } from 'element-plus'
import type { UploadFile } from 'element-plus'
import { useInputDraft } from '@/composables/useInputDraft'

const emit = defineEmits<{
  imported: [text: string]
}>()

const draft = useInputDraft()

let activeReadToken = 0
let activeReader: FileReader | null = null

function cancelPendingRead() {
  activeReadToken += 1
  if (activeReader) {
    activeReader.onload = null
    activeReader.onerror = null
    if (activeReader.readyState === FileReader.LOADING) {
      activeReader.abort()
    }
    activeReader = null
  }
}

async function handleChange(file: UploadFile) {
  const rawFile = file.raw
  if (!rawFile) return false

  if (rawFile.type !== 'text/plain' && !rawFile.name.endsWith('.txt')) {
    ElMessage.error('只支持导入 .txt 纯文本文件')
    return false
  }

  cancelPendingRead()
  const readToken = activeReadToken

  if (!draft.isEmpty.value) {
    try {
      await ElMessageBox.confirm('导入文件会覆盖当前输入内容，确认继续？', '确认覆盖', {
        confirmButtonText: '覆盖',
        cancelButtonText: '取消',
        type: 'warning',
        lockScroll: false
      })
    } catch {
      return false
    }
  }

  if (readToken !== activeReadToken) {
    return false
  }

  const reader = new FileReader()
  activeReader = reader
  reader.onload = (e) => {
    if (readToken !== activeReadToken || activeReader !== reader) return
    activeReader = null
    const content = e.target?.result
    if (typeof content === 'string') {
      draft.setText(content)
      // 导入成功后通知父层关闭浮窗
      emit('imported', content)
    }
  }
  reader.onerror = () => {
    if (readToken !== activeReadToken || activeReader !== reader) return
    activeReader = null
    ElMessage.error('读取文件失败')
  }
  reader.readAsText(rawFile)
  return false // Prevent default upload behavior
}

onBeforeUnmount(cancelPendingRead)

defineExpose({
  cancelPendingRead,
})
</script>

<template>
  <el-upload
    class="w-full"
    drag
    action=""
    :auto-upload="false"
    accept=".txt"
    :show-file-list="false"
    :on-change="handleChange"
  >
    <el-icon class="el-icon--upload text-muted-fg"><upload-filled /></el-icon>
    <div class="el-upload__text text-muted-fg">
      拖拽 .txt 文件到此处，或 <em>点击上传</em>
    </div>
    <template #tip>
      <div class="el-upload__tip text-muted-fg/70">
        导入文件将替换当前输入稿的内容
      </div>
    </template>
  </el-upload>
</template>
