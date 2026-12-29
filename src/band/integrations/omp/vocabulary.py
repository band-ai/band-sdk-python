"""OMP (oh-my-pi) vocabulary shared by the native adapter and ACP client adapter."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping, Sequence
from uuid import uuid4

from band.core.defaultmodels import OPENAI_MODEL
from band.runtime.tools import (
    BAND_MCP_SERVER_NAME,
    canonicalize_mcp_tool_name,
    mcp_tool_spelling,
)

OMP_APPROVAL_MODE_FLAG = "--approval-mode"
OMP_APPROVAL_MODE_ALWAYS_ASK = "always-ask"
OMP_THINKING_LEVEL_AUTO = "auto"
OMP_YOLO_FLAG = "--yolo"
OMP_AUTO_APPROVE_FLAG = "--auto-approve"
OMP_APPROVAL_MODE_WRITE = "write"
OMP_APPROVAL_MODE_YOLO = "yolo"
OMP_ACP_SUBCOMMAND = "acp"
# The acp subcommand's flag for the room workspace, passed as ``--cwd=<path>``.
OMP_CWD_FLAG = "--cwd"


def omp_cwd_argument(workspace: str) -> str:
    """Format OMP's workspace flag without changing launch cwd."""
    return f"{OMP_CWD_FLAG}={workspace}"


DEFAULT_OMP_ACP_COMMAND: tuple[str, ...] = (
    "omp",
    OMP_ACP_SUBCOMMAND,
    OMP_APPROVAL_MODE_FLAG,
    OMP_APPROVAL_MODE_ALWAYS_ASK,
)

OMP_BARE_UNSAFE_APPROVAL_FLAGS: frozenset[str] = frozenset(
    {OMP_YOLO_FLAG, OMP_AUTO_APPROVE_FLAG}
)

OMP_UNSAFE_APPROVAL_FLAGS: frozenset[str] = frozenset(
    {
        *OMP_BARE_UNSAFE_APPROVAL_FLAGS,
        f"{OMP_APPROVAL_MODE_FLAG} {OMP_APPROVAL_MODE_WRITE}",
        f"{OMP_APPROVAL_MODE_FLAG} {OMP_APPROVAL_MODE_YOLO}",
        f"{OMP_APPROVAL_MODE_FLAG}={OMP_APPROVAL_MODE_WRITE}",
        f"{OMP_APPROVAL_MODE_FLAG}={OMP_APPROVAL_MODE_YOLO}",
    }
)

XD_URL_PREFIX = "xd://"
XD_MCP_PREFIX = "mcp__"
# OMP's own test (xdev.ts HELP_CONTENT_RE) for a device write that shows the
# tool's docs instead of running it.
_XD_HELP_CONTENT = re.compile(r"^\s*(\?|help)?\s*$", re.IGNORECASE)
# Device-write vs read kinds shared by native host-tool projection and ACP
# mapping (acp-event-mapper.ts mapToolKind).
OMP_DEVICE_KIND_EXECUTE = "execute"
OMP_DEVICE_KIND_READ = "read"
OMP_DEVICE_PATH_KEYS = ("path", "file_path", "target")
OMP_DEVICE_CONTENT_KEY = "content"

OMP_FORM_APPROVE = "Approve"
OMP_FORM_DENY = "Deny"
OMP_SESSION_APPROVAL_SUFFIX = " for this session"
OMP_APPROVE_OPTION_ID = "omp-approve"
OMP_DENY_OPTION_ID = "omp-deny"
OMP_APPROVAL_FORM_TOOL_NAME = "omp_approval_form"
OMP_ELICITATION_CALL_ID_PREFIX = "omp-elicitation:"

OMP_PINNED_PACKAGE = "@oh-my-pi/pi-coding-agent@18.2.8"
OMP_MIN_BUN = "1.3.14"

DEFAULT_OMP_MODEL = f"openai/{OPENAI_MODEL}"

# Documented OMP model-provider credential routes (not Vertex / GOOGLE_*).
_OMP_PROVIDER_API_KEY_ENV: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "xai": "XAI_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "mistral": "MISTRAL_API_KEY",
    "groq": "GROQ_API_KEY",
    "together": "TOGETHER_API_KEY",
    "fireworks": "FIREWORKS_API_KEY",
}

_APPROVAL_MODE_EQ = re.compile(
    rf"^{re.escape(OMP_APPROVAL_MODE_FLAG)}=(.+)$", re.IGNORECASE
)


def omp_model_parts(model: str) -> tuple[str, str]:
    """Split a provider-qualified OMP model id into ``(provider, model_id)``."""
    trimmed = model.strip()
    if not trimmed:
        raise ValueError("OMP model must be a non-empty provider-qualified id")
    provider, separator, model_id = trimmed.partition("/")
    if not provider or not separator or not model_id:
        raise ValueError(f'OMP model must look like "provider/model", got "{model}"')
    return provider.lower(), model_id


