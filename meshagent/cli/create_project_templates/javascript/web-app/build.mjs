import { copyFile, mkdir } from "node:fs/promises";
import { build } from "esbuild";

const chatPackage = "@meshagent/meshagent-tailwind/chat";
const alias = {};
try {
  import.meta.resolve(chatPackage);
} catch (error) {
  if (error.code !== "ERR_PACKAGE_PATH_NOT_EXPORTED") throw error;
  // Existing SDK releases expose chat through the package root.
  alias[chatPackage] = "@meshagent/meshagent-tailwind";
}

await mkdir("dist", { recursive: true });
await Promise.all([
  copyFile("site/index.html", "dist/index.html"),
  copyFile("site/styles.css", "dist/styles.css"),
  copyFile(new URL(import.meta.resolve("@meshagent/meshagent-tailwind/dist/index.css")), "dist/agent-ui.css"),
  build({
    entryPoints: { app: "site/app.js", assistant: "site/assistant.jsx" },
    outdir: "dist",
    bundle: true,
    alias,
    external: ["./assistant.js"],
    format: "esm",
    jsx: "automatic",
    platform: "browser",
    minify: true,
  }),
]);
