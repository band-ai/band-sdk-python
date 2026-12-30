# Architecture

Rules each subsystem must keep. The repository map and the "To change / Start
in" table are in [AGENTS.md](AGENTS.md#code-structure).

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
is opt-in. `Capability.FILES` gates the file tools;
[AGENTS.md](AGENTS.md#subsystem-rules) says where it must stay off. Requests are pruned against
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

Ask the developer before choosing a strategy: the consent rule is in
[AGENTS.md](AGENTS.md#subsystem-rules).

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

OpenCode accepts a prompt before it has a run to cancel, and an abort until
then stops nothing yet still publishes an idle. A stop therefore holds its abort
until the prompt is `reachable`, and an idle before that does not confirm it. If
the start is not seen in time, an abort goes out anyway but confirms nothing.
A reconnect, a lost response or an earlier run's idle does not prove that the
prompt will not start, so the hold outlasts each for one more stop budget.

## ACP (Agent Client Protocol) Integration

ACP enables editors (Zed, Cursor, JetBrains, Neovim) to talk to AI agents via
JSON-RPC over stdio; the SDK provides both server (`ACPServer` +
`BandACPServerAdapter`) and client (`ACPClientAdapter`) sides.
