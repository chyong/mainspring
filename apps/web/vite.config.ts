import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// dev 代理指向本地 server(python -m mainspring_server,默认 127.0.0.1:8900):
// 全部数据经同源路径转发,前端零跨域、零 API key(T12-1 红线)。
const SERVER = process.env.MAINTSPRING_SERVER_URL ?? "http://127.0.0.1:8900";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/runs": SERVER,
      "/sessions": SERVER,
      "/healthz": SERVER,
    },
  },
});