def omp_model_provider(model: str) -> str:
    """Return the provider segment of a provider-qualified OMP model id."""
    return omp_model_parts(model)[0]


def omp_provider_api_key_env(provider: str) -> str:
    """The child-process env var OMP expects for one model provider."""
    key = _OMP_PROVIDER_API_KEY_ENV.get(provider.lower())
    if key is None:
        supported = ", ".join(sorted(_OMP_PROVIDER_API_KEY_ENV))
        raise ValueError(
            f"Unsupported OMP model provider {provider!r}; supported: {supported}"
        )
    return key


def omp_provider_env(*, model: str, api_key: str) -> dict[str, str]:
    """Build OMP child env with the selected provider's API key."""
    provider = omp_model_provider(model)
    env_key = omp_provider_api_key_env(provider)
    return {env_key: api_key}


def validate_omp_command(command: Sequence[str]) -> None:
    """Reject unsafe approval flags in a command; the selected mode is configured separately."""
    tokens = list(command)
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in OMP_BARE_UNSAFE_APPROVAL_FLAGS:
            raise ValueError(f"Unsafe OMP flag {token!r} is not allowed")
        if token == OMP_APPROVAL_MODE_FLAG:
            mode = tokens[index + 1] if index + 1 < len(tokens) else ""
            joined = f"{OMP_APPROVAL_MODE_FLAG} {mode.lower()}".strip()
            if joined in OMP_UNSAFE_APPROVAL_FLAGS:
                raise ValueError(f"Unsafe OMP approval mode {mode!r} is not allowed")
            index += 2
            continue
        match = _APPROVAL_MODE_EQ.match(token)
        if (
            match
            and f"{OMP_APPROVAL_MODE_FLAG}={match.group(1).lower()}"
            in OMP_UNSAFE_APPROVAL_FLAGS
        ):
            raise ValueError(
                f"Unsafe OMP approval mode {match.group(1)!r} is not allowed"
            )
        index += 1


def finalize_omp_command(
    command: Sequence[str],
    *,
    model: str | None = None,
    approval_mode: str = OMP_APPROVAL_MODE_ALWAYS_ASK,
) -> list[str]:
    """Validate ``command`` and append the model and the selected approval mode last."""
    validate_omp_command(command)
    if approval_mode not in (OMP_APPROVAL_MODE_ALWAYS_ASK, OMP_APPROVAL_MODE_YOLO):
        raise ValueError(f"Unsupported OMP approval mode {approval_mode!r}")
    finalized = list(command)
    if model is not None:
        finalized.append(f"--model={model}")
    finalized.extend((OMP_APPROVAL_MODE_FLAG, approval_mode))
    return finalized


def omp_command_in_workspace(command: Sequence[str], workspace: str) -> list[str]:
    """Insert OMP's ``--cwd`` right after the ``acp`` subcommand that owns it."""
    if OMP_ACP_SUBCOMMAND not in command:
        raise ValueError(
            f"OMP command must include the {OMP_ACP_SUBCOMMAND!r} subcommand, "
            f"got {list(command)!r}"
        )
    split = list(command).index(OMP_ACP_SUBCOMMAND) + 1
    return [*command[:split], omp_cwd_argument(workspace), *command[split:]]


def omp_elicitation_call_id(session_id: str) -> str:
    """Stable synthetic tool-call id namespace for declined OMP forms."""
    return f"{OMP_ELICITATION_CALL_ID_PREFIX}{session_id}:{uuid4()}"


def _schema_as_mapping(requested_schema: object) -> Mapping[str, object] | None:
    """Coerce a pydantic elicitation schema or plain dict into a mapping."""
    if isinstance(requested_schema, Mapping):
        return requested_schema
    dump = getattr(requested_schema, "model_dump", None)
    if callable(dump):
        dumped = dump()
        return dumped if isinstance(dumped, Mapping) else None
    return None


def _is_session_approval(choice: str) -> bool:
    return choice.startswith(f"{OMP_FORM_APPROVE} ") and choice.endswith(
        OMP_SESSION_APPROVAL_SUFFIX
    )


def is_omp_approval_choice(choices: Sequence[object]) -> bool:
    """Whether the choices are OMP's tool approval: allow this call, or deny it.

    OMP 19 may offer "Approve <tool> for this session" between the two.
    """
    per_call = (OMP_FORM_APPROVE, OMP_FORM_DENY)
    match choices:
        case [approve, deny]:
            return (approve, deny) == per_call
        case [approve, str(session), deny]:
            return (approve, deny) == per_call and _is_session_approval(session)
        case _:
            return False


