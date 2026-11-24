# package.yaml

```yaml
name: dv360-pacing            # lowercase letters, digits, dashes; unique
version: 1
owner: ana@example.com
use_when: >-                  # one or two sentences: when Bob should use this plugin
  DV360 delivery and pacing questions by advertiser, insertion order and line item.
python: [pandas]              # libraries the scripts import (only with commands)
inputs:                       # data each resource holds (only with commands); sample files in data/<name>/
  - name: delivery
    description: DV360 delivery report export (CSV)
commands:                     # optional; a plugin of skills only has none
  pacing: python tools/pacing.py --input {inputs.delivery}
resources: true               # false when it needs no data of its own (everyone in the client can use it)
produces: [analysis]          # what its work is saved as: analysis, proposal, review, creative, report
```

- A command runs `python tools/<script>.py` with options. `{inputs.<name>}` is the resource's file for that
  input and `{data}` is a folder it may write to. Files named on the command line in chat are copied in.
- Fields set later by the Admin, not by you: `secrets` (keys, entered on the client's Plugins tab) and
  `network` (sites it calls). Do not add them to a personal plugin; it would not run.
- Plugins can hand work to each other: `produces: [image-set]` / `accepts: [creative]` use Bob's handoff
  formats (an image set of images to work from; a creative of outputs made from them).
