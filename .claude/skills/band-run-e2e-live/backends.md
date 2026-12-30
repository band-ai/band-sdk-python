# Lanes that need local infrastructure

Setup for the `backends`, `opencode` and `letta` lanes of
[band-run-e2e-live](SKILL.md).

## backends lane — use the setup scripts

The canonical setup is **`.github/scripts/setup-codex.sh`**, `setup-copilot.sh`,
`setup-cursor.sh` and `setup-omp.sh` (invoked by the `backends` job in
`.github/workflows/e2e.yml`, gated on `if: matrix.lane == 'backends'`). Read them
first — they are the source of truth for what this lane needs. They install the CLIs,
authenticate, and export `CODEX_CWD` / `E2E_CODEX_CWD_IS_DISPOSABLE` to later steps
via **`$GITHUB_ENV`** (CI-only; **not** GitHub secrets, and the scripts won't run
verbatim locally because `$GITHUB_ENV` is unset).
Locally, do the equivalent:

- **codex** (`setup-codex.sh`): use the pinned CLI versions in that script.
  Inspect the installed CLI's auth/config options before setup. Reuse suitable
  existing auth, or use a verified process-scoped credential/state mechanism
  for the test process; do not run the CI script's global login replacement
  against a developer's personal profile. Load provider keys from `.env.test`
  without printing them. If isolated auth cannot be configured, report that
  setup requirement before changing the user's saved login.
  In `.env.test`, set `CODEX_CWD` to an existing disposable directory outside
  the repository and `E2E_CODEX_CWD_IS_DISPOSABLE=true`. A temporary directory
  is valid for a run when recreated and cleaned up by that run; a saved path
  must still exist. The model default comes from `core/defaultmodels.py`.
- **copilot_acp / cursor_acp / omp_acp** (`setup-copilot.sh`, `setup-cursor.sh`,
  `setup-omp.sh`): copilot_acp is Anthropic BYOK — the gate is the `copilot` CLI plus
  `ANTHROPIC_API_KEY`, no login. Baseline spawns set `COPILOT_AUTO_UPDATE=false`, so
  they run the *installed* CLI, not a newer one in your package cache: install the
  version `setup-copilot.sh` pins (into a scratch `npm --prefix`, pointed at with
  `COPILOT_COMMAND`, to leave your own `copilot` alone). cursor_acp needs the `agent` CLI plus
  `CURSOR_API_KEY` (CI) or a local `agent login`; omp_acp needs Bun ≥ `OMP_MIN_BUN`, a
  working `omp`, and a provider key for `OMP_MODEL`. The native `omp` adapter
  (`Dep.OMP_NATIVE`) also needs the `band-sdk[omp]` extra and a working
  `omp --mode rpc`.
- The backends lane also runs the editor-facing ACP path
  (`tests/integrations/acp/test_e2e_codex_acp.py`, against the installed `codex-acp`)
  after the baseline run.
- Verify the requirement gate without spending an LLM call:
  ```bash
  E2E_TESTS_ENABLED=true BAND_E2E_LANE=backends uv run --all-packages python -c "
  from tests.e2e.baseline.settings import BaselineSettings
  from tests.e2e.baseline.toolkit.deps import Dep, requirement_reason
  s = BaselineSettings()
  for d in (Dep.CODEX_CLI, Dep.CODEX_CWD, Dep.COPILOT_CLI, Dep.CURSOR_CLI, Dep.OMP, Dep.OMP_NATIVE):
      r = requirement_reason(d, s); print(d.value, 'OK' if r is None else f'MISSING -> {r}')
  "
  ```

## opencode lane — a local OpenCode server

OpenCode has its own lane for the server its job stands up, and runs on Anthropic with
our own key. **`.github/scripts/setup-opencode.sh`** (gated on
`if: matrix.lane == 'opencode'`) is the source of truth; it exports
`OPENCODE_BASE_URL` / `E2E_OPENCODE_BASH_ASKS` via `$GITHUB_ENV` (CI-only). Locally:

