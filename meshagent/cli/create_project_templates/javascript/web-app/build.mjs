import { copyFile, mkdir } from "node:fs/promises";
import { build } from "esbuild";

await mkdir("dist", { recursive: true });
await Promise.all([
  copyFile("site/index.html", "dist/index.html"),
  copyFile("site/styles.css", "dist/styles.css"),
  build({
    entryPoints: ["site/app.js"],
    outfile: "dist/app.js",
    bundle: true,
    format: "esm",
    platform: "browser",
    minify: true,
  }),
]);
