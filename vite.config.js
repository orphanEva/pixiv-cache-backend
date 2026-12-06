import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'

export default defineConfig(({mode}) => {
  const env = loadEnv(mode, process.cwd(), '')
  return {
    plugins: [vue()],
    server: {
      host: '127.0.0.1',
      proxy: Object.fromEntries(['/api','/media'].map(path => [path, {target: env.PIXIV_BACKEND_URL || 'http://127.0.0.1:18081'}]))
    }
  }
})
