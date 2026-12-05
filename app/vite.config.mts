import react from "@vitejs/plugin-react";
import { defineConfig } from "vite";

// Окно приложения. В exe его раздаёт main по протоколу app:// (не file://),
// при разработке — dev-сервер Vite (scripts/dev.mjs).
export default defineConfig({
  root: "src/renderer",
  base: "./",
  plugins: [react()],
  build: {
    outDir: "../../out/renderer",
    emptyOutDir: true,
  },
  server: {
    // Явно IPv4: «localhost» Node отдаёт как ::1, и Vite слушал только IPv6,
    // а окно Electron шло на 127.0.0.1 — пустое окно (29.09).
    host: "127.0.0.1",
    port: 5173,
    strictPort: true,
  },
});
