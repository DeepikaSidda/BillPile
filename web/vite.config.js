import { defineConfig } from 'vite';

// Vanilla ES-modules single-page build. No framework plugins: the page is one
// upload control, one totals panel, and one bill table (design.md, "Web_App").
// The build emits a static bundle that is served from the private S3 bucket
// behind CloudFront + OAC.
export default defineConfig({
  // Relative base so the bundle works from any CloudFront path prefix.
  base: './',
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    target: 'es2020',
    sourcemap: true,
  },
  server: {
    port: 5173,
  },
});
