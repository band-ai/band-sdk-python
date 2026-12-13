#!/usr/bin/env bash
# Run each selected baseline cell once and preserve its first-attempt scorecard.
set -uo pipefail

: "${FINAL:?FINAL scorecard path is required}"

log_level="${BAND_E2E_LOG_LEVEL:-INFO}"
pytest_args=(
  -p no:rerunfailures
  --log-cli-level="$log_level"
  --log-level="$log_level"
)
if [ -n "${BAND_E2E_TEST_SELECTOR:-}" ]; then
  if [ "${BAND_E2E_FIRST_ATTEMPT_DIAGNOSTICS:-false}" != "true" ]; then
    echo "BAND_E2E_TEST_SELECTOR requires first-attempt diagnostics." >&2
    exit 2
  fi
  pytest_args+=(-k "$BAND_E2E_TEST_SELECTOR")
fi

if [[ "${RUNNER_OS:-}" == Windows && "${BAND_E2E_LANE:-}" == opencode && -n "${OPENCODE_BASE_URL:-}" ]]; then
  if ! curl -fsS --max-time 5 "${OPENCODE_BASE_URL%/}/global/health" >/dev/null; then
    echo "::error::OpenCode server unreachable before baseline tests" >&2
    tail -50 "${OPENCODE_SERVE_LOG:-}" >&2 || true
    exit 1
  fi
fi

BAND_E2E_SCORECARD_JSON="$FINAL" uv run pytest tests/e2e/baseline/ -v -s --no-cov "${pytest_args[@]}"
code=$?
if [ ! -f "$FINAL" ]; then
  echo "::error::baseline pytest produced no scorecard at $FINAL" >&2
  exit 1
fi
exit "$code"
