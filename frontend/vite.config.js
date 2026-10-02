import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

const backend = process.env.MUSICDL_BACKEND_URL || `http://127.0.0.1:${process.env.MUSICDL_PORT || '8765'}`;

export default defineConfig({
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': { target: backend, changeOrigin: true },
      '/auth': {
        target: backend,
        changeOrigin: true,
        headers: { 'X-Musicdl-Frontend-Url': 'http://127.0.0.1:5173' },
      },
    },
  },
  build: { outDir: 'dist', emptyOutDir: true },
});
