---
name: bob-static-images
description: "Use for Google Ads static image work: choose the account's LOW, campaign or named image assets for a creative plugin, keep the account's design guidance current, and publish approved images back into the ads."
---

# Google Ads static images

Google Ads chooses the images and publishes approved ones; a creative plugin (such as Creative Studio)
makes the new images. The two meet only through Bob's handoff files: Google Ads writes an `image-set`,
the creative plugin returns a `creative`. Neither runs the other's commands for it.

## Choose the images (writes an image set)

- **LOW performers:** default to the latest 15 days unless the user gives another window. Check
  `data-manifest` for the account, `creative_image_period` and exact dates before fetching. The account's
  impression cutoff is part of this query; do not claim to have assessed images below it. Aggregate that
  query for the same window and run `./bob suggest-static-variants --selection low --input <processed file>`.
- **Every image in a campaign:** resolve the exact campaign ID. `creative_image_inventory` is a
  current-link snapshot with no performance filter. Check today's pull in `data-manifest` before fetching;
  aggregate with `./bob aggregate --grain creative_period --source creative_image_inventory --from <date>
  --to <date> --customer <id>`, then `./bob suggest-static-variants --selection campaign --campaign-id <id>
  --input <processed file>`.
- **Named image assets:** resolve the IDs in the current image inventory and run
  `./bob suggest-static-variants --selection assets --asset-ids <ids> --input <processed inventory>`.

The command prints the image set's path. Check the image count and downloads before promising full
coverage; if an image could not be fetched, say which and continue only with an agreed smaller scope.
One image in several placements is one image; its placements stay in Google Ads' own record.

Route by intent, not by how images were found: LOW images get an **edit** (one output per image, same
size). "Refresh", "redesign", "new creative" or "change all images" get a **concept** (one master per
coherent family, then adaptations), even for named assets.

## Design guidance

A new concept needs the account's guidance: `wiki/<customer ID>/design/DESIGN.md` and
`DESIGN_STRATEGY.md`. If either is missing or stale, create both first with
[design-guide.md](references/design-guide.md). Hand them to the creative plugin as its guidance files.
An edit may use them but does not need them.

## Hand over

Give the creative plugin the image set's path, the guidance files and the agreed brief (see that
plugin's own skill for its brief format). Its outputs are review-only.

## Publish (separate approval)

Only after an explicit chat instruction such as "make all live" or "make <name> live":

```bash
./bob static-variants-propose --creative wiki/<page>.files/creative.json
```

It prints the replacements and the proposal's `plan_hash`. Show the user the replacements; once they
approve them, publish with `bob_make_live`: plugin `google-ads`, command `static-variants-apply`, plan =
the printed proposal, approval_hash = its `plan_hash`.

"Make all live" means every `ready` output of the latest creative presented for this account; a named
instruction applies only that output. The propose command builds the plan from the creative's outputs and
this account's own placement record and checks sizes and placements offline; Bob checks the user's write
permission when making it live, and the approval covers the exact image files. If it reports placements that cannot be resolved, stop and tell the user
which images they are. A creative made from images that did not come from this account cannot be
published here. Generation, viewing and editing guidance are never publishing approval.
