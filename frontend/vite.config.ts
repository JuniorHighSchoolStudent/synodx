import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

function stripCssLicenseUrl(): Plugin {
  return {
    name: 'strip-css-license-url',
    generateBundle(_options, bundle) {
      for (const item of Object.values(bundle)) {
        if (item.type === 'asset' && typeof item.source === 'string' && item.fileName.endsWith('.css')) {
          item.source = item.source.replace(/^\/\*! tailwindcss[^\n]*\*\//, '');
        }
      }
    },
  };
}

export default defineConfig({
  base: './',
  plugins: [react(), tailwindcss(), stripCssLicenseUrl()],
  build: {
    outDir: '../synodx/dashboard_static',
    emptyOutDir: true,
  },
});
