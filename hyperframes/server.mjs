#!/usr/bin/env node
// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 GLYFO LABS LLC

import { startServer } from "@hyperframes/producer";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { tmpdir } from "node:os";
import { spawnSync } from "node:child_process";
import { pathToFileURL } from "node:url";
import { resolveBrowserGpuMode } from "@hyperframes/engine";

const RUNTIME_PACKAGES = ["@hyperframes/producer", "@hyperframes/engine", "hyperframes"];
const expectedVersion = process.env.ATOM_HYPERFRAMES_VERSION;
const port = Number(process.env.ATOM_HYPERFRAMES_PORT);
const projectDir = process.env.ATOM_HYPERFRAMES_PROJECTS_DIR;
const renderDir = process.env.ATOM_HYPERFRAMES_RENDERS_DIR;
const mode = process.env.ATOM_HYPERFRAMES_MODE;
const authToken = process.env.ATOM_HYPERFRAMES_AUTH_TOKEN;
const gpuReportPath = process.env.ATOM_HYPERFRAMES_GPU_REPORT;
const runtimeReportPath = process.env.ATOM_HYPERFRAMES_RUNTIME_REPORT;
const requiredGpuVendor = (process.env.ATOM_HYPERFRAMES_REQUIRED_GPU_VENDOR || "nvidia").trim().toLowerCase();

function isRequiredGpuRenderer(renderer) {
  return !requiredGpuVendor || renderer.toLowerCase().includes(requiredGpuVendor);
}

function installedPackageVersion(packageName) {
  const manifest = new URL(`./node_modules/${packageName}/package.json`, import.meta.url);
  if (!existsSync(manifest)) throw new Error(`HyperFrames package ${packageName} is not installed`);
  const version = JSON.parse(readFileSync(manifest, "utf8")).version;
  if (typeof version !== "string" || !version) throw new Error(`HyperFrames package ${packageName} has no version`);
  return version;
}

function runtimeInfo() {
  const packages = Object.fromEntries(RUNTIME_PACKAGES.map((name) => [name, installedPackageVersion(name)]));
  if (expectedVersion && Object.values(packages).some((version) => version !== expectedVersion)) {
    throw new Error(
      `HyperFrames packages must all be ${expectedVersion}; found ` +
        Object.entries(packages).map(([name, version]) => `${name}=${version}`).join(", "),
    );
  }
  return {
    schema: "atom.hyperframes-runtime/v1",
    expected_version: expectedVersion || null,
    node_version: process.version,
    packages,
    policies: {
      auth: "bearer",
      bind: "127.0.0.1",
      max_concurrent_renders: 1,
      workers: "Atom-bounded",
      page_network: "restricted",
    },
  };
}

function writeJson(path, value) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(path, JSON.stringify(value));
}

function probeAtomChromiumGpu() {
  const executable = process.env.PRODUCER_HEADLESS_SHELL_PATH;
  if (!executable || !existsSync(executable)) {
    throw new Error("Atom did not provide an existing PRODUCER_HEADLESS_SHELL_PATH for the HyperFrames GPU check");
  }
  const probeDir = mkdtempSync(join(tmpdir(), "atom-hyperframes-gpu-"));
  try {
    const htmlPath = join(probeDir, "probe.html");
    const profilePath = join(probeDir, "profile");
    writeFileSync(htmlPath, `<!doctype html><pre id="atom-gpu-probe">pending</pre><script>
const canvas = document.createElement("canvas");
const gl = canvas.getContext("webgl2") || canvas.getContext("webgl");
const ext = gl && gl.getExtension("WEBGL_debug_renderer_info");
document.getElementById("atom-gpu-probe").textContent = JSON.stringify({webgl: !!gl, vendor: ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : null, renderer: ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : null});
</script>`);
    const args = [
      "--headless=new", "--use-gl=angle", "--use-angle=d3d11", "--force_high_performance_gpu",
      "--enable-webgl", "--ignore-gpu-blocklist", "--disable-software-rasterizer", "--no-first-run",
      `--user-data-dir=${profilePath}`, "--dump-dom", pathToFileURL(htmlPath).href,
    ];
    const result = spawnSync(executable, args, { encoding: "utf8", timeout: 45000, windowsHide: true });
    if (result.error) throw new Error(`Atom Chromium WebGL probe failed: ${result.error.message}`);
    const match = /<pre id="atom-gpu-probe">([\s\S]*?)<\/pre>/.exec(result.stdout || "");
    if (!match) throw new Error(`Atom Chromium WebGL probe returned no result (exit ${result.status ?? "unknown"}): ${(result.stderr || "").slice(-2000)}`);
    let report;
    try { report = JSON.parse(match[1]); } catch (error) { throw new Error(`Atom Chromium WebGL probe returned invalid JSON: ${error.message}`); }
    if (!report.webgl || typeof report.renderer !== "string" || !report.renderer) {
      throw new Error(`Atom Chromium did not expose a WebGL renderer: ${JSON.stringify(report)}`);
    }
    return report.renderer;
  } finally {
    rmSync(probeDir, { recursive: true, force: true });
  }
}

