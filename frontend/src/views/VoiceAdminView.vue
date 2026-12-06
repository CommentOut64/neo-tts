<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Refresh, Plus, Microphone } from '@element-plus/icons-vue'
import type { VoiceProfile } from '@/types/tts'
import { fetchVoices, fetchVoiceDetail, reloadVoices, uploadVoice, updateVoice, deleteVoice } from '@/api/voices'
import FileUploader from '@/components/FileUploader.vue'
import ModelLoadingPreferences from '@/components/ModelLoadingPreferences.vue'

const voices = ref<VoiceProfile[]>([])
const loading = ref(false)
const reloading = ref(false)

function handleUploaderError(message: string) {
  ElMessage.error(message)
}

// Detail drawer state
const detailDrawerVisible = ref(false)
const detailVoice = ref<VoiceProfile | null>(null)
const detailLoading = ref(false)

async function loadVoiceDetail(name: string, fallback?: VoiceProfile) {
  detailLoading.value = true
  try {
    detailVoice.value = await fetchVoiceDetail(name)
  } catch (err: unknown) {
    ElMessage.error(`加载详情失败: ${(err as Error).message}`)
    detailVoice.value = fallback ?? null
  } finally {
    detailLoading.value = false
  }
}

async function handleDetail(voice: VoiceProfile) {
  detailDrawerVisible.value = true
  await loadVoiceDetail(voice.name, voice)
}

// Upload dialog state
const uploadDialogVisible = ref(false)
const uploading = ref(false)
const dialogMode = ref<'create' | 'edit'>('create')
const uploadForm = ref({
  name: '',
  description: '',
  initial_weight_storage_mode: null as 'external' | 'managed' | null,
  copy_weights_into_project: false,
  ref_text: '',
  ref_lang: 'auto',
  gpt_external_path: '',
  sovits_external_path: '',
  gpt_file: null as File | null,
  sovits_file: null as File | null,
  ref_audio_file: null as File | null,
})

function resetUploadForm() {
  uploadForm.value = {
    name: '', description: '', initial_weight_storage_mode: null, copy_weights_into_project: false, ref_text: '', ref_lang: 'auto',
    gpt_external_path: '', sovits_external_path: '',
    gpt_file: null, sovits_file: null, ref_audio_file: null,
  }
}

function openCreateDialog() {
  dialogMode.value = 'create'
  resetUploadForm()
  uploadDialogVisible.value = true
}

async function handleEdit(voice: VoiceProfile) {
  try {
    const detail = await fetchVoiceDetail(voice.name)
    dialogMode.value = 'edit'
    uploadForm.value = {
      name: detail.name,
      description: detail.description ?? '',
      initial_weight_storage_mode: detail.weight_storage_mode,
      copy_weights_into_project: detail.weight_storage_mode === 'managed',
      ref_text: detail.ref_text,
      ref_lang: detail.ref_lang,
      gpt_external_path: detail.weight_storage_mode === 'external' ? detail.gpt_path : '',
      sovits_external_path: detail.weight_storage_mode === 'external' ? detail.sovits_path : '',
      gpt_file: null,
      sovits_file: null,
      ref_audio_file: null,
    }
    uploadDialogVisible.value = true
  } catch (err: unknown) {
    ElMessage.error(`加载编辑信息失败: ${(err as Error).message}`)
  }
}

async function loadVoices() {
  loading.value = true
  try {
    voices.value = await fetchVoices()
  } catch (err: unknown) {
    ElMessage.error(`加载模型列表失败: ${(err as Error).message}`)
  } finally {
    loading.value = false
  }
}

async function handleReload() {
  reloading.value = true
  try {
    const result = await reloadVoices()
    ElMessage.success(`刷新成功，共 ${result.count} 个模型`)
    await loadVoices()
  } catch (err: unknown) {
    ElMessage.error(`刷新失败: ${(err as Error).message}`)
  } finally {
    reloading.value = false
  }
}

