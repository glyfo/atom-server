#!/bin/bash
# check-mac.sh: can this Mac be an Atom Server node? Run it ON the iMac (Apple Silicon).
# It uses only ~/atom-mac-check (about 7 GB). No sudo, nothing is installed, nothing is sent anywhere.
# Engine and models are the ones Atom Server 0.6.6 pins; every download is checked by its SHA-256.
#   bash check-mac.sh          full check (downloads about 6.6 GB, then draws two pictures)
#   bash check-mac.sh --quick  only the machine and what is already installed, no download
#   bash check-mac.sh --benchmark  compare engine flags, VAE tiling and 8/12-step balanced profiles (about 30 min)
#   bash check-mac.sh --full-benchmark  benchmark plus the 28-step production reference (about 90 min)
set -u
W="$HOME/atom-mac-check"; mkdir -p "$W/models" "$W/engine" "$W/out"; R="$W/report.txt"; B="$W/benchmark.tsv"; : > "$R"; printf 'profile\tresolution\tsteps\tattention\tvae_tiling\ttotal_seconds\tsampling_seconds\tdecode_seconds\tpeak_memory_gb\tstatus\n' > "$B"
say() { echo "$*" | tee -a "$R"; }
stop() { say "STOP: $*"; say "Report: $R"; exit 1; }

case "${1:-}" in
  ""|--quick|--benchmark|--full-benchmark) ;;
  *) stop "usage: bash check-mac.sh [--quick|--benchmark|--full-benchmark]" ;;
esac

inventory() {  # what is already on this Mac; it only reads
  say "== Software already installed"
  # on a clean Mac /usr/bin/python3 and git are stubs that open an install window when asked anything: they are not asked
  has() { local at; at=$(command -v "$1" 2>/dev/null) || return 1; case "$at" in /usr/bin/python3|/usr/bin/git) xcode-select -p >/dev/null 2>&1;; esac; }
  ver() { "$@" 2>&1 | head -1; }
  xcode-select -p >/dev/null 2>&1 && say "Xcode command line tools: yes" || say "Xcode command line tools: no"
  for tool in brew git python3 node npm ffmpeg ffprobe uv cmake llama-server llama-cli sd-cli ollama claude atom atom-server; do
    if has "$tool"; then case "$tool" in ffmpeg|ffprobe) v=$(ver "$tool" -version);; *) v=$(ver "$tool" --version);; esac; say "  $tool: $(command -v $tool)  [${v:0:70}]"; else say "  $tool: not found"; fi
  done
  if has brew; then
    say "brew packages that matter:"; brew list --versions python@3.10 python@3.11 python@3.12 python@3.13 node ffmpeg llama.cpp ollama atom atom-server cmake 2>/dev/null | sed 's/^/  /' | tee -a "$R"
    say "brew taps: $(brew tap 2>/dev/null | tr '\n' ' ')"
  fi
  say "apps:"; for app in "Ollama" "LM Studio" "ComfyUI" "Draw Things" "DiffusionBee" "Google Chrome" "Docker" "Claude"; do
    if [ -d "/Applications/$app.app" ] || [ -d "$HOME/Applications/$app.app" ]; then say "  $app: installed"; fi
  done
  say "Python environments with torch or mflux (they are not used, only listed):"
  if has python3; then python3 -c "import importlib.util as u; print('  system python3:', ', '.join(n for n in ('torch','mflux','diffusers','mlx') if u.find_spec(n)) or 'none')" 2>/dev/null | tee -a "$R"; fi
  say "model files already on disk (1 GB or more, in the usual places):"
  found=0
  while IFS= read -r f; do found=$((found+1)); say "  $(du -h "$f" | cut -f1)  ${f/#$HOME/~}"; [ $found -ge 25 ] && break; done < <(find "$HOME/.ollama/models" "$HOME/.cache/huggingface" "$HOME/.cache/lm-studio" "$HOME/.lmstudio/models" "$HOME/ComfyUI/models" "$HOME/Documents/ComfyUI/models" "$HOME/Models" "$HOME/models" -type f -size +1G 2>/dev/null)
  [ $found = 0 ] && say "  none"
  say "ports the server would use:"
  for port in 9077 7861 8080 11434; do
    who=$(lsof -nP -iTCP:$port -sTCP:LISTEN 2>/dev/null | awk 'NR==2{print $1}'); say "  $port: ${who:-free}"
  done
  say "an earlier Atom on this Mac: $( [ -d "$HOME/.atom" ] && echo 'there is ~/.atom' || echo none )"
}

