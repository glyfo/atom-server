#!/usr/bin/env node
// Apply the Atom-owned GPU launch contract to the exact pinned Engine build.
import { readFileSync, writeFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
const file = resolve(dirname(fileURLToPath(import.meta.url)), "node_modules/@hyperframes/engine/dist/services/browserManager.js");
let source = readFileSync(file, "utf8");
const needle = '    const chromeArgs = [\n';
const injected = '    const atomGpuArgs = process.env.ATOM_HYPERFRAMES_CHROMIUM_ARGS?.split(/\\s+/).filter(Boolean) ?? [];\n' + needle;
if (!source.includes('ATOM_HYPERFRAMES_CHROMIUM_ARGS')) {
  if (!source.includes(needle)) throw new Error("Unsupported @hyperframes/engine build: chrome argument anchor is missing");
  source = source.replace(needle, injected).replace('    if (gpuDisabled) {\n', '    if (browserGpuMode === "hardware" && process.platform === "win32") chromeArgs.push(...atomGpuArgs);\n    if (gpuDisabled) {\n');
}
const probeNeedle = 'function getHardwareGpuProbeArgs(platform, sandbox) {\n    return [\n';
if (!source.includes('ATOM_HYPERFRAMES_CHROMIUM_PROBE_ARGS')) {
  if (!source.includes(probeNeedle)) throw new Error("Unsupported @hyperframes/engine build: GPU probe anchor is missing");
  source = source.replace(probeNeedle, 'function getHardwareGpuProbeArgs(platform, sandbox) {\n    const atomProbeArgs = process.env.ATOM_HYPERFRAMES_CHROMIUM_PROBE_ARGS?.split(/\\s+/).filter(Boolean) ?? [];\n    return [\n        ...atomProbeArgs,\n');
}
writeFileSync(file, source);