- Use the script's pinned version and
  config JSON, but put `opencode.json` only in this run's disposable server
  working directory (the script verifies this placement across platforms).
  Do not overwrite `~/.config/opencode/opencode.json`. Load
  `ANTHROPIC_API_KEY` from `.env.test` into the server process, start it
  from that directory on a free loopback port, and track its process handle
  and log. Poll `/global/health` with a bounded deadline before testing;
  terminate and await the owned server during cleanup.
  Set `OPENCODE_BASE_URL` to that server and declare
  `E2E_OPENCODE_BASH_ASKS=true` only when its `bash` permission is `ask`.
  The manual-approval smoke needs a real `permission.asked`; server rules,
  rather than adapter `approval_mode`, determine whether it is raised.
- Verify the requirement gate without spending an LLM call:
  ```bash
  E2E_TESTS_ENABLED=true BAND_E2E_LANE=opencode uv run --all-packages python -c "
  from tests.e2e.baseline.settings import BaselineSettings
  from tests.e2e.baseline.toolkit.deps import Dep, requirement_reason
  s = BaselineSettings()
  for d in (Dep.OPENCODE_SERVER, Dep.OPENCODE_BASH_ASKS):
      r = requirement_reason(d, s); print(d.value, 'OK' if r is None else f'MISSING -> {r}')
  "
  ```

## letta lane — dockerized Letta server, self-hosted MCP

Letta runs the `@per_adapter` matrix fan plus its own smokes
(`smoke/adapters/test_letta.py`). The adapter self-hosts its Band MCP server
**inside the pytest process**; the dockerized Letta calls back into it via
`host.docker.internal` — so the only infra to stand up is the Letta server.
**Use the CI script, not a bare `docker run`** — besides the host-gateway alias
and health-wait it patches Letta's MCP URL guard inside the container (Letta
rejects MCP hostnames resolving to non-public IPs; the docker-host callback is
one, and without the patch tool discovery returns zero tools and every cell
fails):

```bash
# Load OPENAI_API_KEY from the repo-root .env.test into this process first.
GITHUB_ENV=/dev/null .github/scripts/setup-letta.sh
```

The script owns a container named `letta-server`; check for an existing container
before starting it and do not replace another run's container. Remove only the
container this run created after testing, including on failed setup.

Then in `.env.test`:

- `LETTA_BASE_URL=http://localhost:8283` — **required**; the settings default is
  Letta Cloud, and `Dep.LETTA` would then demand a `LETTA_API_KEY`.
- `OPENAI_API_KEY` — required for a self-hosted server (it makes the Letta
  server's own LLM calls; `Dep.LETTA` gates on the key for the provider
  `LETTA_MODEL`/`LETTA_EMBEDDING` name — OpenAI by default).
- Leave `MCP_SERVER_URL` **unset** — setting it switches the builder to an
  external band-mcp instead of the self-hosted server.
- `LETTA_MCP_ADVERTISED_HOST` defaults to `host.docker.internal` (right for the
  docker run above); set `127.0.0.1` only for a natively-run Letta.

```bash
E2E_TESTS_ENABLED=true BAND_E2E_LANE=letta uv run --all-packages pytest tests/e2e/baseline/ -v --no-cov
```

Gotcha: agents are created with `LETTA_EMBEDDING` (default
`openai/text-embedding-3-small`) — Letta's docker server rejects agent create
without an embedding model.

Gotcha: Letta runs the pinned `LETTA_SELF_HOSTED_MODEL` at reasoning effort
`"none"`, so the builder sets `LETTA_SELF_HOSTED_MODEL_SETTINGS`
(`band.core.defaultmodels`) through `model_settings`. Overriding `LETTA_MODEL`
drops that setting and runs the new model at Letta's own defaults.
