# Image generation

Use Bob's `bob_plugin_run` tool (plugin `creative-studio`, command `create-image`) with the images to work from, a confirmed brief and a run id.
Write each brief to `.bob/creative-briefs/<run-id>-<stage>.json` (the conversation's private state, not
`wiki/`).

```bash
./bob run creative-studio create-image --new-run --run-id <run-id> --brief .bob/creative-briefs/<run-id>-edit.json \
  --image-set <image-set.json> [--reference <file>] [--guide <guide.md>]
```

Every later stage, feedback edit, regeneration or review uses the same `--run-id` without `--new-run`.
The command refuses to create a run twice or to continue one that does not exist.

## Edit (one output per image, same size)

For a controlled improvement of each given image. Preserve its proposition, approved copy, key subject,
brand treatment, broad composition and size; the improvement must be obvious at normal size, never an
imperceptible polish or a pixel-for-pixel restaging. Guidance may inform an edit but is not required.

```json
{"mode": "edit", "stage": "edit", "confirmed": true, "title": "Sharper monsoon offer",
 "goal": "Retain the proposition and simplify the hierarchy",
 "edits": [{"image_id": "123", "prompt": "Keep the image recognisable; reduce the supporting copy."}]}
```

## Concept (masters, then adaptations)

For refreshes, new creatives and user references. It needs the user's intent (text, a reference image,
or both) and design guidance (`--guide`). Group the images into genuinely coherent creative families and
agree one master per family; repeated images are evidence, not extra jobs.

```json
{"mode": "concept", "stage": "masters", "confirmed": true, "title": "Railway arrival refresh",
 "user_request": "Refresh the proposition with a cleaner visual treatment",
 "concepts": [{"concept_id": "railway-arrival", "image_ids": ["123", "456"],
               "instruction": "Retain the arrival promise and transport context"}]}
```

Each master is 1200x1200 and is a concept approval surface. After the user approves a master, adapt it
in the same run:

```json
{"mode": "concept", "stage": "adaptations", "confirmed": true,
 "adaptations": [{"master_name": "master-railway-arrival-v1.png", "formats": ["horizontal", "square", "vertical"],
                  "method": "python"}]}
```

Formats are horizontal 1200x628, square 1200x1200 and vertical 1200x1500; ask only for the formats the
user agreed. `python` keeps the whole master over an extended background and never stretches it. If a
ratio needs a real re-layout, reject that result and rerun the format with `"method": "ai"` and a specific
`instruction`. Including `square` approves the master itself for use. An adaptation can stand in for the
master's images of the same format.

## Writing the brief

- Apply [creative-direction.md](creative-direction.md). Ordinary creative input is soft direction;
  exact copy and factual, offer, legal, brand, language, scope and approval constraints are hard.
- Classify the distance: an edit stays recognisable, an adaptation keeps the approved concept while
  recomposing it, a new concept uses images for identity and facts but creates a new visual structure
  unless the user asks for a close adaptation.
- Build each `prompt` or `instruction` from the minimum sufficient context: the outcome and exact copy,
  what each image contributes, only the guidance that governs this output, and exclusions that prevent a
  known failure. Never pass whole guidance documents, performance tables or workflow prose to the model.
- Omit `model` for the catalog default; use the approved Pro model only for complex design, product
  detail or precise text.

## Visual review

Before presenting, inspect every pending output and record one review covering exactly
`brief_fidelity`, `copy_accuracy`, `brand_fidelity`, `creative_transformation`, `composition`,
`visual_integrity` and `design_guidance`. Judge `creative_transformation` by route (an edit is visibly
improved yet recognisable; an adaptation keeps the idea; a new concept is not a reskin). Each value is
`passed` or `failed`; a failure needs an issue and a pass has none.

```bash
./bob run creative-studio create-image --run-id <run-id> --visual-review .bob/creative-briefs/<run-id>-review.json
```

```json
{"reviews": [{"name": "master-railway-arrival-v1.png", "checks": {"brief_fidelity": "passed", "copy_accuracy": "passed",
  "brand_fidelity": "passed", "creative_transformation": "passed", "composition": "passed",
  "visual_integrity": "passed", "design_guidance": "passed"}, "issues": []}]}
```

Failed outputs stay off the page. A weak output can be regenerated in the same run as `v2`, `v3`.

## The page

The run page shows the images worked from and the reviewed outputs, each with its production method and
a details page (the sanitised request for AI generation, or the tool for a deterministic adaptation).
Its `creative.json` lists every output with its status and the image ids it can stand in for.
