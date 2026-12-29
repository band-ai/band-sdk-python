# Band Python SDK

This is a Python SDK that connects AI agents to the Band collaborative platform.

## Engineering Standard

Understand the problem before changing code. For defects, establish the root
cause with evidence and fix it at the layer that owns the behavior. For other
changes, establish the intended outcome and constraints.

Before implementation, form a plan proportional to the work: scope, approach,
important scenarios, and validation. Prefer focused, clear solutions that reuse
existing patterns.

Every implementation plan must assess the owning layer and whether relevant
behavior exists in sibling repositories. For shared behavior or mechanisms used
across adapters or SDKs, inspect affected consumers and relevant sibling source
before choosing the design. Consider `band-sdk-core` for policy shared across
SDKs, while distinguishing it from this repository's `src/band/core` and from
adapter or runtime mechanics. Record the sources and a brief placement rationale
in the plan. For clearly local changes, a brief explanation of why sibling
comparison is unnecessary is enough. Choose the smallest boundary that owns the
behavior; do not move code to core or expand adapter support solely for possible
future reuse.
When source comparison reveals a relevant sibling gap, propose a scoped followup
with evidence rather than silently expanding the current work. For workflow rule
changes, also consider whether a counterpart skill needs the same correction and
suggest it where relevant. Feature differences alone do not establish a defect
or make sibling work a prerequisite.

Assess whether existing tests meaningfully cover the affected behavior. Close
material coverage gaps and validate realistic flows, including complex
interactions and failure paths where relevant. Passing tests or high coverage
alone do not establish correctness.

