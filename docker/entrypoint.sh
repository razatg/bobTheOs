#!/bin/sh
set -eu

APP_ROOT=/app
STATE_ROOT=${BOB_STATE_ROOT:-/data/client}

if [ ! -x "$APP_ROOT/bob" ]; then
  echo "Bob CLI launcher is missing from the image: $APP_ROOT/bob" >&2
  exit 1
fi

# Codex's and Claude's shells and plugin runs all run inside bubblewrap, each set up its own way. There is no
# unsandboxed mode, so test the real sandboxes and refuse to start rather than fail halfway through a chat.
if ! (cd "$APP_ROOT" && uv run --no-sync python -m server.sandbox_check); then
  exit 1
fi

SECRET_ROOT=${BOB_SECRET_ROOT:-/data/secrets}
if [ ! -w "$SECRET_ROOT" ]; then
  echo "Bob cannot write its secret store $SECRET_ROOT (owned by another user). Fix once with:" >&2
  echo "  docker compose exec -u root web chown -R $(id -u):$(id -g) $SECRET_ROOT" >&2
fi

mkdir -p \
  "$STATE_ROOT/.bob" \
  "$STATE_ROOT/data" \
  "$STATE_ROOT/garf/outputs" \
  "$STATE_ROOT/logs" \
  "$STATE_ROOT/wiki" \
  "$STATE_ROOT/validation"

# Keep the repository's historical relative paths visible to the agent and
# skills, while the actual directories live in the persistent client volume.
for path in .bob data garf/outputs logs wiki validation; do
  target="$STATE_ROOT/$path"
  link="$APP_ROOT/$path"
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    echo "refusing to replace non-symlink state path: $link" >&2
    exit 1
  fi
  mkdir -p "$(dirname "$link")"      # garf/ isn't in git, so a fresh clone's image has no /app/garf
  ln -sfn "$target" "$link"
done

exec "$@"
