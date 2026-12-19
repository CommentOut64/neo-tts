import { defineComponent } from 'vue'
import { createRouter, createWebHistory } from 'vue-router'
import ProjectsHomeView from '@/views/ProjectsHomeView.vue'
import TextInputView from '@/views/TextInputView.vue'
import { useGlobalInitConfig } from '@/composables/useGlobalInitConfig'
import { useProjectController } from '@/composables/useProjectController'
import { resolveAppEntryPath } from './resolveAppEntry'

const AppEntryResolvingView = defineComponent({
  name: 'AppEntryResolvingView',
  render: () => null,
})

// 页面首次加载时启用 fall 动画，动画结束后自动移除
document.documentElement.classList.add('page-entering')
setTimeout(() => document.documentElement.classList.remove('page-entering'), 500)

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      name: 'AppEntry',
      component: AppEntryResolvingView,
      beforeEnter: async () => ({ path: await resolveAppEntryPath(), replace: true }),
    },
    {
      path: '/projects',
      name: 'Projects',
      component: ProjectsHomeView,
      meta: { title: '项目', icon: 'FolderOpened' },
    },
    {
      path: '/text-input',
      name: 'TextInput',
      component: TextInputView,
      meta: { title: '文本输入', icon: 'EditPen' },
    },
    {
      path: '/workspace',
      name: 'Workspace',
      component: () => import('@/views/WorkspaceView.vue'),
      meta: { title: '语音合成', icon: 'Microphone' },
    },
    {
      path: '/models',
      name: 'ModelLibrary',
      component: () => import('@/views/ModelLibraryView.vue'),
      meta: { title: '模型库', icon: 'Collection' },
    },
  ],
})

export default router

/**
 * 三态互斥路由守卫：
 * - none（无活动工程）：仅允许访问 /projects 和 /models；
 * - draft（新工程起稿态）：仅允许 /text-input 和 /models（点击「开始生成」瞬间放行 /workspace）；
 * - workspace（已生成分段工程）：仅允许 /workspace 和 /models。
 */
router.beforeEach(async (to) => {
  if (to.path === '/' || to.path === '/models') {
    return true
  }

  const controller = useProjectController()
  if (!controller.hasHydrated.value) {
    await controller.ensureHydrated()
  }

  const stage = controller.projectStage.value
  if (stage === 'none') {
    if (to.path === '/text-input' || to.path === '/workspace') {
      return { path: '/projects', replace: true }
    }
    return true
  }

  if (stage === 'draft') {
    if (to.path === '/projects') {
      return { path: '/text-input', replace: true }
    }
    if (to.path === '/workspace') {
      const globalConfig = useGlobalInitConfig()
      if (globalConfig.pendingAutoStartGenerate.value || controller.hasPendingWorkspaceRestore.value) {
        return true
      }
      return { path: '/text-input', replace: true }
    }
    return true
  }

  if (stage === 'workspace') {
    if (to.path === '/projects' || to.path === '/text-input') {
      return { path: '/workspace', replace: true }
    }
    return true
  }

  return true
})

/**
 * 路由切换时触发 fall 入场动画。
 * afterEach 挂载 page-entering，500ms 后自动移除，
 * 确保只有页面入场瞬间的 card 播放动画，后续局部重渲染不受影响。
 */
let enteringTimer: ReturnType<typeof setTimeout> | undefined
router.afterEach(() => {
  clearTimeout(enteringTimer)
  document.documentElement.classList.add('page-entering')
  enteringTimer = setTimeout(() => document.documentElement.classList.remove('page-entering'), 500)
})