say "== Machine"
arch=$(uname -m); ram=$(( $(sysctl -n hw.memsize) / 1073741824 )); os=$(sw_vers -productVersion); free=$(df -g "$HOME" | awk 'NR==2{print $4}')
say "chip: $(sysctl -n machdep.cpu.brand_string) ($arch)"; say "memory: $ram GB"; say "macOS: $os"; say "free disk: $free GB"
inventory
[ "$arch" = arm64 ] || stop "this is not an Apple Silicon Mac"
[ "$ram" -ge 16 ] || stop "at least 16 GB of memory are needed"
[ "$free" -ge 12 ] || stop "at least 12 GB of free disk are needed"

[ "${1:-}" = "--quick" ] && { say "Quick check done. Report: $R"; exit 0; }

get() { # url file sha256
  if [ -f "$2" ] && echo "$3  $2" | shasum -a 256 -c - >/dev/null 2>&1; then return 0; fi
  say "downloading $(basename "$2")"
  curl -fL --retry 3 -C - -o "$2" "$1" || return 1
  echo "$3  $2" | shasum -a 256 -c - >/dev/null 2>&1 || { rm -f "$2"; return 1; }
}
say "== Downloads"
get "https://github.com/leejet/stable-diffusion.cpp/releases/download/master-1154-3d0df00/sd-master-3d0df00-bin-Darwin-macOS-26.7.2-arm64.zip" "$W/engine/sd.zip" 243e03001eafb206a47a9e121117a252d530aba9c0f31f5f48e55fdfdcedfd77 || stop "the image engine did not download or its checksum differs"
get "https://huggingface.co/leejet/Z-Image-Turbo-GGUF/resolve/c61c0e422dc8b541b7548cf33a4ef8302b0f8085/z_image_turbo-Q4_0.gguf" "$W/models/diffusion.gguf" 2bc57986874c84f7ec6d02d9d7070a53b0029954a0e38a6e1342eb91095572f5 || stop "the image model did not download"
get "https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/a06e946bb6b655725eafa393f4a9745d460374c9/Qwen3-4B-Instruct-2507-Q4_K_M.gguf" "$W/models/llm.gguf" 3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597 || stop "the text encoder did not download"
get "https://huggingface.co/Comfy-Org/z_image_turbo/resolve/6fc90a3b1b653e935a0d175e260736de25b84df5/split_files/vae/ae.safetensors" "$W/models/ae.safetensors" afc8e28272cd15db3919bacdb6918ce9c1ed22e96cb12c4d5ed0fba823529e38 || stop "the VAE did not download"

unzip -oq "$W/engine/sd.zip" -d "$W/engine" || stop "the engine did not unpack"
SD=$(find "$W/engine" -type f \( -name sd-cli -o -name sd \) | head -1); [ -n "$SD" ] || stop "no sd program in the engine archive"
chmod +x "$SD"; "$SD" --help >"$W/out/help.txt" 2>&1 || { tail -3 "$W/out/help.txt" | tee -a "$R"; stop "the engine does not run on this macOS ($os)"; }
say "engine: runs"

