// Builds the workspace into one self-contained HTML file for the MCP server.
// `node build.mjs --dev` also bundles demo data and writes ui/dev/workspace.html,
// which runs in any browser without a host.
import { build } from "esbuild";
import { execFileSync } from "node:child_process";
import { mkdir, writeFile } from "node:fs/promises";
import { createHash } from "node:crypto";

const dev = process.argv.includes("--dev");
const result = await build({
  entryPoints: dev ? ["src/dev.ts"] : ["src/main.tsx"],
  bundle: true,
  write: false,
  minify: !dev,
  format: "iife",
  target: "es2022",
  outdir: "dist",
  loader: { ".png": "dataurl", ".svg": "dataurl" },
  define: { "process.env.NODE_ENV": dev ? '"development"' : '"production"' },
});
const script = result.outputFiles.find((file) => file.path.endsWith(".js")).text.replaceAll("</script", "<\\/script");
const css = result.outputFiles.find((file) => file.path.endsWith(".css"))?.text || "";
const html = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>NotesCTL</title><style>${css}</style></head><body><div id="root"></div><script>${script}</script></body></html>`;

if (dev) {
  await mkdir("dev", { recursive: true });
  await writeFile("dev/workspace.html", html);
  console.log("Wrote ui/dev/workspace.html");
} else {
  await writeFile("../notesctl/mcp_assets/notesctl-workspace.html", html);
  console.log(`Wrote notesctl/mcp_assets/notesctl-workspace.html (${createHash("sha256").update(html).digest("hex").slice(0, 12)})`);
  // A new fingerprint makes desktop hosts start a fresh server for the new UI.
  execFileSync("python3", ["../scripts/plugin_fingerprint.py", "--write"], { stdio: "inherit" });
}
