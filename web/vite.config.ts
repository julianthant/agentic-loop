import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// The tracking service answers /api; set FLEET_API to its address when it is not on the default port,
// and FLEET_API_TOKEN when the service requires one.
const token = process.env.FLEET_API_TOKEN
export default defineConfig({
  base: './',
  plugins: [react(), tailwindcss()],
  server: {
    proxy: { '/api': { target: process.env.FLEET_API ?? 'http://127.0.0.1:8790', changeOrigin: true, headers: token ? { Authorization: `Bearer ${token}` } : {},
      // The service refuses a foreign Origin; the dev server is the page's origin, so it drops the header it forwards.
      configure: (proxy) => proxy.on('proxyReq', (request) => request.removeHeader('origin')) } },
  },
})