PROMPT="Editorial photograph for an American business magazine, a Black American woman in her forties at a wooden desk, chin on her fist, waiting, soft window light, shallow depth of field, rich contrast, no text."
draw() { # width height steps name profile attention tiling required
  say "== Picture $1x$2, $3 steps ($5; attention=$6; vae_tiling=$7)"
  start=$(date +%s)
  args=(--diffusion-model "$W/models/diffusion.gguf" --llm "$W/models/llm.gguf" --vae "$W/models/ae.safetensors" --cfg-scale 1.0 -W "$1" -H "$2" --steps "$3" --seed 7 -p "$PROMPT" -o "$W/out/$4.png")
  if [ "$6" = legacy ]; then args+=(--diffusion-fa); else args+=(--flash-attn off,diffusion=on); fi
  [ "$7" = on ] && args+=(--vae-tiling)
  DYLD_LIBRARY_PATH="$(dirname "$SD")" /usr/bin/time -l "$SD" "${args[@]}" >"$W/out/$4.log" 2>&1
  code=$?; took=$(( $(date +%s) - start ))
  if [ $code = 0 ] && [ -s "$W/out/$4.png" ]; then
    sampling=$(sed -n 's/.*sampling completed, taking \([0-9.]*\)s.*/\1/p' "$W/out/$4.log" | tail -1)
    decode=$(sed -n 's/.*vae decode graph completed, taking \([0-9.]*\)s.*/\1/p' "$W/out/$4.log" | tail -1)
    peak=$(awk '/maximum resident set size/{printf "%.2f", $1/1073741824}' "$W/out/$4.log")
    say "ok in $took s; sampling ${sampling:-unknown}s; decode ${decode:-unknown}s; peak memory ${peak:-unknown} GB"
    printf '%s\t%sx%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$5" "$1" "$2" "$3" "$6" "$7" "$took" "${sampling:-}" "${decode:-}" "${peak:-}" ok >> "$B"
  else
    tail -8 "$W/out/$4.log" | tee -a "$R"
    printf '%s\t%sx%s\t%s\t%s\t%s\t%s\t\t\tfailed\n' "$5" "$1" "$2" "$3" "$6" "$7" "$took" >> "$B"
    [ "$8" = optional ] || stop "the picture was not drawn (exit $code)"
    say "optional comparison failed; continuing with the remaining tests"
  fi
}
if [ "${1:-}" = "--benchmark" ] || [ "${1:-}" = "--full-benchmark" ]; then
  draw 768 1152 8 attention-legacy attention-legacy legacy on required
  draw 768 1152 8 attention-current attention-current current on required
  draw 768 1152 8 vae-untiled vae-untiled current off optional
  draw 1024 1536 8 balanced-8 balanced-8 current on required
  draw 1024 1536 12 balanced-12 balanced-12 current on required
  [ "${1:-}" = "--full-benchmark" ] && draw 1280 1920 28 production production current on required
else
  draw 768 1152 8 small draft current on required
  draw 1280 1920 28 production production current on required
fi
say "== Result"
say "The image engine works on this Mac. Pictures: $W/out (look at them: a picture can be drawn and still be wrong)."
say "== Capacity"
while IFS="$(printf '\t')" read -r profile resolution steps attention tiling seconds sampling decode peak status; do
  [ "$profile" = profile ] && continue
  if [ "$status" = ok ]; then
    per_hour=$(awk -v seconds="$seconds" 'BEGIN { printf "%.1f", 3600 / seconds }')
    say "  $profile: $resolution, $steps steps, ${seconds}s total (${sampling:-?}s sampling, ${decode:-?}s decode), ${peak:-?} GB, about $per_hour images/hour"
  else
    say "  $profile: failed after ${seconds}s (see $W/out/$profile.log)"
  fi
done < "$B"
if [ "${1:-}" = "--benchmark" ] || [ "${1:-}" = "--full-benchmark" ]; then
  say "== How to decide"
  say "  attention: compare attention-legacy with attention-current. Keep current only when it is at least as fast and the pictures are equally good."
  say "  VAE: vae-untiled is optional. Use it only if it completed, did not swap and materially reduced decode time."
  say "  steps: compare balanced-8 and balanced-12 side by side. Prefer 8 unless 12 fixes a visible defect."
  say "  model: this benchmark holds the pinned Z-Image Turbo Q4 model constant. It cannot claim another model is faster or better without a separately pinned, licensed model and a like-for-like test."
  say "  node role: do not run parallel image jobs on this 24 GB Mac; compare the selected profile with the NVIDIA node before assigning production traffic."
else
  production_seconds=$(awk -F '\t' '$1 == "production" { print $6 }' "$B")
  if [ "$production_seconds" -gt 1800 ]; then
    say "Recommendation: use this Mac for drafts, overnight work and failover; run --benchmark before choosing an everyday profile."
  else
    say "Recommendation: run --benchmark before choosing an everyday profile."
  fi
fi
say "Benchmark data: $B"
say "Send back: $R, $B and production.png"
