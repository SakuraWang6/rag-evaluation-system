import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

export default defineConfig(({ mode }) => ({
  plugins: [react(), mode === 'managed' && {
    name: 'managed-entry',
    transformIndexHtml: {
      order: 'pre',
      handler: html => html.replace('/src/main.tsx', '/src/managed/main.tsx')
        .replace('#f5f5f7', '#153e34')
        .replace('<title>', '<meta name="referrer" content="no-referrer" /><title>'),
    },
  }],
  build: { outDir: mode === 'managed' ? 'dist-managed' : 'dist' },
  server: {
    host: '127.0.0.1',
    port: 4178,
  },
}))
