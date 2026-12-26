# Premium Effects

Eight small HyperFrames effects with deterministic selection, explicit fallbacks, project-local files, and a preflight check. The package has no Python dependencies. The rendered project uses Atom's pinned HyperFrames runtime and GSAP `3.15.0`; the producer maps that pinned GSAP URL to its local runtime copy during remote rendering.

## Use the library

Run these commands from the repository root. Start with an existing HyperFrames project whose `index.html` contains a `data-composition-id` root. A single scene JSON object or a JSON array of scenes needs an `id` and a supported `role` (`hook`, `proof`, `process`, `image`, or `cta`). Add `composition_id` for every scene when assembling multiple scenes.

Starter files are in `examples/scene.json` and `examples/index.html`. Copy the HTML into your project and edit the text and design before assembling.

```sh
python3 hyperframes/premium-effects/tools/validate.py hyperframes/premium-effects/catalog.json
python3 hyperframes/premium-effects/tools/select.py scene.json --project-id campaign-01 --theme hyperframes/premium-effects/themes/editorial-premium.json > plan.json
python3 hyperframes/premium-effects/tools/assemble.py hyperframes/premium-effects /path/to/hyperframes-project plan.json
python3 hyperframes/premium-effects/tools/validate_project.py /path/to/hyperframes-project
```

`select.py` is deterministic for a given scene and project ID. Given a JSON array, it selects across the project in order and respects each catalog `max_per_video` cap, using the declared fallback when available. If all allowed effects for a role are used, that scene remains unanimated by this library. `assemble.py` copies only selected effects into the project, writes `premium-effects-manifest.json`, and replaces its own integration block on repeat runs. It validates the plan and composition targets before writing. Keep the resulting manifest with the project; it records the selected effects and SHA-256 for every assembled library file.

The scene root can opt into effects with these markers:

| Effect | Marker inside the composition root |
| --- | --- |
| `kinetic-headline` | `[data-premium="headline"]` |
| `metric-grid` | one or more `[data-premium="metric"]` elements |
| `flow-rail` | `[data-premium="flow"]` |
| `caption-keyword` | one or more `[data-premium="keyword"]` elements |
| `parallax-photo` | `[data-premium="photo"]` |
| `light-leak` | `[data-premium="light-leak"]` |
| `whip-pan` | composition root itself |
| `cinematic-zoom` | composition root itself |

Effects whose marker is absent safely do nothing. Set `data-duration` on each composition root so the timeline remains seekable through the intended scene duration. For multiple scene plans, set a unique `composition_id` in every plan and a matching unique `data-composition-id` in the HTML.

## Runtime and rendering

The assembled project is portable within Atom's HyperFrames runtime: effects and styles are copied locally, while the pinned GSAP URL is resolved by the HyperFrames producer to the locally installed GSAP package. A plain browser opened outside that producer may try to fetch the URL, so use Atom's renderer for offline operation. This package does not install video-generation models; it only adds timeline effects to a HyperFrames composition.

The local preflight verifies project structure and hashes without contacting the Windows GPU node. It does not certify visual quality or GPU availability. Render through `remote.gpu` and inspect the output before using it in production.
