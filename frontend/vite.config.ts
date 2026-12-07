import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

// Dev server: the browser calls /api/*, Vite forwards it to the backend and adds the gateway token
// server-side (NL2SQL_GATEWAY_TOKEN has no VITE_ prefix, so it never reaches the browser bundle).
// In production the main application's gateway plays this role: it authenticates the user, strips
// any identity headers sent by the browser, and sets X-Gateway-Token / X-User-* itself.
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const target = env.NL2SQL_API_URL || "http://127.0.0.1:8000";
  const token = env.NL2SQL_GATEWAY_TOKEN || "";
  return {
    plugins: [react()],
    server: {
      port: 5180,   // 5173 is often taken by other Vite apps
      proxy: {
        "/api": {
          target,
          changeOrigin: true,
          rewrite: (path) => path.replace(/^\/api/, ""),
          configure: (proxy) => {
            proxy.on("proxyReq", (req) => {
              if (token) req.setHeader("X-Gateway-Token", token);
            });
          },
        },
      },
    },
    build: { outDir: "dist", sourcemap: false },
  };
});
