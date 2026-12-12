# Changelog

Each version's changes, newest first. The Admin reads this before approving an update.

## 2

- Moved out of Bob into its own folder of `bobTheOs-plugins`; the code is unchanged.
- Contract ver_1.1: libraries pinned in `pyproject.toml` and `uv.lock`; every command says what it does and the
  options it takes, so Bob's agent sees them.
- Carries its own tests (`python -m unittest discover -s tests -t .`).
- No longer declares a `connection:`; each person's Google sign-in (`sign_in:`) is how it reaches Google Ads.
- Hints that named the old `lib/datapull.py` now name `./bob <command>`.

## 1

- Google Ads inside Bob: performance pulls and comparisons, creative and bid/budget proposals, changes made live
  through Bob's approval.