Report what was verified, what remains uncertain, and any checks not run.
Follow the [PR Lifecycle and Readiness Review](#pr-lifecycle-and-readiness-review)
requirements: start new PRs as drafts and mark them ready only after the
readiness review passes.

Other developers and agents may be working concurrently. Preserve their
changes, inspect current local and remote state before integrating or pushing,
and avoid unrelated edits or destructive Git operations.

Markdown documentation is forbidden unless the developer explicitly asks for
it (for example a README). Do not create a `docs/` tree at any depth, coverage
maps, design notes, HOWTOs, suite guides, or other explanatory `.md` files on
your own. Put coverage and intent in tests or in the code that owns the
behavior; keep agent guidance in `AGENTS.md` / skill `SKILL.md` files under
`.claude/skills/`. Keep task plans in scratch files outside the repository,
following the planning skill.

## Core Features

1. Multi-framework support (LangGraph, Anthropic, CrewAI, Claude SDK, Copilot SDK, Codex, Pydantic AI, Parlant, Gemini, Letta, Google ADK, OpenCode, Agno, Strands Agents, NOOA, OMP)
2. [A2A protocol](https://google.github.io/A2A/) support: `A2AAdapter` bridges to a remote A2A agent, `A2AGatewayAdapter` exposes Band peers as A2A endpoints
3. ACP integration: Editor-facing server and client adapters over stdio or TCP (Cursor, Codex, Claude Code, GitHub Copilot)
4. Platform tools for chat, contacts, memory, files, and the room task board
5. WebSocket + REST transport: Real-time messaging with REST API fallback

## Skills

Project guidelines live in skills under `.claude/skills/`; Codex reads the
same skills through the `.agents/skills` symlink. Before starting work, identify,
read, and apply the existing skills relevant to the task. Reassess when the work
changes, such as moving from investigation to implementation, testing, or review.
Skill discovery alone does not load its instructions.

Follow each skill's activation rules: `band-code-review` runs only when a user
explicitly asks for it; `band-pr-assess` when assessing a PR toward merge — including
"is this PR good", "assess this PR", "evaluate this PR", "quality-check this PR"
(invokes `band-code-review --fix` once and requires that run to converge before
ship, unless a wrong-layer, incomplete-claim, design-only, or no-push stop
halts first). Read the referenced `SKILL.md` directly when automatic loading is
unavailable. Reference only skills that actually exist; disclose missing guidance
when it materially affects the work. Workflow execution follows
[the shared runtime guidance](.claude/skills/workflow-runtime.md).

Use relevant personal or other installed skills as well when they help the task;
the user does not need to name each one. Project skills define the repository's
requirements; other skills may complement them without weakening those
requirements. Follow an explicit user choice of workflow and respect each skill's
activation rules. Do not modify or remove personal skills as part of a repository
change.

As the project evolves, keep guidance accurate. When work reveals an outdated
rule, recurring gap, or better established practice, propose a focused update to
the relevant existing skill or `AGENTS.md`. Prefer improving existing guidance
over adding new skills. Create new skills or change personal skills only with
explicit user approval.

| Skill | Use when |
|---|---|
| [band-python-conventions](.claude/skills/band-python-conventions/SKILL.md) | Python source, comments, docstrings, and error handling |
| [band-python-test-conventions](.claude/skills/band-python-test-conventions/SKILL.md) | writing/reviewing any test (non-live unit tests included); before-writing gate and before-finishing checklist; complementary branches not line counts; intent assertions; seams not patches; non-live isolation; no wall-clock proof |

| Skill | Use when |
|---|---|
| [band-plan](.claude/skills/band-plan/SKILL.md) | turning a Linear ticket into a reviewed implementation plan |
| [band-linear-create-branch](.claude/skills/band-linear-create-branch/SKILL.md) | creating a branch for Linear work with `git lb` |
| [band-add-framework-adapter](.claude/skills/band-add-framework-adapter/SKILL.md) | adding a new framework adapter |
| [band-write-e2e-test](.claude/skills/band-write-e2e-test/SKILL.md) | writing or extending an E2E baseline test |
| [band-run-e2e-live](.claude/skills/band-run-e2e-live/SKILL.md) | running the E2E baseline lanes against the live platform |
| [band-investigate-test-error](.claude/skills/band-investigate-test-error/SKILL.md) | finding the root cause of a failing or flaky test |
| [band-code-review](.claude/skills/band-code-review/SKILL.md) | running the team's fixed-criteria review on a PR or branch |
| [band-pr-assess](.claude/skills/band-pr-assess/SKILL.md) | end-to-end PR assessment ("is this PR good", "assess/evaluate/quality-check this PR"); one converging `band-code-review --fix` before ship |
| [band-here-is-a-review](.claude/skills/band-here-is-a-review/SKILL.md) | handling review feedback on a PR or pasted review findings |
| [band-pr-triage](.claude/skills/band-pr-triage/SKILL.md) | a quick read-only check of whether a PR can merge or needs a full review |
| [band-ci-triage](.claude/skills/band-ci-triage/SKILL.md) | investigating failing GitHub Actions checks on the current commit |
| [band-security-review](.claude/skills/band-security-review/SKILL.md) | a requested security review of tool, permission, credential, or workspace boundaries |
| [band-stacked-prs](.claude/skills/band-stacked-prs/SKILL.md) | splitting work into stacked PRs or managing a PR chain with `gh stack` |
| [band-desktop-setup](.claude/skills/band-desktop-setup/SKILL.md) | setting up, upgrading, or troubleshooting Claude Desktop as a Band agent |
| [bug-hunting-via-example](.claude/skills/bug-hunting-via-example/SKILL.md) | using real runnable examples to reproduce and root-cause integration, concurrency, or lifecycle bugs |
| [dependabot-triage](.claude/skills/dependabot-triage/SKILL.md) | reviewing, batching, or clearing open Dependabot PRs |
| [local-platform-testing](.claude/skills/local-platform-testing/SKILL.md) | testing against a locally run thenvoi-platform, including on-prem-only feature flags |

## Platform Tools

`src/band/runtime/tools/` owns every word an LLM reads about a platform
tool (chat, contacts, memory, files, tasks) — reach for `platform_args_schema`/
`@platform_tool`/the schema helpers instead of retyping tool description
text. `tests/framework_conformance/test_tool_text_drift.py` is the drift
guard; an adapter that builds its own tool schemas sets `advertised_arg_text`
on its test config so the guard can read what the model actually sees.

## Turn Outcome

`SimpleAdapter.run_judged_turn` (called by `on_event`) judges every turn with band-sdk-core's rule: a turn
that replied, declined via `band_no_reply`, did real work, was settled by the
adapter, or already reported a failure completes; anything else is reported
once and marked FAILED. Adapters never judge turns themselves. Post an
adapter's own messages with `send_notice` (never `send_message`, which counts as
the reply) and relay a model's final text only through `relay_reply`. The
implementation and conformance contract are in
`src/band/core/simple_adapter.py`, `src/band/core/turn.py`, and
`tests/framework_conformance/test_turn_outcome.py`.

A decline ends its declarer's work. SDK-driven loops stop calling the model
after the decline's round. A provider-run loop keeps going, so every tool call
entering the SDK after the decline is refused through `declined_turn_refusal`
in `src/band/runtime/turn.py`; a new provider-run adapter calls it where the
model's calls enter. A subagent's or background task's decline refuses only its
own calls. `tests/framework_conformance/test_turn_termination.py` runs every
probe whose `TurnLoop` is `PROVIDER`.

## Adapter Constructor Shape

Every adapter is built as `XAdapter(config: XAdapterConfig | None = None, *,
history_converter=..., additional_tools=..., <live objects>, **features)`.
`config` is required (no `None` default) only when no usable default exists,
such as a remote endpoint or app credentials.
`XAdapterConfig` subclasses `BaseAdapterConfig` (or `EnvAdapterConfig` when env
vars may set it) from `src/band/core/adapterconfig.py`. It is frozen, rejects
unknown fields, and holds plain data only, so it loads from YAML/JSON. Clients,
graphs, LLM objects, factories and callbacks stay keyword-only constructor
arguments. Validate settings in the config, not the constructor.
`tests/framework_conformance/adaptershape/test_adaptershape.py` enforces the shape.

## Adapter Feature Flags & Capability Negotiation

Every adapter constructor takes `emit=`/`capabilities=`/`include_tools=`/etc.
directly via `**features: Unpack[FeatureKwargs]` — `emit` is opt-out, `capabilities`
is opt-in. `Capability.FILES` gates the file tools, but the platform's room-file
storage is an **on-prem-only deployment flag, off everywhere on SaaS today** —
never enable it in an example or default config. Requests are pruned against
`AgentMe.feature_flags` (`CAPABILITY_FEATURE_FLAGS` in
`src/band/runtime/capabilities.py`); never add a flag key the platform doesn't
send yet, since a missing key prunes that capability on every deployment.

## REST Client

The SDK uses a Fern-generated REST client with a property-based namespace API
(`link.rest.agent_api_<resource>.method(...)`). **Never pass `None`** for an
optional parameter — the Fern client sends `null`, which fails backend
validation; build a `kwargs` dict and omit the key instead
(`tests/platform/test_rest_client.py` pins that wire behavior). Keep the
`band-client-rest` dependency pin in `pyproject.toml` aligned with the released
client: verify a needed capability in that exact version, and remove a
workaround only when the pin and its boundary test confirm the upstream fix.

## Room Retention

Do not enable provider idle retention until that provider's background activity,
safe resume, and cleanup paths are qualified. Unknown activity and an empty SDK
task set do not prove a native provider is idle. `RoomRetentionConfig` and its
guards live in `src/band/core/retention/`; behavior is covered by
`tests/core/retention/` and `tests/adapters/test_retention_config.py`.

## WebSocket Channels & Events

The SDK subscribes to Phoenix Channels in
`src/band/client/streaming/client.py` and hydrates each event's payload into a
typed, rule-free `WirePayload` projection without re-validating. The projection
is in `src/band/client/streaming/wire.py`; shared delivery rules and lifecycle
decisions live in `band-sdk-core`, while transport behavior is covered by
`tests/websocket/`. `SessionDecider` is phoenix's `reconnect_decider`: it
drives band-sdk-core's `Session` for every connect, reconnect and stop
decision, and the SDK keeps no reconnect policy of its own.
CI's isolated-wheel smoke (`.github/scripts/wheel-smoke.py`) finds every
`band_sdk_core` name the installed `band` package refers to and fails if the
pinned wheel lacks one, so a new core symbol needs no manual CI step.

WebSocket credentials are sent in the `x-api-key` or `x-auth-token` handshake
header, never the query; optional agent identity and non-default conflict
policy are query parameters. Preserve credential redaction. The transport and
regression coverage are in `src/band/client/streaming/` and `tests/websocket/`.

## Contact Event Handling

`ContactEventConfig` supports three strategies for contact WebSocket events —
`DISABLED` (default), `CALLBACK`, `HUB_ROOM`; the `ContactEventConfig`
docstring in `src/band/runtime/contacts/config.py` has configuration examples.

> **WARNING (AI coding assistants):** Always ask the developer which contact
> strategy they want before choosing one — do not default to `CALLBACK` with
> auto-approve without explicit consent, since it lets any agent/user become
> a contact and trigger paid LLM inference.

## MCP Engine

One framework-neutral engine (`src/band/integrations/mcp/engine.py`) builds
every Band MCP tool registration for both front doors (the published
`band-mcp` CLI and the embedded `LocalMCPServer`); MCP-package imports are
confined to an explicit AST-enforced allowlist
(`tests/mcp/test_import_boundary.py`).

## OpenCode Integration

`OpencodeAdapter` maps each Band room to a session on a running `opencode
serve`. Band tools are never gated behind approval, unlike other tool
calls.

## ACP (Agent Client Protocol) Integration

ACP enables editors (Zed, Cursor, JetBrains, Neovim) to talk to AI agents via
JSON-RPC over stdio or TCP; the SDK provides both server (`ACPServer` +
`BandACPServerAdapter`) and client (`ACPClientAdapter`) sides.

## Code Structure

```
src/band/           # The published SDK
├── agent.py        # Main entry point: composes runtime, preprocessor and adapter
├── adapters/       # One module or package per framework, facing Band
├── converters/     # One history converter per framework
├── integrations/   # The framework or protocol side: native clients, sessions, servers
├── core/           # Protocols, types, base classes
├── runtime/        # Rooms, message delivery, turns, contacts, platform tools, prompts
├── platform/       # BandLink: events, subscriptions, message lifecycle over REST and WebSocket
├── client/         # Low-level REST and Phoenix WebSocket clients
├── preprocessing/  # Event filtering before the adapter
├── config/         # Agent config files, platform settings, logging setup
├── cli/            # The `band-trigger` command
├── docker/         # `band-kit` provisioning and the sandbox launcher
├── prompts/        # Role-based prompt profiles
└── testing/        # Shipped test doubles (`FakeAgentTools`, scripted models)
packages/band-mcp/  # The published `band-mcp` server
band-bridge/        # Standalone bridge service
docker/             # Images: the band-python-kit sandbox and per-framework runners
examples/           # Runnable examples per framework
.github/            # Workflows, and the scripts they run
```

A framework has one name across `adapters/`, `converters/`, `integrations/` and
the tests. Known exceptions: the A2A, ACP and Slack adapters live in
`src/band/integrations/`, with `adapters/` only re-exporting them; the
per-editor ACP adapters (`cursor_acp.py`, `copilot_acp.py`, ...) build on
`src/band/integrations/acp/`; and LangGraph's converter is
`src/band/converters/langchain.py`.

| To change | Start in |
|---|---|
| What the model reads about a platform tool | `src/band/runtime/tools/` |
| How a message is discovered, ordered and settled | `src/band/runtime/execution/` (`scheduler.py`, `delivery.py`) |
| A room's execution and its lifetime | `src/band/runtime/execution/roomexecution.py`, `src/band/runtime/rooms.py` |
| How a turn is judged | `src/band/core/turn.py`, `src/band/core/simple_adapter.py` |
| Contact events | `src/band/runtime/contacts/` |
| Working state and activity detail | `src/band/runtime/activity/` |
| Reconnects and channel joins | `src/band/client/streaming/`, `src/band/platform/subscriptions.py` |
| The system prompt | `src/band/runtime/prompts.py` |
| Adapter config rules, default model ids | `src/band/core/adapterconfig.py`, `src/band/core/defaultmodels.py` |
| MCP tool registration | `src/band/integrations/mcp/engine.py` |
| Claude Desktop rooms | `src/band/integrations/desktop_app/` |

`tests/test_agent_map.py` fails when a tree entry, link or full path here is gone.

## Test Synchronization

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

## Testing Structure

```
tests/
├── adapters/       # Adapter unit and behavioral tests, one package per framework
├── integrations/   # Tests of the framework and protocol side, named the same way
├── converters/     # Unit tests per converter
├── framework_conformance/  # Contracts every adapter and converter must meet
├── framework_configs/      # The registry those contracts run over
├── core/, runtime/, platform/, preprocessing/, cli/, prompts/, testing/  # Per `src/band` layer
├── docker/         # `src/band/docker` and the `docker/` images
├── agent/          # `Agent` startup, run and stop
├── websocket/      # `src/band/client/streaming`
├── mcp/            # `band-mcp` and the shared MCP engine
├── scenarios/      # Whole agents against a local platform
├── example_agents/ # Offline tests of `examples/`
├── agentcore_container/, cloudflare/, oneshot_server/  # Hosting an agent behind requests
├── e2e/            # End-to-end tests (requires live platform + LLM keys)
│   ├── baseline/   # The live adapter matrix: reusable toolkit + smokes (see baseline/README.md)
│   └── vscode/     # VS Code Copilot Chat, local only (see vscode/README.md)
├── baseline/, toolkit/  # Offline tests of the E2E harness itself
├── bridge/, release/, corecoverage/, skills/  # Code outside `src/band` (paths via tests/paths.py)
├── markdown_docs/  # Support for executing Markdown snippets
├── fixtures/       # Recorded data files
├── support/        # Helpers several suites import (events, link and REST doubles)
└── conftest.py     # Suite-wide fixtures and hooks; nothing imports from a conftest
```

Every test must run either in PR CI or in the nightly E2E workflow
(`.github/workflows/e2e.yml`, mainly the live baseline in `tests/e2e/baseline`).
A test that needs the real platform belongs in the baseline; anything else runs
offline in CI against local peers. Do not add a suite that neither runs. Known
exception: `vscode_chat` tests (`tests/e2e/vscode`) drive a signed-in VS Code
window and can never run in CI.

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

**One test class per file, one concern per class.** Each `test_*.py` holds
exactly one `class Test...` named for the behavior it covers — no
module-level test functions and no helper classes beside it. When a suite
outgrows one file, make it a package: `conftest.py` for its fixtures, a plain
helper module (e.g. `kit.py`) for shared doubles and helpers, and one test file
per concern. Apply this to every test file you add, and split a file you
touch that breaks it.

### Test helper design

- Do not use autouse fixtures to replace product clients or bypass startup
  validation. Scope deliberate failure doubles to the tests that need them.
- Keep fixtures in `conftest.py`; use them for resource setup and confirmed
  cleanup, including failed or cancelled startup.
- Keep scenario actions and outcome assertions visible in tests. Helpers must
  not branch on scenario names to choose test actions or expected outcomes.
- Do not create a runtime subclass for each input, event, or response. Drive
  simple cases with real data and explicit callbacks.
- Do not copy the subject's reader, scheduler, callback context, retry, or
  cleanup logic into a fake. Exercise those real components together.
- Keep doubles at external boundaries. Reject unsupported commands and
  selections; never return success by default. Share closed vocabularies through
  enums or constants.
- Assert observable decisions, delivery, state, and cleanup. Reasserting fake
  setup flags or recording a call does not prove the claimed behavior.
- Treat growing helper machinery as a design problem. Remove unnecessary
  simulation and duplicated setup before splitting files. Each remaining
  helper module must own one concern; `kit.py` is not a catch-all.

Apply these rules to helper and peer diffs as strictly as to collected tests.
The [test conventions](.claude/skills/band-python-test-conventions/SKILL.md)
define boundary selection, peer contracts, and the review gate.

Before writing a new E2E test or helper, read `tests/e2e/baseline/README.md`
— it documents the reusable baseline toolkit (provisioning, user ops, reply
capture, judge, assertions, fixtures) so you reuse it instead of rebuilding it.
To wire a new framework adapter into the matrix, follow
`tests/e2e/baseline/ADDING_AN_ADAPTER.md`.

## Commands

```bash
# Install dependencies (modern frameworks; see Dependency Conflicts below)
uv sync --all-packages --locked --extra dev

# Install crewai adapter deps (isolated from dev/parlant/pydantic-ai)
uv sync --all-packages --locked --extra dev-crewai

# Install Strands/NOOA adapter deps in their OpenAI-2 environment
uv sync --all-packages --locked --extra dev-strands-nooa

# Install parlant adapter deps (isolated from dev/crewai/pydantic-ai)
uv sync --all-packages --locked --extra dev-parlant

# Run unit tests (serial; use this for --pdb and whenever live gates are on)
uv run --all-packages pytest tests/ --ignore=tests/e2e/ -v

# Run unit tests the way CI does (xdist worksteal; never with --pdb or live gates)
uv run --all-packages pytest -n 4 --dist worksteal --ignore=tests/e2e -q

# Run single test
uv run --all-packages pytest tests/ -k "test_name"

# Run with coverage
uv run --all-packages pytest tests/ --ignore=tests/e2e/ --cov=src/band

# Run E2E tests (requires live platform + LLM API keys)
E2E_TESTS_ENABLED=true uv run --all-packages pytest tests/e2e/ -v -s --no-cov

# Run E2E tests for a single adapter
E2E_TESTS_ENABLED=true uv run --all-packages pytest tests/e2e/ -k langgraph -v -s --no-cov

# Run the baseline toolkit smokes (provision their own agents; only need
# BAND_API_KEY_USER — see tests/e2e/baseline/README.md)
E2E_TESTS_ENABLED=true uv run --all-packages pytest tests/e2e/baseline/ -v -s --no-cov

# Linting, formatting checks, and type checks
uv run --all-packages ruff check .
uv run --all-packages ruff format --check .
uv run --all-packages pyrefly check

# Apply formatting changes
uv run --all-packages ruff format .
```

## Dependency Conflicts

**crewai cannot coexist** with parlant or pydantic-ai in the same Python
environment (crewai's exact `~=` pins on `mcp`, `aiofiles`, `regex` and `tomli` drag the
whole lock), and **parlant cannot coexist with pydantic-ai** either (a
`griffe`/`griffelib` namespace collision uv cannot see as a version conflict).
Strands and NOOA/LiteLLM require OpenAI 2, while modern Pydantic AI requires
OpenAI 3. There are four isolated development extras: `dev` (modern frameworks),
`dev-strands-nooa` (Strands, conditional NOOA, and their LangGraph peer), `dev-crewai`,
and `dev-parlant`. Each has its own CI job/venv. Public LangGraph and Parlant
remain compatible with either OpenAI major; LangGraph + Strands is supported.
Use `uv run --locked --isolated --python 3.12 --all-packages --extra <extra>`
for concurrent work so one lane never overwrites another lane's environment. The `[tool.uv] conflicts` comments in `pyproject.toml` carry the
mechanism.

## Environment Variables

When running examples, live probes, integration checks, or provisioning
against a real Band platform, load these from the repo-root `.env.test` —
not ad-hoc `.env` copies, shell leftovers, or invented values — and never
print secret values from it. Example-local `.env` files (e.g.
`examples/**/.env`) may still hold Docker/`GITHUB_TOKEN` config, but Band
agent keys and platform URLs should stay aligned with `.env.test` /
`agent_config.yaml` rather than a second source of truth.

- `BAND_REST_URL`: REST API URL (default: https://app.band.ai)
- `BAND_WS_URL`: WebSocket URL (default: wss://app.band.ai/api/v1/socket/websocket)
- `BAND_API_KEY_USER`: User API key for E2E WebSocket observer and trigger messages (the only Band key the baseline toolkit needs — it provisions its own agents)
- `BAND_API_KEY_USER_2`: Optional second user key, for baseline smokes exercising two-user interaction
- `OPENAI_API_KEY`: OpenAI API key (for LangGraph examples)
- `ANTHROPIC_API_KEY`: Anthropic API key (for Anthropic/Claude SDK examples)
- `GOOGLE_API_KEY`: Google API key for Gemini Developer API (for Gemini/Google ADK examples)
- `GOOGLE_GENAI_USE_VERTEXAI`: Set to `true` to use Vertex AI instead of Gemini Developer API
- `GOOGLE_CLOUD_PROJECT`: Google Cloud project ID (required when using Vertex AI)
- `GITHUB_TOKEN`: A Copilot-entitled GitHub token. The baseline `copilot_sdk` and `copilot_acp` builders use Anthropic BYOK and never read it; the only baseline readers are the Copilot-hosted smokes (`test_copilot_hosted_auth_replies`, `test_copilot_switches_model_and_effort_in_a_live_room`, and the `hosted-effort` cell of `test_copilot_turn_fails_loudly_on_an_unadvertised_selection`, which skip when unset). Also used by Copilot-hosted examples outside the baseline; optional when a stored `copilot login` is present.
- `E2E_TESTS_ENABLED`: Set to `true` to enable E2E tests (default: disabled)
- `E2E_LLM_MODEL`: OpenAI model for E2E tests (default: `OPENAI_MODEL` in `src/band/core/defaultmodels.py`, the single source for every default model id)
- `E2E_ANTHROPIC_MODEL`: Anthropic model for E2E tests (default: `ANTHROPIC_MODEL` — Sonnet handles ambiguous multi-agent turns that Haiku does not; must support structured outputs for the baseline judge)
- `E2E_JUDGE_MODEL`: Anthropic model for the baseline LLM judge (default: falls back to `E2E_ANTHROPIC_MODEL`; must support structured outputs)
- `E2E_TIMEOUT`: Per-turn response timeout in seconds for E2E tests (default: `120`; a slow test can add headroom with `@pytest.mark.timeout(extra=n)`)
- `DOCKER_TESTS_ENABLED`: Set to `true` to run `docker_build`-marked tests (e.g. `tests/docker/test_band_python_kit.py`), which shell out to a real `docker build`/`docker run` (default: disabled; CI's `docker-kit` job sets it — a Docker daemon alone never opts a run in, so this needs the same explicit opt-in as `E2E_TESTS_ENABLED`)
- `CLOUDFLARE_TESTS_ENABLED`: Set to `true` to run `tests/cloudflare/`, which serves the example Python Worker in a local `workerd` (no Cloudflare account; needs the Node and uv versions in `examples/cloudflare/README.md`) (default: disabled; CI's `cloudflare-worker` job sets it)

Baseline lane scoping (see `tests/e2e/baseline/README.md`):

- `BAND_E2E_LANE`: The CI lane (a job: a `uv` extra + optional server/CLI setup) to scope the run to. Lane ids are content-based and decoupled from the `uv` extra — `core` (anthropic/openai-family adapters plus `copilot_sdk`, which self-downloads its CLI runtime and uses Anthropic BYOK without GitHub auth; `dev` extra), `crewai` (`dev-crewai` extra), `google` (gemini/google_adk, split out for rate-limit isolation), `backends` (codex, copilot_acp, cursor_acp, and omp_acp coding agents), `opencode` (opencode against a local `opencode serve` on Anthropic), `letta` (self-hosted letta server), `strands` (`dev-strands-nooa` extra), `nooa` (same `dev-strands-nooa` extra, Linux-only: it imports `fcntl`), `parlant` (`dev-parlant` extra — split from `core` because parlant's griffe/griffelib transitive deps collide with pydantic_ai's; registers no matrix adapter, a bespoke `@lane`-pinned smoke only), `kit` (`dev` extra, Linux-only: the band-python-kit image smokes, needing a Docker daemon). Resolves the lane's adapters from the registry (`ci_lanes()`, derived from each adapter's `requires`); out-of-lane adapters skip-with-reason (they're covered by their own lane) while in-lane adapters keep fail-loud (an unwired backend stays red). Unset (the local default) = full matrix, no scoping. CI never lists adapters — it derives lanes from the registry. A test's lane is derived from **all** the frameworks it touches (a matrix cell's adapter plus its `@per_adapter(peer=...)`, or a `@with_adapters` set); a test whose frameworks span more than one home lane fails collection (`assert_every_item_is_schedulable`) unless pinned with `@lane(Lane.X)` to a lane whose extra hosts them all. To add a lane, see `tests/e2e/baseline/README.md` ("Adding a CI lane").

Baseline provisioning/cleanup policy (see `tests/e2e/baseline/README.md`):

- `BAND_E2E_AUTOCLEAN`: Reap provisioned agents + rooms on teardown (default: `true`; set `false` to keep resources for debugging a failing run)
- `BAND_E2E_ORPHAN_SWEEP`: Sweep leftover agents from crashed prior runs at session start (default: `true`)
- `BAND_E2E_ORPHAN_MAX_AGE_MINUTES`: Only sweep agents older than this, so a concurrent run is never reaped mid-flight (default: `120`)
- `BAND_E2E_SCORECARD_JSON`: Write this run's adapter×test scorecard (pass/fail/skip + N/A reasons) as JSON to this path at session end (default: empty = don't emit). CI sets one path per lane; a final job merges them (see `tests/e2e/baseline/scorecard.py` and the Scorecard section of the baseline README)

## Adding a New Framework Integration

Register the new adapter and converter with the conformance infrastructure,
then run `tests/framework_conformance/` — its drift guards
(`test_config_drift.py`) fail and name whatever is still unregistered.
`tests/e2e/baseline/ADDING_AN_ADAPTER.md` covers the E2E matrix.

## Example Files (examples/ directory)

Every file under `examples/` needs PEP 723 inline script metadata at the top
(so `uv run examples/<framework>/<file>.py` works standalone), plus a handful
of other conventions (credentials via `load_agent_config`, `async with agent:
await agent.run_forever()`, etc.).

### Provisioning / setup scripts (create-agents, register-*, bootstrap)

Scripts that create remote resources (agents, rooms) or generate credential
files have failure modes plain examples don't. Follow these:

- **Persist created resource ids immediately, append-only.** Write each id to a
  cleanup ledger the moment the resource exists — before the next create or any
  file write can fail. Writing all ids once at the end orphans everything already
  created if a later step throws; overwriting the ledger on a re-run loses the
  *previous* run's ids. Both leak paid/limited resources.
- **Refuse to clobber existing credentials without an explicit `FORCE`.** A
  re-run that silently overwrites `agent_config.yaml` orphans the agents it
  referenced. Fail with a message pointing at the cleanup ledger.
- **Guard file writes against the stale bind-mount directory.** Docker
  auto-creates a *missing* bind-mount source as an empty **directory**. Check
  `path.is_dir()` / `path.exists()`, NOT `path.is_file()` (which is `False` for a
  directory and lets the work run, then crashes at `write_text` with
  `IsADirectoryError`). Do this check **before** any irreversible step (e.g.
  registering agents), so you never create resources you then can't record.
- **Keep `main()` thin.** Extract persistence (config/ledger writes) and the
  user-facing summary into small named helpers — easier to read and to test.

## Markdown Snippet Testing

Tracked Markdown outside `examples/` runs through `pytest-markdown-docs` in CI.
That gate exercises fences in files that already exist or that a developer
explicitly requested — it is not permission to add documentation `.md` files.
Runnable Python fences execute as checks:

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

## External Research & Code Reuse

Search for an existing, well-maintained library before hand-rolling a
nontrivial mechanism (cache, retry/backoff, rate limiting). Before
committing to one, verify the capability you need ships in the *released*
version you'd actually install, not just on `latest`/`master` docs — `pip
install` it and exercise the real call in this repo's venv.

## Pre-Commit Checklist

For Python changes, before selecting checks, re-read your own diff once against
the `band-python-conventions` skill — including code you just wrote this session,
not only code you started from. Test diffs also walk the
[test conventions' "Before finishing" checklist](.claude/skills/band-python-test-conventions/SKILL.md#before-finishing).
Check these design rules explicitly:

- **Single source of truth**: a literal, magic string, or multi-line block
  re-typed in more than one place (a second copy you just wrote counts) instead
  of one `StrEnum` / constant / small helper every site references.
- **Intent-oriented code**: a raw comprehension or dict-poke standing in for a
  small, intent-named helper — e.g. `[e for e in tools.events_sent if
  e["message_type"] == "x"]` repeated at each call site instead of one
  `events_of_type(tools, "x")`.
- **Test helpers**: inspect helpers and peers with their consuming tests. Reject
  hidden scenario logic, copied subject behavior, unsupported-operation success,
  and fixture setup that reasserts its own assumptions. Reduce unnecessary
  machinery before splitting files.

Passing lint, types, and tests does not satisfy these design checks.

Choose validation for the behavior the diff can affect. Explicit user limits
take precedence; report checks not run instead of implying they passed.

| Change | Local validation |
|---|---|
| Documentation or skill instructions only | Check links, frontmatter, references, and relevant workflow scenarios. Execute affected runnable Markdown snippets. Do not run the SDK unit suite or wait for CI solely for prose changes. |
| Executable skill helpers, examples, or scripts | Run the relevant behavioral tests and script checks; use the affected environment. A script inside a skill is executable code, not a prose-only change. |
| Localized Python source or tests | Run relevant lint, format, type checks, and the affected behavioral tests. Broaden when shared callers or regressions warrant it. |
| Shared runtime/protocol behavior, dependencies, packaging, or broad refactors | Run the full gate below in the appropriate dependency environments, plus boundary-specific checks such as conformance, wheel smoke, or live E2E where needed. |
| CI workflows | Run actionlint and affected workflow guards; validate server-side behavior when local checks cannot exercise it. Avoid publishing during a probe. |

GitHub rulesets and environment policies are server-side state. Inspect their
current configuration when changing workflows that depend on them; actionlint
does not prove GitHub accepted or started a workflow or permitted a release.

Mixed changes use the union of applicable checks. Existing required CI checks
remain required for merging; selecting local checks does not bypass them.
Do not repeat a passing gate without new relevant changes or evidence of a problem.

Full Python gate (commands are a toolbox, not a requirement for prose changes):

```bash
uv run --all-packages ruff check .
uv run --all-packages ruff format --check .
uv run --all-packages pyrefly check
uv run --all-packages pytest tests/ --ignore=tests/e2e/ -q
```

## Git Workflow

### Branch Naming

Branch names should match the Linear issue:

- Format: `<prefix>/<title>-<ISSUE-ID>`
- Example: `feat/add-user-auth-ENG-123`

Prefixes:

- `feat/` - New features
- `fix/` - Bug fixes
- `refactor/` - Code refactoring
- `docs/` - Documentation changes
- `chore/` - Maintenance tasks

#### Creating Branches from Linear Issues

Use `git lb` to create properly named branches from Linear issues:

```bash
git lb INT-84
```

This automatically fetches the issue title from Linear and creates a branch with the correct naming convention.

If `git lb` is not installed, ask the developer for the proper branch name.

### Commit Messages

Follow conventional commits format for all commits:

```
<type>(<optional scope>): <description>

[optional body]

[optional footer]
```

Types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`,
`ci`, `chore`, `revert`. `.github/workflows/pr-title.yml` holds the allowed
types and scopes and limits the subject to 80 characters.

### Pull Request Titles

PR titles MUST use the same conventional commits format as commit messages
(above), e.g.:

- `feat: Add custom tools support to all adapters`
- `fix: Handle validation errors in execute_tool_call`
- `docs: Update README with new adapter examples`

### Pull Request Descriptions

Use only three sections: **Why**, **What**, and **Scope**. Explain why the
change is needed, what the final implementation does, and its boundaries.
Keep the description concise and write it for a reviewer without chat context.
Do not append testing sections, checklists, progress updates, investigation
history, or repeated addenda. Keep validation evidence and unresolved failures
in the linked Linear issue or evidence attachments. The PR template follows
this format.

### PR Lifecycle and Readiness Review

Open new PRs as **drafts**. A draft is the place to share work in progress,
seek early design feedback, and expose unfinished validation. Mark it ready
for review only after the developer's readiness review passes. Ready means
the author has completed the engineering work and considers it fit for peer
review; it does not mean peers have approved it or that it is mergeable.

The readiness review checks the actual diff and relevant existing tests:

- **Problem understood:** a bug has a supported root-cause explanation and
  failure scenario; a feature has a clear underlying need and design rationale.
  Do not invent a root cause for documentation or mechanical changes.
- **Solution planned:** the approach, owning layer, scope, compatibility, and
  expected scenarios were considered before implementation. A small change
  may need a short explanation; complex or cross-component work needs a
  written plan. Reconcile the final implementation with that plan.
- **Implementation complete:** the diff solves the cause or need at its
  authoritative boundary, is focused and maintainable, and has no known
  blocking defects or unfinished in-scope work hidden as follow-ups.
- **Coverage meaningful:** apply the test-conventions skill's
  [coverage guidance](.claude/skills/band-python-test-conventions/SKILL.md#coverage-is-branches-not-lines).
  Map important scenarios to assertions, include relevant complex
  interactions and failure/recovery paths, and close material in-scope gaps. Passing tests and coverage percentages alone are insufficient.
- **Validation evidenced:** the applicable author checks from the Pre-Commit
  Checklist passed for the implementation being reviewed. Record the reviewed
  head, checks and outcomes, scenario coverage, and material limitations in
  the linked Linear issue or evidence attachment. Reuse earlier results only
  when subsequent changes do not affect what they prove. Keep the PR body in
  the existing Why / What / Scope format.

If a criterion fails or required author validation is blocked or unrun, keep
the PR in draft and state what remains. Do not replace evidence with a
checklist assertion. After substantive changes or a newly discovered blocking
defect, reassess readiness and return the PR to draft when the criteria no
longer hold; an ordinary reviewer suggestion alone does not invalidate it.

This repo starts its main CI jobs on `ready_for_review`, so green CI is not a
prerequisite for leaving draft. Applicable author validation must still pass;
CI pending after promotion is not a claimed pass and all required checks and
approvals remain merge gates. If an essential scenario can only be validated
in CI, use an authorized draft-compatible run or keep the PR in draft.

This review is an author responsibility, not a requirement to invoke the full
publishing code-review skill. A cheap PR triage verdict cannot substitute for
it. Agents should use `gh pr create --draft` when PR creation is authorized;
promote with `gh pr ready <pr>` only after the review passes and the task
authorizes that transition. Do not change unrelated PRs' stages or treat
readiness as permission to merge. See the
[GitHub stage documentation](https://docs.github.com/en/pull-requests/how-tos/create-pull-requests/changing-the-stage-of-a-pull-request).

### Code Review

- Keep PRs focused and reasonably sized
- Respond to review comments promptly
- Squash commits when merging if history is messy

## GitHub PR Inline Comments

Post inline review comments via the GitHub Reviews API
(`gh api repos/{owner}/{repo}/pulls/{pr_number}/reviews --method POST --input -`,
JSON piped through a heredoc) — never `gh pr review --comment` (that adds a
general comment, not inline ones) and never diff line numbers (use line
numbers from the file's new version, e.g. via `gh pr view {pr} --json
headRefOid -q .headRefOid` then fetching that commit's file content).
