import { fileURLToPath, URL } from "node:url";
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";

// dev 代理指向本地 server(python -m mainspring_server,默认 127.0.0.1:8900):
// 全部数据经同源路径转发,前端零跨域、零 API key(T12-1 红线)。
const SERVER = process.env.MAINTSPRING_SERVER_URL ?? "http://127.0.0.1:8900";

export default defineConfig({
  plugins: [react(), tailwindcss()],
  // shadcn/ui 组件源码用 @/ 别名(components.json 同步声明),vitest 复用本配置。
  resolve: {
    alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) },
  },
  server: {
    port: 5173,
    proxy: {
      "/runs": SERVER,
      "/sessions": SERVER,
      "/healthz": SERVER,
    },
  },
});
