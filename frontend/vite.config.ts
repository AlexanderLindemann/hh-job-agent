import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import fs from 'fs'
import path from 'path'

function readAppVersion(): string {
  const rootVersion = path.resolve(__dirname, '../VERSION')
  try {
    if (fs.existsSync(rootVersion)) {
      const v = fs.readFileSync(rootVersion, 'utf-8').trim()
      if (v) return v
    }
  } catch {
  }
  const pkgPath = path.resolve(__dirname, './package.json')
  try {
    const pkg = JSON.parse(fs.readFileSync(pkgPath, 'utf-8')) as { version?: string }
    if (pkg.version) return pkg.version.trim()
  } catch {
  }
  return '1.0.0'
}

export default defineConfig({
  plugins: [react()],
  define: {
    __APP_VERSION__: JSON.stringify(readAppVersion()),
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://localhost:8000',
      '/ws': {
        target: 'ws://localhost:8000',
        ws: true,
      },
    },
  },
})
