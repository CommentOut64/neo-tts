import dns from "node:dns";
import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'
import ui from '@nuxt/ui/vite'
import { resolve } from "path";

dns.setDefaultResultOrder("verbatim");

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "VITE_");
  const backendOrigin = env.VITE_BACKEND_ORIGIN || "http://127.0.0.1:18600";
  const isProductionBuild = mode === "production";

  return {
    // Electron 打包后通过 file:// 加载 index.html，生产产物必须使用相对资源路径。
    base: isProductionBuild ? "./" : "/",
    // @nuxt/ui/vite 内部已集成 @tailwindcss/vite，无需重复注册 tailwindcss()。
    plugins: [vue(), ui({ colorMode: false })],
    resolve: {
      alias: { "@": resolve(__dirname, "src") },
    },
    optimizeDeps: {
      // @nuxt/ui 被其插件排除出预打包，需显式预打包其重型运行时依赖，避免 Dev 下数百个零散 ESM 请求排队。
      include: [
        '@nuxt/ui > reka-ui',
        '@nuxt/ui > @vueuse/core',
        '@nuxt/ui > @unhead/vue/client',
        '@nuxt/ui > defu',
        '@nuxt/ui > tailwind-variants',
        '@nuxt/ui > tailwind-merge',
        '@nuxt/ui > @tiptap/starter-kit',
        '@nuxt/ui > @tiptap/extension-horizontal-rule',
        '@nuxt/ui > @tiptap/extension-image',
        '@nuxt/ui > @tiptap/extension-mention',
        '@nuxt/ui > @tiptap/extension-placeholder',
        '@nuxt/ui > @tiptap/markdown',
        '@nuxt/ui > prosemirror-state',
        '@nuxt/ui > prosemirror-transform',
        '@nuxt/ui > prosemirror-model',
        '@nuxt/ui > prosemirror-view',
        '@nuxt/ui > prosemirror-gapcursor',
      ],
    },
    server: {
      host: "localhost",
      port: 5175,
      strictPort: true,
      warmup: {
        clientFiles: [
          "./src/main.ts",
          "./src/App.vue",
          "./src/views/ProjectsHomeView.vue",
          "./src/views/TextInputView.vue",
        ],
      },
      proxy: {
        "/v1": { target: backendOrigin, changeOrigin: true },
        "/health": { target: backendOrigin, changeOrigin: true },
      },
    },
  };
});
