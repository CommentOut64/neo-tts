<script setup lang="ts">
import { onBeforeUnmount, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import AppNavbar from '@/components/AppNavbar.vue'
import ProjectErrorDialog from '@/components/project/ProjectErrorDialog.vue'
import { useHealthCheck } from '@/composables/useHealthCheck'
import { useInferenceRuntime } from '@/composables/useInferenceRuntime'
import { useProjectController } from '@/composables/useProjectController'

const router = useRouter()
const { status } = useHealthCheck()
const { isProgressStreamConnected } = useInferenceRuntime('App')
const projectController = useProjectController()

let cleanupProjectBindings: (() => void) | null = null

onMounted(() => {
  cleanupProjectBindings = projectController.installAppBindings(router)
  void projectController.hydrateState()
})

onBeforeUnmount(() => {
  cleanupProjectBindings?.()
  cleanupProjectBindings = null
})
</script>

<template>
  <div class="app-shell min-h-screen">
    <div aria-hidden="true" class="app-shell__backdrop"></div>
    <AppNavbar :status="status" :is-progress-stream-connected="isProgressStreamConnected" />
    <main class="app-shell__main pt-14">
      <RouterView v-slot="{ Component }">
        <KeepAlive :include="['ProjectsHomeView', 'TextInputView']">
          <component :is="Component" />
        </KeepAlive>
      </RouterView>
    </main>
  </div>
  <ProjectErrorDialog
    :error="projectController.lastError.value"
    @dismiss="projectController.clearError()"
    @retry="projectController.handleSaveProject()"
    @save-as="projectController.handleSaveProjectAs()"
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
