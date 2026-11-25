# Plugin SOP: plugins that call an API

How a Bob plugin gets data from an outside API (Meta, Google, TikTok, an MMP, an internal service) without
the key ever going through chat or into the plugin's files.

**In short:** the plugin works from files first. The Admin adds the key and the sites it may call. Bob hands
the key only to that plugin's runs, for that client.

---

## 1. Plugin authors (and Bob's Plugin Builder)

1. **Files first.** Every command takes its data with `--input` options (CSV exports), so the plugin runs
   and is tested with no key at all.
2. **The API is a fetch step.** It writes the same CSV the analysis already reads, so the maths has one path.
3. **Read keys only from Bob's secrets file:**

   ```python
   import json, os
   from pathlib import Path

   path = os.environ.get("BOB_SECRETS_FILE")
   secrets = json.loads(Path(path).read_text()) if path else {}
   key = secrets.get("api_key")          # the name the Admin used in package.yaml
   if not key:
       ...                               # no key: use the --input files
   ```

4. **Never** put a key in code, in a file inside the plugin, or in chat.
5. **Libraries** must be on Bob's approved list. Python's standard library (`urllib`), `google-auth` and
   `google-api-python-client` are fine; ask the Admin to approve anything else.
6. **Tell the Admin** which keys (a name and a label each) and which sites (hosts) the plugin needs.

## 2. The person who owns the API account

1. Create a **system user / service account / API token** for Bob, not a personal login. It should be:
   - read-only,
   - limited to the accounts or advertisers Bob needs,
   - not tied to one person, so it keeps working when people change roles.
2. Send the key **straight to the Bob Admin** (a password manager share or similar). Never through Bob's
   chat, Slack threads or email.

## 3. Bob Admin

1. **Admin → Plugins → the plugin:** add to PACKAGE.YAML, then SAVE.

   ```yaml
   secrets:                      # name: label shown on the form
     api_key: Meta system-user token
   network:                      # the only sites the plugin may call
     - graph.facebook.com
   ```

   A personal plugin stays personal after this. Its author keeps using it, still without keys or network.
2. **Make it available:** MAKE AVAILABLE TO CLIENT (personal plugins), or GO LIVE and switch it on for the
   client.
3. **Admin → Clients → the client → Plugins → the plugin → CONNECTION:** paste each key and SAVE. The pill
   shows **CONNECTED**.

Each client has its own keys. To rotate a key, paste the new value; leaving a field blank keeps the old one.

## Examples

| API | Keys in `secrets` | Sites in `network` |
|---|---|---|
| Meta Ads | `access_token: Meta system-user token` | `graph.facebook.com` |
| GA4 | `service_account: GA4 service account JSON` | `oauth2.googleapis.com`, `analyticsdata.googleapis.com` |
| DV360 | `service_account: DV360 service account JSON` | `oauth2.googleapis.com`, `displayvideo.googleapis.com`, `doubleclickbidmanager.googleapis.com` |
| AppsFlyer | `api_token: AppsFlyer API token` | `hq1.appsflyer.com` |
| Internal API | `api_key: Internal API key`, `base_url: API address` | the service's host |
| Basic auth | `username: Username`, `password: Password` | the service's host |

A JSON key file (Google service accounts) is pasted whole into one field.

### Google service account (DV360, GA4, Sheets)

1. **Google Cloud:** pick a project, enable the API(s) needed, create a service account (no project roles),
   and create a JSON key for it. If key creation is blocked, the org admin must allow it for that project.
2. **The product:** add the service account's email as a **read-only** user on the chosen accounts
   (DV360: Settings → User management; GA4: Admin → Property access management).
3. Send the JSON to the Bob Admin, who follows section 3.

## What this does not cover

- **Each user signing in with their own account** (per-user OAuth). Keys here are one per client, held by a
  system account.
- **APIs that only issue short-lived tokens through a browser login.** The plugin cannot refresh those.
- **Per-call approval.** An allowed site can be called on any URL.

## Cutting access

Delete the key in the API provider, or remove the system user / service account there. Then clear it on the
plugin's CONNECTION form.