if (process.argv.includes("--check")) {
  console.log(JSON.stringify(runtimeInfo(), null, 2));
  process.exit(0);
}

if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Atom HyperFrames port is invalid");
if (!projectDir || !renderDir || !authToken || !runtimeReportPath) throw new Error("Atom HyperFrames service configuration is incomplete");
if (mode !== "cpu" && mode !== "gpu") throw new Error("Atom HyperFrames mode must be cpu or gpu");

process.env.PRODUCER_BROWSER_GPU_MODE = mode === "gpu" ? "hardware" : "software";
process.env.PRODUCER_MAX_CONCURRENT_RENDERS = "1";
process.env.PRODUCER_MAX_WORKERS = "1";
process.env.PRODUCER_OUTPUT_ARTIFACT_TTL_MS = "60000";
// The previous Windows streaming encoder could close its Web Stream a second
// time after successfully delivering an artifact, terminating the long-lived
// GPU service. Keep the verified disk route until the newer runtime passes an
// RTX canary with streaming explicitly enabled.
process.env.PRODUCER_ENABLE_STREAMING_ENCODE = "false";
process.env.PRODUCER_ALLOW_DEBUG = "0";
process.env.HYPERFRAMES_NO_TELEMETRY = "1";
process.env.PRODUCER_RESTRICT_PAGE_NETWORK = "true";
process.env.ATOM_HYPERFRAMES_CHROMIUM_ARGS = "--use-gl=angle --use-angle=d3d11 --force_high_performance_gpu --enable-webgl --ignore-gpu-blocklist --disable-software-rasterizer";
process.env.ATOM_HYPERFRAMES_CHROMIUM_PROBE_ARGS = process.env.ATOM_HYPERFRAMES_CHROMIUM_ARGS;

async function main() {
  const report = { ...runtimeInfo(), mode, started_at: new Date().toISOString() };
  rmSync(runtimeReportPath, { force: true });
  if (mode === "gpu") {
    if (!gpuReportPath) throw new Error("Atom HyperFrames GPU report path is missing");
    rmSync(gpuReportPath, { force: true });
    await resolveBrowserGpuMode("hardware");
    const renderer = probeAtomChromiumGpu();
    if (!renderer) throw new Error("HyperFrames Chromium did not confirm hardware WebGL; remote.gpu is unavailable");
    if (!isRequiredGpuRenderer(renderer)) {
      throw new Error(`HyperFrames Chromium selected '${renderer}', but remote.gpu requires ${requiredGpuVendor || "the configured"} GPU. Configure the exact chrome-headless-shell.exe for Windows high performance and restart Atom Server.`);
    }
    writeJson(gpuReportPath, { status: "hardware", renderer, required_vendor: requiredGpuVendor || null, checkedAt: new Date().toISOString() });
    report.browser_gpu = { status: "hardware", renderer, required_vendor: requiredGpuVendor || null };
  } else {
    report.browser_gpu = { status: "software" };
  }
  writeJson(runtimeReportPath, report);
  await startServer({
    hostname: "127.0.0.1",
    port,
    authToken,
    projectsDir: projectDir,
    rendersDir: renderDir,
    maxConcurrentRenders: 1,
    allowDebug: false,
  });
}

main().catch((error) => {
  console.error(`Atom HyperFrames service startup failed: ${error instanceof Error ? error.message : String(error)}`);
  process.exitCode = 1;
});
