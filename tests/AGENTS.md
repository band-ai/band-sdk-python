# tests

The [repository map](../AGENTS.md#testing-structure) lists the suites. The
[test conventions](../.claude/skills/band-python-test-conventions/SKILL.md)
are the bar for a test and its helpers; apply them before writing one.

## Where a test belongs

Every test must run either in PR CI or in the nightly E2E workflow
(`.github/workflows/e2e.yml`, mainly the live baseline in `tests/e2e/baseline`).
A test that needs the real platform belongs in the baseline; anything else runs
offline in CI against local peers. Do not add a suite that neither runs. Known
exceptions: `vscode_chat` tests (`tests/e2e/vscode`) drive a signed-in VS Code
window and can never run in CI, and the nightly's owner belongs to an
organization, so a baseline smoke for an owner without one runs only under such
a key.

`testpaths = ["tests"]`, so **every** test lives here — including tests for code
outside `src/band` (`band-bridge` -> `tests/bridge`, `docker/band_python_kit` ->
`tests/docker`, `.claude/skills` -> `tests/skills`). A `test_*.py` placed next to
non-package code is never collected by CI's bare
`uv run --all-packages pytest`; address the code under test through an anchor in
`tests/paths.py` instead.

A framework's tests live under its source name: `tests/adapters/<name>/` and
`tests/integrations/<name>/`, with concerns as subpackages (`crewai/turnend/`)
rather than sibling directories. A package-wide `importorskip` belongs only in
a subpackage whose every test needs the real dependency
(`tests/integrations/crewai/native/`); higher up, it silently skips the mocked
tests in CI's `test` job.

**One test class per file, one concern per class.** The conventions'
[one concern](../.claude/skills/band-python-test-conventions/SKILL.md#one-concern-per-test-no-in-test-branching)
section has the rule and how a suite becomes a package. Apply it to every test
file you add, and split a file you touch that breaks it.

Before writing a new E2E test or helper, read `tests/e2e/baseline/README.md`
— it documents the reusable baseline toolkit (provisioning, user ops, reply
capture, judge, assertions, fixtures) so you reuse it instead of rebuilding it.
To wire a new framework adapter into the matrix, follow
`tests/e2e/baseline/ADDING_AN_ADAPTER.md`.

## Opt-in suites

- `DOCKER_TESTS_ENABLED`: Set to `true` to run `docker_build`-marked tests (e.g. `tests/docker/test_band_python_kit.py`), which shell out to a real `docker build`/`docker run` (default: disabled; CI's `docker-kit` job sets it — a Docker daemon alone never opts a run in, so this needs the same explicit opt-in as `E2E_TESTS_ENABLED`)
- `VSCODE_CHAT_TESTS_ENABLED`: Set to `true` to run the `vscode_chat` tests, which drive a signed-in VS Code window and never run in CI (see `tests/e2e/vscode/README.md`)
- `CLOUDFLARE_TESTS_ENABLED`: Set to `true` to run `tests/cloudflare/`, which serves the example Python Worker in a local `workerd` (no Cloudflare account; needs the Node and uv versions in `examples/cloudflare/README.md`) (default: disabled; CI's `cloudflare-worker` job sets it)

## Markdown snippets

Tracked Markdown outside `examples/` runs through `pytest-markdown-docs` in CI.
That gate exercises fences in files that already exist or that a developer
explicitly requested. Runnable Python fences execute as checks:

```bash
uv run --all-packages pytest --markdown-docs $(git ls-files '*.md' ':!:examples/*') --no-cov
```

Fence tags: plain ` ```python ` **executes** (top-level `assert`s are the
checks); ` ```python notest ` is collected out — reserve it for pseudo-code,
placeholder names, or snippets that genuinely need a live platform/LLM;
` ```python fixture:<name> ` executes with that pytest fixture (resolved from
the nearest `conftest.py`) injected into the block's namespace. Prefer a
runnable block with a small `assert` over reaching for `notest`, so a rename
breaks the doc.

**Gotcha — snippets under `tests/e2e/**` skip in CI**, silently, since that
tree's conftest skips every collected item unless `E2E_TESTS_ENABLED=true`
and CI's markdown-docs step never sets it — worse than honest `notest`. Keep
snippets there `notest`; put a runnable check of E2E-adjacent symbols in
Markdown outside `tests/e2e/**` instead, where it actually executes.

## Synchronization

Tests must prove ordering, concurrency, and lifecycle behavior through explicit
synchronization: events, gates, barriers, or observable state transitions. Never
use elapsed wall time, fixed sleeps, or an assumption that an operation finishes
within a duration to establish correctness. Hold an operation at the relevant
boundary, assert the behavior while it is blocked, then release it and await
confirmed completion.

Test timeout, expiry, and deadline behavior with a controlled clock
(`looptime`). Keep real subprocess and network readiness independent of that
clock. Real-time timeouts may guard against a hung test, but must not drive the
scenario or serve as proof of the behavior under test. Cleanup must account for
resources created during failed or cancelled startup and await their confirmed
release.

## Helpers and peers

Apply the conventions'
[helper rules](../.claude/skills/band-python-test-conventions/SKILL.md#test-helpers-and-peers)
to helper and peer diffs as strictly as to collected tests.
