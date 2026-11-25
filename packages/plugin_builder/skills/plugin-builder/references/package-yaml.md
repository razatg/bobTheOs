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
- Fields the Admin adds, not you: `secrets` (keys) and `network` (sites it calls). Never ask for a key in
  chat, and never put one in a file. If the plugin should also fetch from an API, write that part as below
  and tell the user their Admin adds the key; until then the plugin works on the files it is given.

## A plugin that can fetch from an API

The Admin later adds to package.yaml, for example:

```yaml
secrets:
  service_account: DV360 service account JSON
network: [oauth2.googleapis.com, displayvideo.googleapis.com]
```

and pastes the key on the client's Plugins tab. Write the script so that:

1. It reads the key only from the JSON file named by `BOB_SECRETS_FILE`, if that variable is set:
   `json.loads(Path(os.environ["BOB_SECRETS_FILE"]).read_text())["service_account"]`.
2. With no key (a personal plugin, a test, or an Admin who has not added it), it uses the `--input` files.
3. The fetch step only writes the same CSV the analysis reads, so the maths has one path.
4. Libraries come from Bob's list (`google-auth` and `google-api-python-client` are on it).
- Plugins can hand work to each other: `produces: [image-set]` / `accepts: [creative]` use Bob's handoff
  formats (an image set of images to work from; a creative of outputs made from them).
