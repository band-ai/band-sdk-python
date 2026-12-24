"""Settings for the baseline testing toolkit.

Concern-separated pydantic-settings: each subclass owns one concern (Band
endpoints, Band credentials) and is composed into ``BaselineSettings``. Reuses
the existing ``BAND_*`` env vars (and ``.env.test``) so no new configuration is
required to run. Add a new subclass + nested field as new concerns appear
(model providers, pricing, etc.).

Every class sets ``env_ignore_empty=True``: a set-but-empty var (e.g.
``E2E_TESTS_ENABLED=`` from a CI wrapper) falls back to the field default
instead of raising a bool/int ValidationError at construction.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from band.core.defaultmodels import (
    ANTHROPIC_MODEL,
    GEMINI_MODEL,
    LETTA_SELF_HOSTED_MODEL,
    OPENAI_MODEL,
)
from band.integrations.omp import DEFAULT_OMP_MODEL
from tests.paths import ENV_TEST_FILE

# Provider SDKs read keys from the environment; preserve explicit shell overrides.
load_dotenv(ENV_TEST_FILE, override=False)


class BandEndpoints(BaseSettings):
    """Band platform URLs."""

    model_config = SettingsConfigDict(
        env_ignore_empty=True, env_prefix="BAND_", extra="ignore", case_sensitive=False
    )

    # Reuse the existing BAND_BASE_URL; BAND_REST_URL is accepted as an alias.
    # Defaults mirror the SDK's own (see ``band.agent.Agent.create``) so a run
    # with only credentials set targets the real API host, while constructing
    # settings never raises when the env vars are unset (e.g. the E2E-disabled
    # CI gate, which builds settings before it can skip). Override per
    # environment.
    rest_url: str = Field(
        default="https://app.band.ai",
        validation_alias=AliasChoices("BAND_BASE_URL", "BAND_REST_URL"),
    )
    ws_url: str = "wss://app.band.ai/api/v1/socket/websocket"  # BAND_WS_URL


class BandCredentials(BaseSettings):
    """Band platform API keys."""

    model_config = SettingsConfigDict(
        env_ignore_empty=True, env_prefix="BAND_", extra="ignore", case_sensitive=False
    )

    api_key: str = Field(default="", repr=False)  # BAND_API_KEY (agent / app key)
    api_key_user: str = Field(default="", repr=False)  # BAND_API_KEY_USER
    # Optional second human user, for smokes exercising two-user interaction.
    api_key_user_2: str = Field(default="", repr=False)  # BAND_API_KEY_USER_2


class FileOnlySettings:
    """Read a selected file without falling back to inherited credentials."""

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (dotenv_settings,)


class FileBandEndpoints(FileOnlySettings, BandEndpoints):
    """Keep endpoint aliases and defaults owned by BandEndpoints."""


class FileBandCredentials(FileOnlySettings, BandCredentials):
    """Keep credential fields and defaults owned by BandCredentials."""


class BaselineRun(BaseSettings):
    """Run-level scoping, provisioning, and cleanup policy."""

    model_config = SettingsConfigDict(
        env_ignore_empty=True,
        env_prefix="BAND_E2E_",
        extra="ignore",
        case_sensitive=False,
    )

    # CI-lane scoping: restrict collection to one lane's adapters (a CI job is a
    # uv extra + optional backend setup). Adapters outside the lane skip-with-
    # reason; in-lane adapters stay fail-loud. Empty = full matrix, the local
    # default.
    lane: str = ""  # BAND_E2E_LANE
    # Reap provisioned agents/rooms on teardown. Set false to keep resources around
    # for on-purpose debugging of a failing run.
    autoclean: bool = True  # BAND_E2E_AUTOCLEAN
    # Run the prefix-guarded orphan sweep once at session start.
    orphan_sweep: bool = True  # BAND_E2E_ORPHAN_SWEEP
    # Safety guard: the sweep only reaps agents older than this, so a
    # concurrent run on the same shared platform is never deleted mid-flight.
    orphan_max_age_minutes: int = 120  # BAND_E2E_ORPHAN_MAX_AGE_MINUTES
    # Write this run's adapter×test scorecard (pass/fail/skip + N/A reasons) as JSON
    # to this path at session end. Empty = don't emit (the local default). CI sets one
    # path per lane; a final job merges them (see scorecard.py).
    scorecard_json: str = ""  # BAND_E2E_SCORECARD_JSON
    # Emit content-free approval phase records in focused first-attempt runs.
    first_attempt_diagnostics: bool = False  # BAND_E2E_FIRST_ATTEMPT_DIAGNOSTICS
    # Pytest, Band, and Parlant server log level for a diagnostic run.
    # Empty leaves each logger at its ordinary level.
    log_level: str = ""  # BAND_E2E_LOG_LEVEL


class LLMCredentials(BaseSettings):
    """Model-provider API keys / config (standard provider env-var names, no prefix)."""

    model_config = SettingsConfigDict(
        extra="ignore", case_sensitive=False, env_ignore_empty=True
    )

    openai_api_key: str = Field(default="", repr=False)  # OPENAI_API_KEY
    anthropic_api_key: str = Field(default="", repr=False)  # ANTHROPIC_API_KEY
    google_api_key: str = Field(default="", repr=False)  # GOOGLE_API_KEY
    gemini_api_key: str = Field(default="", repr=False)  # GEMINI_API_KEY
    # Vertex AI config (an alternative to a Gemini Developer key).
    google_genai_use_vertexai: str = ""  # GOOGLE_GENAI_USE_VERTEXAI ("true"/"")
    google_cloud_project: str = ""  # GOOGLE_CLOUD_PROJECT


class Backends(BaseSettings):
    """Config for the external-backend adapters.

    Reads each backend's standard env vars (no shared prefix). Defaults that the
    matrix relies on live here -- the single source -- not scattered through the
    adapter builders or the requirement predicates.
    """

    model_config = SettingsConfigDict(
        extra="ignore", case_sensitive=False, env_ignore_empty=True
    )

    # Codex CLI (stdio app-server).
    codex_command: str = ""  # CODEX_COMMAND (override the `codex` binary + args)
    codex_cwd: str = ""  # CODEX_CWD (a disposable working dir outside the repo)
    codex_cwd_is_disposable: bool = Field(
        default=False, validation_alias="E2E_CODEX_CWD_IS_DISPOSABLE"
    )
    codex_model: str = OPENAI_MODEL  # CODEX_MODEL

    # OpenCode server.
    opencode_base_url: str = ""  # OPENCODE_BASE_URL (a running `opencode serve`)
    # Our own Anthropic key (ANTHROPIC_API_KEY), which the serve's config reads.
    opencode_provider_id: str = "anthropic"  # OPENCODE_PROVIDER_ID
    # In the /config/providers catalogue of the version setup-opencode.sh pins.
    opencode_model_id: str = ANTHROPIC_MODEL  # OPENCODE_MODEL_ID
    # Whether the serve behind opencode_base_url gates its `bash` tool to `ask`.
    # Only the server's own permission rules decide when it raises a
    # `permission.asked`, so the manual-approval smoke has no way to provoke one
    # unless the serve is configured for it (setup-opencode.sh does; an arbitrary
    # local serve does not). Declared, not probed: a running serve exposes its
    # effective permission rules nowhere, and requirement predicates are env-only.
    opencode_bash_asks: bool = Field(
        default=False, validation_alias="E2E_OPENCODE_BASH_ASKS"
    )

    # Letta (Cloud or self-hosted). The Letta server executes platform tools by
    # calling a Band MCP server: by default the adapter self-hosts one in-process
    # (advertised to the dockerized Letta via LETTA_MCP_ADVERTISED_HOST); setting
    # MCP_SERVER_URL switches the builder to an external band-mcp instead.
    letta_base_url: str = "https://api.letta.com"  # LETTA_BASE_URL
    letta_api_key: str = Field(default="", repr=False)  # LETTA_API_KEY
    letta_model: str = LETTA_SELF_HOSTED_MODEL  # LETTA_MODEL
    # Letta's docker server requires an embedding model on agent create.
    letta_embedding: str = "openai/text-embedding-3-small"  # LETTA_EMBEDDING
    # Host the (dockerized) Letta server uses to reach the adapter's self-hosted
    # MCP server. host.docker.internal works on CI (docker run --add-host) and on
    # macOS/Windows Docker Desktop; set 127.0.0.1 for a natively-run Letta.
    letta_mcp_advertised_host: str = "host.docker.internal"  # LETTA_MCP_ADVERTISED_HOST
    mcp_server_url: str = ""  # MCP_SERVER_URL (external band-mcp SSE endpoint)

    # Copilot CLI over ACP (copilot_acp adapter). Command defaults to `copilot --acp`;
    # override the binary + args via COPILOT_COMMAND. Matrix-cell auth is Anthropic
    # BYOK (see toolkit/builders.py copilot_acp_env), like the copilot_sdk builder.
    copilot_command: str = ""  # COPILOT_COMMAND (override the `copilot` binary + args)

    # Cursor CLI over ACP. Cursor's API key is passed only to its subprocess;
    # command overrides preserve local installations outside PATH.
    cursor_command: str = ""  # CURSOR_COMMAND (override the `agent` binary + args)
    cursor_api_key: str = Field(default="", repr=False)  # CURSOR_API_KEY

    # JSON argv preserves executable paths and arguments containing spaces.
    antigravity_command: tuple[str, ...] | None = None  # ANTIGRAVITY_COMMAND

    # OMP (oh-my-pi) over ACP (`omp_acp` adapter). Defaults to `omp acp` with
    # provider-qualified OMP_MODEL (passed as --model); override binary/args via OMP_COMMAND.
    # Native RPC needs its own complete override because ACP requires a subcommand.
    omp_command: str = ""  # OMP_COMMAND
    omp_native_command: str = ""  # OMP_NATIVE_COMMAND (defaults to `omp --mode rpc`)
    omp_model: str = DEFAULT_OMP_MODEL  # OMP_MODEL

    # Copilot-hosted auth for the non-BYOK smokes in smoke/adapters/copilotacp/;
    # the BYOK matrix cells never read it. Those smokes skip when unset.
    github_token: str = Field(default="", repr=False)  # GITHUB_TOKEN
    # The model those smokes' billed turns run on (hosted auth, the live
    # switch's starting model) rather than Copilot's own pick, which can be an
    # expensive reasoning-tier model (observed: gpt-5.6-terra); OPENAI_MODEL
    # keeps billed turns cheap and deterministic.
    copilot_hosted_model: str = OPENAI_MODEL  # COPILOT_HOSTED_MODEL

    @field_validator("antigravity_command")
    @classmethod
    def validate_antigravity_command(
        cls, value: tuple[str, ...] | None
    ) -> tuple[str, ...] | None:
        if value is not None and (not value or any(not arg.strip() for arg in value)):
            raise ValueError("ANTIGRAVITY_COMMAND must contain nonempty argv entries")
        return value

    @field_validator("codex_model")
    @classmethod
    def _blank_codex_model_is_default(cls, value: str) -> str:
        # env_ignore_empty only catches "", not a whitespace-only CODEX_MODEL.
        return value.strip() or OPENAI_MODEL


class LLMModels(BaseSettings):
    """Model ids for the agents under test and the judge."""

    model_config = SettingsConfigDict(
        env_ignore_empty=True,
        env_prefix="E2E_",
        extra="ignore",
        case_sensitive=False,
    )

    # LangGraph/OpenAI agent model. Honors the documented E2E_LLM_MODEL (and
    # accepts E2E_OPENAI_MODEL as an alias).
    openai_model: str = Field(
        default=OPENAI_MODEL,
        validation_alias=AliasChoices("E2E_LLM_MODEL", "E2E_OPENAI_MODEL"),
    )
    # Serves the agent under test AND the judge. Sonnet handles ambiguous
    # multi-agent turns that Haiku does not; the judge also needs
    # structured-output support.
    anthropic_model: str = ANTHROPIC_MODEL  # E2E_ANTHROPIC_MODEL
    # Gemini / Google ADK agent model.
    gemini_model: str = GEMINI_MODEL  # E2E_GEMINI_MODEL
    # Judge model. MUST be a modern Anthropic model id (structured outputs). Left
    # blank, it falls back to ``anthropic_model`` so the judge always uses a model
    # the account has configured (E2E_JUDGE_MODEL overrides).
    judge_model: str = ""  # E2E_JUDGE_MODEL

    @model_validator(mode="after")
    def _default_judge_to_anthropic(self) -> LLMModels:
        if not self.judge_model:
            self.judge_model = self.anthropic_model
        return self


class DeploymentFeatures(BaseSettings):
    """Which optional platform features the connected Band deployment serves.

    Declared, not probed -- the same reason ``Backends.opencode_bash_asks`` is:
    the platform only reports a flag through an authenticated ``/me`` call made
    after an agent exists, and a collection-time gate has neither.
    """

    model_config = SettingsConfigDict(
        env_ignore_empty=True,
        env_prefix="E2E_",
        extra="ignore",
        case_sensitive=False,
    )

    # ``ff_file_transfer`` is on-prem-only and off everywhere on SaaS today, so
    # ``prune_unsupported`` drops ``Capability.FILES`` before a file tool ever
    # reaches the model and the file/image cells cannot pass there. Opt in when
    # the run targets a deployment that has the flag on.
    file_transfer: bool = False  # E2E_FILE_TRANSFER

    # Whether the user behind ``BAND_API_KEY_USER`` belongs to an organization.
    # That decides whether organization-scope memory is reachable, and no API
    # reports it to a test. The default describes the nightly's account, which
    # ``expected-cells.yaml`` is generated for; set it false for a user in none.
    owner_in_organization: bool = True  # E2E_OWNER_IN_ORGANIZATION


class BaselineSettings(BaseSettings):
    """Top-level baseline toolkit config, composed from per-concern groups."""

    model_config = SettingsConfigDict(extra="ignore", env_ignore_empty=True)

    # E2E_TESTS_ENABLED — the master gate for the live baseline suite.
    e2e_tests_enabled: bool = False

    # E2E_TIMEOUT — default seconds the waiter blocks before declaring an agent
    # stuck (a failure deadline, never a success signal). Frameworks vary widely
    # in cold-start + round-trip latency (crewai crew construction, self-hosted
    # backends, free/slow models), so the budget is generous by default.
    e2e_timeout: int = 120

    endpoints: BandEndpoints = Field(default_factory=BandEndpoints)
    credentials: BandCredentials = Field(default_factory=BandCredentials)
    run: BaselineRun = Field(default_factory=BaselineRun)
    llm_credentials: LLMCredentials = Field(default_factory=LLMCredentials)
    llm_models: LLMModels = Field(default_factory=LLMModels)
    backends: Backends = Field(default_factory=Backends)
    deployment: DeploymentFeatures = Field(default_factory=DeploymentFeatures)

    @classmethod
    def from_band_file(cls, env_file: Path) -> BaselineSettings:
        """Read Band connection settings only from this file; retain run controls."""
        return cls(
            endpoints=FileBandEndpoints(_env_file=env_file),
            credentials=FileBandCredentials(_env_file=env_file),
        )
