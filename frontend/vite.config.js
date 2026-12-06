import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { fileURLToPath } from 'node:url'
export default defineConfig({
  plugins: [vue()],
  server: { proxy: { '/api': 'http://127.0.0.1:8000', '/dashboard/style.css': 'http://127.0.0.1:8000' } },
  build: {
    outDir: fileURLToPath(new URL('../app/web', import.meta.url)),
    emptyOutDir: false,
    rollupOptions: {
      input: fileURLToPath(new URL('./src/main.js', import.meta.url)),
      output: { entryFileNames: 'app.js', inlineDynamicImports: true }
    }
  }
})
