<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import AppNavbar from '@/components/AppNavbar.vue'
import AppErrorDialog from '@/components/common/AppErrorDialog.vue'
import { useHealthCheck } from '@/composables/useHealthCheck'
import { useErrorPresenter } from '@/composables/useErrorPresenter'
import { useProjectController } from '@/composables/useProjectController'
import { useAppSettings } from '@/composables/useAppSettings'
import { useAppUpdate } from '@/composables/useAppUpdate'
import { toAppError } from '@/utils/appError'
import type { AppError } from '@/types/errors'
import type { ErrorContext } from '@/utils/appError'

const router = useRouter()
const { status } = useHealthCheck()
const projectController = useProjectController()
const appSettings = useAppSettings()
const appUpdate = useAppUpdate()
const presenter = useErrorPresenter()
const activeDialogError = ref<AppError | null>(null)
const activeDialogContext = ref<ErrorContext>({})

watch(
  () => presenter.activeDialogError.value,
  (error) => {
    activeDialogError.value = error
  },
  { immediate: true },
)
watch(
  () => presenter.activeDialogContext.value,
  (context) => {
    activeDialogContext.value = context
  },
  { immediate: true },
)

const projectError = computed(() =>
  projectController.lastError.value
    ? toAppError(projectController.lastError.value, { operation: '工程操作' })
    : null,
)

let cleanupProjectBindings: (() => void) | null = null

onMounted(() => {
  cleanupProjectBindings = projectController.installAppBindings(router)
  void projectController.hydrateState()
  void appSettings.loadAll().then(() => {
    if (!appSettings.localPreferences.value.autoCheckUpdate) return
    window.setTimeout(async () => {
      await appUpdate.handleCheckUpdate(true)
      if (appUpdate.updateState.value.status === 'update-available') {
        ElMessage.info('发现新版本，可在「设置 → 关于」中查看更新详情')
      }
    }, 3000)
  })
})

onBeforeUnmount(() => {
  cleanupProjectBindings?.()
  cleanupProjectBindings = null
})

function onProjectErrorAction(action: string): void {
  if (action === 'save_as' || action === 'save_as_or_resolve_model') {
    projectController.clearError()
    void projectController.handleSaveProjectAs()
    return
  }
  if (action === 'retry') {
    projectController.clearError()
    void projectController.handleSaveProject()
    return
  }
  projectController.clearError()
}
</script>

<template>
  <div class="app-shell min-h-screen">
    <div aria-hidden="true" class="app-shell__backdrop"></div>
    <AppNavbar :status="status" />
    <main class="app-shell__main pt-14">
      <RouterView v-slot="{ Component }">
        <KeepAlive :include="['ProjectsHomeView', 'TextInputView']">
          <component :is="Component" />
        </KeepAlive>
      </RouterView>
    </main>
  </div>
  <AppErrorDialog
    :error="projectError"
    :context="{ operation: '工程操作' }"
    @dismiss="projectController.clearError()"
    @action="onProjectErrorAction"
  />
  <AppErrorDialog
    :error="activeDialogError"
    :context="activeDialogContext"
    @dismiss="presenter.dismissActiveError()"
    @action="presenter.runActiveAction"
  />
</template>

<style scoped>
.app-shell {
  position: relative;
  isolation: isolate;
  background-color: var(--color-background);
}

.app-shell__backdrop {
  position: fixed;
  inset: 0;
  z-index: 0;
  pointer-events: none;
  background-color: var(--color-background);
  background-image: var(--app-shell-bg);
  background-repeat: no-repeat;
  background-size: cover;
}

.app-shell__main {
  position: relative;
  z-index: 1;
}
</style>
