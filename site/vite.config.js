// 官网是纯静态多页：每个页面一个 html，构建产物在 dist/（不进 git）。
// base 用相对路径，dist 放到任何子路径、对象存储下都能直接打开。
import { resolve } from "node:path";
import { defineConfig } from "vite";

const page = (name) => resolve(import.meta.dirname, name);

export default defineConfig({
  base: "./",
  build: {
    outDir: "dist",
    emptyOutDir: true,
    rolldownOptions: {
      input: {
        index: page("index.html"),
        case: page("case.html"),
      },
    },
  },
});
