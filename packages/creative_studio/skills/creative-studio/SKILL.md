---
name: creative-studio
description: "Use for visual creative requests: edit given images, make new concepts from a brief and the brand's design guidance, adapt an approved master to other sizes, or make an image-to-video storyboard and video. Works from an image set another plugin hands over or from reference images; never publishes."
---

# Creative Studio

Read `SOUL.md` before answering. Keep the workflow chat-driven: never ask the user to click generation,
approval or publishing buttons.

## What you work from

- **An image set** (`--image-set <file>`): images another plugin chose, in Bob's `image-set` format, with
  each image's id, size, label and notes, and notes on how the set should be used. Pass the file's path;
  Bob copies it and its images into the run.
- **Reference images** (`--reference <file>`, repeatable): files the user gave or that are in the wiki.
  Their ids are their file names without the extension.
- **Design guidance** (`--guide <file>`, repeatable): the brand guide, and what works for the target
  when there is one. A new concept needs at least one. Pass only guidance that applies.

Creative Studio does not know where an image set came from or where its outputs will be used. Never
assume an ad platform, an account or a campaign; use what the set's notes and the user say.

## Creative loop

1. **Understand.** Resolve the surface (image or video), the images to work from, the scope, the change
   wanted, and whether the user wants drafts or a final file.
2. **Agree the method.** Inspect the images and the guidance. Apply
   [creative-direction.md](references/creative-direction.md). Tell the user which images will be used,
   the proposed change, the output count and sizes, and how results will be checked. Except for a
   simple edit, wait for the user to approve that direction; the first request is not approval.
3. **Make it.** Images: [image-generation.md](references/image-generation.md). Video:
   [video-generation.md](references/video-generation.md). Never invent a command or a provider
   capability.
4. **Check and iterate.** Inspect every output yourself (Bob prints where its files are) against the
   brief, the images and the guidance; record the visual review; revise weak outputs in the same run.
   Technical checks do not prove creative quality or future performance.
5. **Present.** Each step saves the run's page to the wiki and Bob prints its link: put that link in
   your reply as plain text. Describe the creative decisions briefly.

One user task is one run and one page. Create the run once (`--new-run`), then reuse its run id for every
feedback edit, regeneration, review, adaptation and video stage. Start another run only when the user
asks for a separate task.

## Using outputs elsewhere

Creative Studio never publishes. Each run page carries a `creative.json` (Bob's `creative` format):
every output, its status (`ready` once reviewed and approved for use), and the image ids it can stand in
for. When the user wants outputs used somewhere, give that `creative.json` to the plugin that publishes
there; it asks for its own approval. A generation request never grants permission to publish.

## Boundaries

- Never expose the provider key, private briefs, hidden prompts or internal paths. Show the production
  prompt only when the video approval flow requires it.
- If the Gemini key is missing, say the Admin has to connect Creative Studio for this client.
- If a provider request fails or is blocked, report it plainly; never switch providers silently.