async function handleUploadSubmit() {
  const f = uploadForm.value
  if (!f.name || !f.ref_text) {
    ElMessage.warning('请填写所有必填项')
    return
  }
  if (dialogMode.value === 'create' && !f.ref_audio_file) {
    ElMessage.warning('请填写所有必填项')
    return
  }
  if (f.copy_weights_into_project) {
    const requiresManagedFiles = dialogMode.value === 'create' || f.initial_weight_storage_mode === 'external'
    if (requiresManagedFiles && (!f.gpt_file || !f.sovits_file)) {
      ElMessage.warning('请填写所有必填项')
      return
    }
  } else if (!f.gpt_external_path || !f.sovits_external_path) {
    ElMessage.warning('请填写所有必填项')
    return
  }
  uploading.value = true
  try {
    if (dialogMode.value === 'create') {
      await uploadVoice({
        name: f.name,
        description: f.description,
        copy_weights_into_project: f.copy_weights_into_project,
        ref_text: f.ref_text,
        ref_lang: f.ref_lang,
        gpt_external_path: f.copy_weights_into_project ? undefined : f.gpt_external_path,
        sovits_external_path: f.copy_weights_into_project ? undefined : f.sovits_external_path,
        gpt_file: f.copy_weights_into_project ? f.gpt_file : null,
        sovits_file: f.copy_weights_into_project ? f.sovits_file : null,
        ref_audio_file: f.ref_audio_file as File,
      })
      ElMessage.success(`上传成功: ${f.name}`)
    } else {
      const updatePayload = {
        description: f.description,
        ref_text: f.ref_text,
        ref_lang: f.ref_lang,
        ref_audio_file: f.ref_audio_file,
      } as const
      if (f.copy_weights_into_project) {
        await updateVoice(f.name, {
          ...updatePayload,
          copy_weights_into_project:
            f.initial_weight_storage_mode === 'external'
              ? true
              : undefined,
          gpt_file: f.gpt_file,
          sovits_file: f.sovits_file,
        })
      } else {
        await updateVoice(f.name, {
          ...updatePayload,
          copy_weights_into_project: false,
          gpt_external_path: f.gpt_external_path,
          sovits_external_path: f.sovits_external_path,
          gpt_file: null,
          sovits_file: null,
        })
      }
      ElMessage.success(`更新成功: ${f.name}`)
    }
    uploadDialogVisible.value = false
    resetUploadForm()
    await loadVoices()
    if (detailDrawerVisible.value && detailVoice.value?.name === f.name) {
      await loadVoiceDetail(f.name, detailVoice.value)
    }
  } catch (err: unknown) {
    const action = dialogMode.value === 'create' ? '上传' : '更新'
    ElMessage.error(`${action}失败: ${(err as Error).message}`)
  } finally {
    uploading.value = false
  }
}

function updateExternalWeightPath(
  field: 'gpt_external_path' | 'sovits_external_path',
  selection: { absolutePath: string } | null,
) {
  uploadForm.value[field] = selection?.absolutePath ?? ''
}

