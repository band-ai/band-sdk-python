#!/usr/bin/env bash
# Install Bun and pin OMP (@oh-my-pi/pi-coding-agent) for the `backends` e2e lane.
# One global binary serves both the native `omp` and the ACP-bridged `omp_acp` cells.
set -euo pipefail

OMP_PACKAGE="${OMP_PACKAGE:-@oh-my-pi/pi-coding-agent@18.8.9}"
OMP_MIN_BUN="${OMP_MIN_BUN:-1.3.14}"

if ! command -v bun >/dev/null 2>&1; then
  if [[ "${RUNNER_OS:-}" == Windows || "$OSTYPE" == msys* ]]; then
    # The Windows runner lacks the unzip command required by Bun's Bash installer.
    powershell -NoProfile -Command "irm https://bun.sh/install.ps1 | iex"
  else
    curl -fsSL https://bun.sh/install | bash
  fi
  export BUN_INSTALL="${BUN_INSTALL:-$HOME/.bun}"
  export PATH="$BUN_INSTALL/bin:$PATH"
  bun_bin="$BUN_INSTALL/bin"
  if command -v cygpath >/dev/null 2>&1; then
    bun_bin="$(cygpath -w "$bun_bin")"
  fi
  if [[ -n "${GITHUB_PATH:-}" ]]; then
    printf '%s\n' "$bun_bin" >> "$GITHUB_PATH"
  fi
fi

bun_version="$(bun --version)"
IFS=. read -r bun_major bun_minor bun_patch <<< "$bun_version"
IFS=. read -r required_major required_minor required_patch <<< "$OMP_MIN_BUN"
if (( bun_major < required_major \
  || (bun_major == required_major && bun_minor < required_minor) \
  || (bun_major == required_major && bun_minor == required_minor && bun_patch < required_patch) )); then
  echo "Bun >= $OMP_MIN_BUN is required; found $bun_version" >&2
  exit 1
fi

bun --version
bun install -g "${OMP_PACKAGE}"
omp --version
omp acp --help >/dev/null
omp --mode rpc --help >/dev/null

echo "OMP ready (package=${OMP_PACKAGE}, min Bun=${OMP_MIN_BUN})"
