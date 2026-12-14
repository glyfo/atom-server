#!/usr/bin/env node
// SPDX-License-Identifier: Apache-2.0
// Copyright 2026 GLYFO LABS LLC

import { startServer } from "@hyperframes/producer";
import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname } from "node:path";
import { probedHardwareGpu, resolveBrowserGpuMode } from "@hyperframes/engine";

const port = Number(process.env.ATOM_HYPERFRAMES_PORT);
const projectDir = process.env.ATOM_HYPERFRAMES_PROJECTS_DIR;
const renderDir = process.env.ATOM_HYPERFRAMES_RENDERS_DIR;
const mode = process.env.ATOM_HYPERFRAMES_MODE;
const authToken = process.env.ATOM_HYPERFRAMES_AUTH_TOKEN;
const gpuReportPath = process.env.ATOM_HYPERFRAMES_GPU_REPORT;

if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Atom HyperFrames port is invalid");
if (!projectDir || !renderDir || !authToken) throw new Error("Atom HyperFrames service configuration is incomplete");
if (mode !== "cpu" && mode !== "gpu") throw new Error("Atom HyperFrames mode must be cpu or gpu");

process.env.PRODUCER_BROWSER_GPU_MODE = mode === "gpu" ? "hardware" : "software";
process.env.PRODUCER_MAX_CONCURRENT_RENDERS = "1";
process.env.PRODUCER_OUTPUT_ARTIFACT_TTL_MS = "60000";
process.env.PRODUCER_ALLOW_DEBUG = "0";
process.env.HYPERFRAMES_NO_TELEMETRY = "1";
process.env.PRODUCER_RESTRICT_PAGE_NETWORK = "true";

async function main() {
  if (mode === "gpu") {
    if (!gpuReportPath) throw new Error("Atom HyperFrames GPU report path is missing");
    rmSync(gpuReportPath, { force: true });
    await resolveBrowserGpuMode("hardware");
    const renderer = await probedHardwareGpu();
    if (!renderer) throw new Error("HyperFrames Chromium did not confirm hardware WebGL; remote.gpu is unavailable");
    mkdirSync(dirname(gpuReportPath), { recursive: true });
    writeFileSync(gpuReportPath, JSON.stringify({ status: "hardware", renderer, checkedAt: new Date().toISOString() }));
  }
  startServer({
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