async function handleDelete(voice: VoiceProfile) {
  try {
    await ElMessageBox.confirm(
      `确定删除模型 "${voice.name}"？此操作不可恢复。`,
      '确认删除',
      { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning', lockScroll: false },
    )
    await deleteVoice(voice.name)
    ElMessage.success(`已删除模型: ${voice.name}`)
    await loadVoices()
  } catch {
    // user cancelled
  }
}

onMounted(loadVoices)
</script>

<template>
  <div class="max-w-[1440px] mx-auto px-8 py-8">
    <!-- Page header -->
    <div class="flex items-center justify-between mb-6">
      <h1 class="text-2xl font-bold text-foreground">模型管理</h1>
      <div class="flex items-center gap-3">
        <el-button :icon="Refresh" :loading="reloading" @click="handleReload">刷新配置</el-button>
        <el-button type="primary" :icon="Plus" @click="openCreateDialog">上传模型</el-button>
      </div>
    </div>

    <ModelLoadingPreferences class="mb-6 max-w-lg" />

    <!-- Model list header -->
    <div class="mb-4 flex items-center justify-between">
      <h2 class="text-lg font-semibold text-foreground">已导入模型</h2>
      <span class="text-sm text-muted-fg">共 {{ voices.length }} 个</span>
    </div>

    <!-- Table -->
    <el-table v-if="voices.length > 0" :data="voices" v-loading="loading" class="w-full">
      <el-table-column prop="name" label="模型名称" min-width="160">
        <template #default="{ row }">
          <div>
            <span class="text-foreground font-medium">{{ row.name }}</span>
            <p v-if="row.description" class="text-xs text-muted-fg mt-0.5">{{ row.description }}</p>
          </div>
        </template>
      </el-table-column>
      <el-table-column prop="ref_lang" label="语言" width="80" align="center">
        <template #default="{ row }">
          <el-tag :type="row.ref_lang === 'zh' ? 'primary' : 'success'" size="small">
            {{ { auto: '自动', zh: '中', en: '英', ja: '日' }[row.ref_lang as string] || row.ref_lang }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="ref_text" label="参考文本" width="240" show-overflow-tooltip />
      <el-table-column label="操作" width="220" align="center">
        <template #default="{ row }">
          <el-button size="small" text type="primary" @click="handleDetail(row)">详情</el-button>
          <el-button v-if="row.managed" size="small" text type="primary" @click="handleEdit(row)">编辑</el-button>
          <el-button size="small" text type="danger" @click="handleDelete(row)">删除</el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- Empty state -->
    <div v-else-if="!loading" class="flex flex-col items-center justify-center py-20 rounded-card bg-card border border-border dark:border-transparent animate-fall">
      <div class="w-16 h-16 rounded-full bg-muted flex items-center justify-center mb-4">
        <el-icon :size="28" class="text-muted-fg"><Microphone /></el-icon>
      </div>
      <p class="text-lg text-muted-fg mb-2">还没有导入任何模型</p>
      <p class="text-sm text-muted-fg/70">
        点击"上传模型"按钮，或在
        <code class="bg-muted px-1.5 py-0.5 rounded text-xs">config/voices.json</code>
        中手动配置后点击刷新
      </p>
    </div>

    <!-- Upload dialog -->
    <el-dialog
      :lock-scroll="false"
      v-model="uploadDialogVisible"
      :title="dialogMode === 'edit' ? '编辑模型' : '上传模型'"
      width="520px"
      @close="resetUploadForm"
    >
      <div class="space-y-4">
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">模型名称 *</label>
          <el-input v-model="uploadForm.name" :disabled="dialogMode === 'edit'" placeholder="唯一标识，如 neuro1" />
        </div>
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">描述</label>
          <el-input v-model="uploadForm.description" placeholder="模型描述（选填）" />
        </div>
        <div>
          <el-checkbox v-model="uploadForm.copy_weights_into_project">复制权重到项目内</el-checkbox>
          <p class="text-xs text-muted-fg mt-1">
            默认直接引用外部绝对路径；勾选后会把 GPT 与 SoVITS 权重复制到项目内。
          </p>
        </div>
        <template v-if="uploadForm.copy_weights_into_project">
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">
              GPT 权重 (.ckpt)
              {{
                dialogMode === 'create' || uploadForm.initial_weight_storage_mode === 'external'
                  ? '*'
                  : ''
              }}
            </label>
            <FileUploader
              accept=".ckpt"
              :max-size="500 * 1024 * 1024"
              :placeholder="dialogMode === 'edit' ? '选择新的 GPT 权重文件（留空则保留当前文件）' : '选择 GPT 权重文件'"
              :hint="dialogMode === 'edit' ? '留空表示保留当前文件' : undefined"
              @change="uploadForm.gpt_file = $event"
              @error="handleUploaderError"
            />
          </div>
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">
              SoVITS 权重 (.pth)
              {{
                dialogMode === 'create' || uploadForm.initial_weight_storage_mode === 'external'
                  ? '*'
                  : ''
              }}
            </label>
            <FileUploader
              accept=".pth"
              :max-size="500 * 1024 * 1024"
              :placeholder="dialogMode === 'edit' ? '选择新的 SoVITS 权重文件（留空则保留当前文件）' : '选择 SoVITS 权重文件'"
              :hint="dialogMode === 'edit' ? '留空表示保留当前文件' : undefined"
              @change="uploadForm.sovits_file = $event"
              @error="handleUploaderError"
            />
          </div>
        </template>
        <template v-else>
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">GPT 权重 (.ckpt) *</label>
            <FileUploader
              selectionMode="path"
              accept=".ckpt"
              :max-size="500 * 1024 * 1024"
              :placeholder="dialogMode === 'edit' ? '拖拽或点击选择新的外部 GPT 权重文件' : '拖拽或点击选择外部 GPT 权重文件'"
              :hint="dialogMode === 'edit' ? '留空表示保留当前外部路径' : '不会复制文件，只记录该文件的绝对路径'"
              @path-change="updateExternalWeightPath('gpt_external_path', $event)"
              @error="handleUploaderError"
            />
          </div>
          <div>
            <label class="text-[13px] font-semibold text-foreground block mb-1.5">SoVITS 权重 (.pth) *</label>
            <FileUploader
              selectionMode="path"
              accept=".pth"
              :max-size="500 * 1024 * 1024"
              :placeholder="dialogMode === 'edit' ? '拖拽或点击选择新的外部 SoVITS 权重文件' : '拖拽或点击选择外部 SoVITS 权重文件'"
              :hint="dialogMode === 'edit' ? '留空表示保留当前外部路径' : '不会复制文件，只记录该文件的绝对路径'"
              @path-change="updateExternalWeightPath('sovits_external_path', $event)"
              @error="handleUploaderError"
            />
          </div>
        </template>
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">
            参考音频 {{ dialogMode === 'edit' ? '' : '*' }}
          </label>
          <FileUploader
            accept=".wav,.mp3,.flac"
            :max-size="10 * 1024 * 1024"
            :placeholder="dialogMode === 'edit' ? '选择新的参考音频文件（留空则保留当前文件）' : '选择参考音频文件（< 30s）'"
            :hint="dialogMode === 'edit' ? '留空表示保留当前文件' : undefined"
            @change="uploadForm.ref_audio_file = $event"
            @error="handleUploaderError"
          />
        </div>
        <div>
          <label class="text-[13px] font-semibold text-foreground block mb-1.5">参考文本 *</label>
          <el-input v-model="uploadForm.ref_text" type="textarea" :rows="2" placeholder="参考音频对应的文本内容" />
        </div>
        <div class="flex items-center gap-2">
          <label class="text-[13px] font-semibold text-foreground whitespace-nowrap">参考语言</label>
          <el-select v-model="uploadForm.ref_lang" size="small" class="w-28">
            <el-option value="auto" label="自动" />
            <el-option value="zh" label="中文" />
            <el-option value="en" label="英文" />
            <el-option value="ja" label="日文" />
          </el-select>
        </div>
      </div>
      <template #footer>
        <el-button @click="uploadDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="uploading" @click="handleUploadSubmit">
          {{
            uploading
              ? (dialogMode === 'edit' ? '更新中...' : '上传中...')
              : (dialogMode === 'edit' ? '确认更新' : '确认上传')
          }}
        </el-button>
      </template>
    </el-dialog>

    <!-- Detail drawer -->
    <el-drawer v-model="detailDrawerVisible" title="模型详情" size="400px">
      <div v-if="detailVoice" v-loading="detailLoading" class="space-y-4 text-sm">
        <div>
          <label class="text-muted-fg text-xs block mb-1">名称</label>
          <p class="text-foreground font-medium">{{ detailVoice.name }}</p>
        </div>
        <div v-if="detailVoice.description">
          <label class="text-muted-fg text-xs block mb-1">描述</label>
          <p class="text-foreground">{{ detailVoice.description }}</p>
        </div>
        <div>
          <label class="text-muted-fg text-xs block mb-1">GPT 路径</label>
          <p class="text-foreground break-all text-xs font-mono bg-muted/30 px-2 py-1 rounded">{{ detailVoice.gpt_path }}</p>
        </div>
        <div>
          <label class="text-muted-fg text-xs block mb-1">SoVITS 路径</label>
          <p class="text-foreground break-all text-xs font-mono bg-muted/30 px-2 py-1 rounded">{{ detailVoice.sovits_path }}</p>
        </div>
        <div>
          <label class="text-muted-fg text-xs block mb-1">参考音频</label>
          <p class="text-foreground break-all text-xs font-mono bg-muted/30 px-2 py-1 rounded">{{ detailVoice.ref_audio }}</p>
        </div>
        <div>
          <label class="text-muted-fg text-xs block mb-1">参考文本</label>
          <p class="text-foreground">{{ detailVoice.ref_text }}</p>
        </div>
        <div class="flex gap-4">
          <div>
            <label class="text-muted-fg text-xs block mb-1">语言</label>
            <p class="text-foreground">{{ detailVoice.ref_lang }}</p>
          </div>
          <div>
            <label class="text-muted-fg text-xs block mb-1">权重模式</label>
            <p class="text-foreground">{{ detailVoice.weight_storage_mode === 'managed' ? '项目内复制' : '外部路径' }}</p>
          </div>
          <div>
            <label class="text-muted-fg text-xs block mb-1">托管</label>
            <p class="text-foreground">{{ detailVoice.managed ? '是' : '否' }}</p>
          </div>
        </div>
        <div v-if="detailVoice.created_at" class="flex gap-4">
          <div>
            <label class="text-muted-fg text-xs block mb-1">创建时间</label>
            <p class="text-foreground text-xs">{{ detailVoice.created_at }}</p>
          </div>
          <div v-if="detailVoice.updated_at">
            <label class="text-muted-fg text-xs block mb-1">更新时间</label>
            <p class="text-foreground text-xs">{{ detailVoice.updated_at }}</p>
          </div>
        </div>
      </div>
    </el-drawer>
  </div>
</template>
