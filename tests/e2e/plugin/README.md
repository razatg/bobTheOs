# e2e-ads — Bob's end-to-end test plugin

A made-up ad platform's plugin, used only by Bob's end-to-end tests (`tests/e2e`). It talks to the fake platform
in `tests/e2e/platform.py` and uses each part of the plugin contract: an account id, resource and client
settings, an Admin key, each person's sign-in, the wiki, a proposal and the command that makes it live.
