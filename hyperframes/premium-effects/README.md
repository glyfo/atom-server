# Premium Effects

Offline, deterministic HyperFrames overlays. Select with `tools/select.py`, validate with `tools/validate.py`, then vendor only selected packages into a portable project with `tools/assemble.py`. Every effect is local, seek-safe, and has a fallback.

Each assembled project gets a GSAP bootstrap that registers its effects in the HyperFrames timeline contract. A one-scene plan binds to the only `[data-composition-id]` root automatically. Multi-scene projects must set `composition_id` on every scene before selection, so an effect cannot be applied to the wrong composition:

```json
{"id":"proof-01","role":"proof","composition_id":"proof-scene"}
```

The generated bootstrap reuses an authored `window.__timelines[composition_id]` when present; otherwise it creates a paused timeline and registers it. The declared `data-duration` remains the minimum seekable duration.

Before submitting a portable project, run the local preflight gate. It verifies selected-file hashes, the single integration block, pinned GSAP, declared effects, and composition bindings without requiring a GPU node:

```sh
python3 tools/validate_project.py /path/to/project
```
