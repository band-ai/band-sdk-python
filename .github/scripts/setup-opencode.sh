#!/usr/bin/env bash
# Install + start the OpenCode server for the `opencode` e2e lane.
#
# Reads ANTHROPIC_API_KEY (job env, the provider key) and
# OPENCODE_SERVE_LOG (job env, the checkout-relative server log path), and exports
# OPENCODE_BASE_URL / E2E_OPENCODE_BASH_ASKS of the running server to later steps
# via $GITHUB_ENV.
set -euo pipefail

# Pinned: an unpinned global install lets the CLI float between runs, so a server
# behaviour change lands as an unrelated-looking lane failure. Bump deliberately.
OPENCODE_VERSION="${OPENCODE_VERSION:-1.18.4}"

# Fail here, not at every cell's first model call: the serve starts without it.
: "${ANTHROPIC_API_KEY:?ANTHROPIC_API_KEY is required for the opencode serve}"

npm install -g "opencode-ai@${OPENCODE_VERSION}"

# The unsecured localhost server reads the key via the {env:...} substitution.
# small_model keeps session titling on a cheap model of the same provider:
# band.core.defaultmodels.ANTHROPIC_SMALL_MODEL (the JSON is not expanded).
read -r -d '' OPENCODE_CONFIG_JSON <<'JSON' || true
{
  "$schema": "https://opencode.ai/config.json",
  "small_model": "anthropic/claude-haiku-4-5",
  "provider": {
    "anthropic": { "options": { "apiKey": "{env:ANTHROPIC_API_KEY}" } }
  },
  "permission": {
    "bash": "ask"
  }
}
JSON

# Serve from an empty throwaway dir: opencode is a coding agent with shell/read/grep
# tools, so in the repo checkout a model can wander into the source instead of
# replying. An empty cwd keeps it on task.
workdir="$(mktemp -d)"
# The server's own loop, permission and session records explain a turn the
# adapter logs can't; the e2e workflow uploads this file.
serve_log="$PWD/${OPENCODE_SERVE_LOG:?OPENCODE_SERVE_LOG is required}"
mkdir -p "$(dirname "$serve_log")"
mkdir -p ~/.config/opencode
printf '%s\n' "$OPENCODE_CONFIG_JSON" > ~/.config/opencode/opencode.json
# Keep a project-local copy so the serve cwd has the same config on every platform.
printf '%s\n' "$OPENCODE_CONFIG_JSON" > "$workdir/opencode.json"
serve_args=(serve --hostname 127.0.0.1 --port 4096 --print-logs --log-level INFO)
if [[ "${RUNNER_OS:-}" == Windows || "$OSTYPE" == msys* ]]; then
  # OpenCode installs its plugin in-process on first use. On a cold runner
  # that can exhaust memory or block the event stream for over two minutes.
  npm install --prefix "$(cygpath -w "$HOME/.config/opencode")" --ignore-scripts \
    --no-audit --no-fund --save-exact "@opencode-ai/plugin@${OPENCODE_VERSION}"

  # Start npm's .cmd shim outside Git Bash and let cmd own both log streams.
  win_workdir="$(cygpath -w "$workdir")"
  win_log="$(cygpath -w "$serve_log")"
  # shellcheck disable=SC2016 # PowerShell expands its own environment variables.
  OPENCODE_WORKDIR="$win_workdir" OPENCODE_LOG="$win_log" OPENCODE_ARGS="${serve_args[*]}" \
    powershell -NoProfile -Command '
      $cmd = "/d /c opencode.cmd $env:OPENCODE_ARGS > `"%OPENCODE_LOG%`" 2>&1"
      Start-Process -FilePath $env:ComSpec -NoNewWindow -WorkingDirectory $env:OPENCODE_WORKDIR -ArgumentList $cmd
  '
else
  ( cd "$workdir" && nohup opencode "${serve_args[@]}" >"$serve_log" 2>&1 & )
fi
ready=false
for _ in $(seq 1 30); do
  # --max-time bounds each attempt: without it, a server that accepts the
  # connection but never finishes the response wedges this loop (and the
  # whole job, up to its 240-minute timeout) on a single curl call instead
  # of retrying and failing loudly within the intended ~60s budget.
  if curl -fsS --max-time 5 http://127.0.0.1:4096/global/health; then ready=true; break; fi
  sleep 2
done
# Fail loudly if the server never came up (covers a server that died on launch —
# the backgrounded subshell's exit status doesn't surface that). Otherwise the step
# would go green with a dead server and the lane would fail opaquely at test time.
if [ "$ready" != true ]; then
  echo "OpenCode server did not become healthy on :4096" >&2
  tail -50 "$serve_log" 2>/dev/null || true
  exit 1
fi
{
  echo "OPENCODE_BASE_URL=http://127.0.0.1:4096"
  # The `"bash": "ask"` rule above is what makes the server raise a real
  # permission.asked; the manual-approval smoke requires that declared (Dep.
  # OPENCODE_BASH_ASKS), so it fails naming the reason against any other serve.
  echo "E2E_OPENCODE_BASH_ASKS=true"
} >> "$GITHUB_ENV"
