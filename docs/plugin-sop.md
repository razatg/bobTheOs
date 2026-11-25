# Plugin SOP: keys and APIs

How a plugin that calls an outside API (DV360, Meta, GA4, an internal service) gets its key, without the
key going through chat or into the plugin's files.

## Plugin authors (and Plugin Builder)

1. Work from files first: every command takes its data with `--input` options (CSV exports), so the
   plugin runs and is tested without any key.
2. Add the API as a fetch step that writes the same CSV the analysis reads.
3. Read the key only from the JSON file named by `BOB_SECRETS_FILE`:

   ```python
   path = os.environ.get("BOB_SECRETS_FILE")
   key = json.loads(Path(path).read_text()).get("service_account") if path else None
   ```

   No key: use the `--input` files.
4. Never put a key in code, in a file in the plugin, or in chat.
5. Use libraries on Bob's list (`google-auth` and `google-api-python-client` are on it).

## Admin

1. The key reaches the Admin directly (a password manager share), never through Bob's chat.
2. Admin → Plugins → the plugin: add to PACKAGE.YAML and SAVE.

   ```yaml
   secrets:
     service_account: DV360 service account JSON    # name: label shown on the form
   network: [oauth2.googleapis.com, displayvideo.googleapis.com, doubleclickbidmanager.googleapis.com]
   ```

   A personal plugin stays personal; its author keeps using it, still without keys or network.
3. MAKE AVAILABLE TO CLIENT (or publish it and switch it on for the client).
4. Admin → Clients → the client → Plugins → the plugin → CONNECTION: paste the key, SAVE. It shows
   CONNECTED. Only that plugin's runs in that client get the key; Bob's chat never sees it.

## DV360 service account

1. In Google Cloud: enable the Display & Video 360 API and the DoubleClick Bid Manager API, create a
   service account (no project roles), and create a JSON key for it.
2. In DV360: Settings → User management → add the service account's email as **Read only** on the chosen
   advertisers.
3. Send the JSON to the Bob Admin directly; the Admin follows the steps above.

To cut access: delete the key in Google Cloud, or remove the service account from DV360.