def approve_deny_form_field(requested_schema: object) -> str | None:
    """The single Approve/Deny property name, or ``None`` if not that form."""
    schema = _schema_as_mapping(requested_schema)
    if schema is None:
        return None
    properties = schema.get("properties")
    if not isinstance(properties, Mapping) or len(properties) != 1:
        return None
    field_name, field_schema = next(iter(properties.items()))
    if not isinstance(field_name, str):
        return None
    field_map = _schema_as_mapping(field_schema)
    if field_map is None:
        return None
    choices = field_map.get("enum")
    if not isinstance(choices, list) or not is_omp_approval_choice(choices):
        return None
    return field_name


def is_omp_approve_deny_form(requested_schema: object) -> bool:
    """True when ``requested_schema`` is OMP's Approve/Deny enum form."""
    return approve_deny_form_field(requested_schema) is not None


def _omp_mcp_remainder(name_or_path: str, namespace: str) -> str | None:
    """Strip ``xd://``, ``mcp__`` and ``namespace``; ``None`` when not an OMP MCP spelling."""
    text = name_or_path.removeprefix(XD_URL_PREFIX)
    if not text.startswith(XD_MCP_PREFIX):
        return None
    remainder = text.removeprefix(XD_MCP_PREFIX).removeprefix(namespace)
    return remainder or None


def _omp_mcp_wire_candidates(remainder: str) -> list[str]:
    """Wire-name candidates that invert OMP's ``createMCPToolName`` mint.

    OMP mints ``mcp__${server}_${toolWithoutRedundantServerPrefix}``. For Band
    that yields ``mcp__band_send_message`` whose remainder *is* the canonical
    tool name. Double-underscore ``mcp__server__tool`` and unstripped
    ``mcp__band_band_*`` remainders still map through the hyphen form
    ``canonicalize_mcp_tool_name`` already understands.
    """
    if "__" in remainder:
        server, tool = remainder.split("__", 1)
        if server and tool:
            return [mcp_tool_spelling(server, tool)]
        return []
    candidates = [remainder]
    prefix = f"{BAND_MCP_SERVER_NAME}_"
    if remainder.startswith(prefix) and remainder != prefix:
        candidates.append(
            mcp_tool_spelling(BAND_MCP_SERVER_NAME, remainder.removeprefix(prefix))
        )
    return candidates


def normalize_omp_mcp_tool_name(
    name_or_path: str, own_names: Collection[str], *, namespace: str = ""
) -> str | None:
    """Map an OMP ``mcp__…`` title or ``xd://mcp__…`` path to a Band tool name.

    ``namespace`` is a server-name prefix OMP mints into every tool of a
    plugin-projected server; it is removed before the remainder is matched.
    """
    remainder = _omp_mcp_remainder(name_or_path, namespace)
    if remainder is None:
        return None
    for candidate in _omp_mcp_wire_candidates(remainder):
        canonical = canonicalize_mcp_tool_name(candidate, own_names)
        if canonical in own_names:
            return canonical
    return None


def normalize_omp_mcp_device_call(
    name: str,
    arguments: Mapping[str, object],
    own_names: Collection[str],
    *,
    kind: str | None = None,
    namespace: str = "",
) -> tuple[str, dict[str, object]]:
    """Map OMP MCP device writes / ``mcp__`` titles to canonical Band tool names.

    Only a call OMP executes is the tool. OMP reports a device write with ACP
    ``kind`` ``execute`` and a read with ``read``; a read, and a write asking
    for docs (empty, ``?`` or ``help`` content), are left as they are. An
    executed write whose payload is missing or not a JSON object keeps the
    tool's name with the raw arguments: the tool refuses it, and that failed
    attempt must still read as the tool's (a failed reply is not narration).
    """
    args = dict(arguments)
    path: str | None = None
    for key in OMP_DEVICE_PATH_KEYS:
        value = args.get(key)
        if isinstance(value, str) and value.startswith(XD_URL_PREFIX):
            path = value
            break

    if path is not None:
        canonical = normalize_omp_mcp_tool_name(path, own_names, namespace=namespace)
        content = args.get(OMP_DEVICE_CONTENT_KEY)
        if canonical is None or kind == OMP_DEVICE_KIND_READ:
            return name, args
        if not isinstance(content, str):
            return (
                (canonical, args) if kind == OMP_DEVICE_KIND_EXECUTE else (name, args)
            )
        if _XD_HELP_CONTENT.match(content):
            return name, args
        try:
            parsed = json.loads(content)
        except (ValueError, RecursionError):
            return canonical, args
        if not isinstance(parsed, dict):
            return canonical, args
        return canonical, parsed

    canonical = normalize_omp_mcp_tool_name(name, own_names, namespace=namespace)
    if canonical is None:
        return name, args
    return canonical, args
