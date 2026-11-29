import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

const gateway = process.env.GATEWAY_URL ?? "http://127.0.0.1:8000";
const rest = Object.fromEntries(["/api", "/sessions", "/detectors", "/streams"].map((p) => [p, gateway]));

export default defineConfig({
  plugins: [react()],
  build: { chunkSizeWarningLimit: 1500 }, // kB, milsymbol alone is ~1 MB
  server: { host: true, proxy: { ...rest, "/ws": { target: gateway, ws: true } } },
});
