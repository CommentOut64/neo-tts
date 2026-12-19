import { createApp } from 'vue'
import ElementPlus from 'element-plus'
import ui from '@nuxt/ui/vue-plugin'
import 'element-plus/dist/index.css'
import './assets/styles.css'
import App from './App.vue'
import router from './router'

function bootstrap() {
  const app = createApp(App)
  app.use(ElementPlus)
  app.use(router)
  app.use(ui)

  // 立即挂载外壳，避免首开 `/` 等待异步路由守卫期间整页白屏。
  app.mount('#app')
}

bootstrap()
