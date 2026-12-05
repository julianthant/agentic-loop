import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// The tracking service answers /api; set FLEET_API to its address when it is not on the default port.
export default defineConfig({
  base: './',
  plugins: [react(), tailwindcss()],
  server: { proxy: { '/api': process.env.FLEET_API ?? 'http://127.0.0.1:8790' } },
})
