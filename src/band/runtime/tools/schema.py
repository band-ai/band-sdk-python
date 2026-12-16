"""Rendering a tool's master input model into the shapes adapters consume:
LLM-facing description/``Args:`` text, a framework's ``args_schema``, a
function docstring (``@platform_tool``), argument validation, and the
dispatch-boundary result types (``ToolCallOutcome``, ``serialize_tool_result``).
"""

from __future__ import annotations

import json
import warnings
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import wraps
from typing import Any, TypeVar, cast

from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError, create_model

from band.core.exceptions import InvalidToolArgumentsError
from band.core.tool_filter import sanitize_tool_schema
from band.runtime.tools.inputs.human_messages import SEND_MY_CHAT_MESSAGE_TOOL_NAME
from band.runtime.tools.registry import TOOL_MODELS
from band.runtime.tools.types import BandTool

# URL-safe base64 preserves binary bytes, including non-UTF-8 content.
_JSON_VALUE = TypeAdapter(Any, config=ConfigDict(ser_json_bytes="base64"))


def resolve_tool_model(name: str) -> type[BaseModel] | None:
    """Resolve a tool name to its master input model.

    Accepts the deprecated unprefixed spelling too, so every consumer sees one
    resolution rule. Warning about the deprecated form is the caller's job —
    this stays quiet so it can be used for lookups that aren't user-facing.
    """
    return TOOL_MODELS.get(name) or TOOL_MODELS.get(f"band_{name}")


def get_tool_description(name: str) -> str:
    """
    Get the LLM-optimized description for a tool.

    Use this to get consistent tool descriptions across all adapters.
    Descriptions are sourced from the Pydantic model docstrings.

    Args:
        name: Tool name (e.g., "band_send_message", "band_lookup_peers")
              Also accepts unprefixed names for backwards compatibility (deprecated).

    Returns:
        Tool description string
    """
    model = resolve_tool_model(name)
    if model is None or not model.__doc__:
        return f"Execute {name}"

    if name not in TOOL_MODELS:
        warnings.warn(
            f"Tool name '{name}' is deprecated. Use 'band_{name}' instead.",
            DeprecationWarning,
            stacklevel=2,
        )
    return model.__doc__


def format_arg_doc(name: str, description: str) -> str:
    """Render one Google-style ``Args:`` entry.

    Continuation lines are indented past the argument name so a multi-line
    ``Field(description=...)`` stays part of that argument — flush-left
    continuations end the entry as far as a docstring parser is concerned.
    """
    head, *rest = description.strip().splitlines()
    return "\n".join(
        [f"    {name}: {head}", *(f"        {line.strip()}" for line in rest)]
    )


def get_tool_docstring_with_args(name: str) -> str:
    """Return the tool description plus a Google-style ``Args:`` section.

    Both halves come from the master model: the class docstring and each
    field's ``Field(description=...)``. Frameworks that build their schema by
    parsing a Python function's docstring (pydantic-ai via griffe) only see
    per-argument text if it appears under ``Args:``, so this renders it there
    rather than having each adapter retype it.
    """
    description = get_tool_description(name)
    model = resolve_tool_model(name)
    if model is None:
        return description
    return docstring_with_args(description, model)


def docstring_with_args(description: str, model: type[BaseModel]) -> str:
    """*description* plus a Google-style ``Args:`` section from *model*'s fields.

    Fields without a description are left out of ``Args:``.
    """
    arg_lines = [
        format_arg_doc(field_name, field.description)
        for field_name, field in model.model_fields.items()
        if field.description and field.description.strip()
    ]
    if not arg_lines:
        return description
    return f"{description.rstrip()}\n\nArgs:\n" + "\n".join(arg_lines)


ToolFunc = TypeVar("ToolFunc", bound=Callable[..., Any])


def platform_tool(fn: ToolFunc) -> ToolFunc:
    """Give a tool function the master description/``Args:`` section, and
    route its return value through ``serialize_tool_result()``.

    For frameworks that derive their schema from the function docstring. Reads
    ``fn.__name__`` rather than taking a tool name argument — the function is
    always named after the tool it registers (frameworks that key a tool by
    its function name, like pydantic-ai, require this already), so there is
    nowhere left to retype that name, let alone the description.

    ``fn`` must be a coroutine function, true of every handler this decorates
    today. Wrapping the call (rather than leaving each handler body to call
    ``serialize_tool_result`` itself) means a handler cannot forget the
    boundary conversion; ``functools.wraps`` keeps the wrapped signature
    intact for the framework's own argument-schema introspection.
    """

    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        return serialize_tool_result(await fn(*args, **kwargs))

    wrapper.__doc__ = get_tool_docstring_with_args(fn.__name__)
    return cast(ToolFunc, wrapper)


class _SanitizedSchema(BaseModel):
    """Mixin: run ``model_json_schema()`` output through the same wire-schema
    scrubbing every other tool-schema consumer already gets (``AgentTools.
    get_tool_schemas()``, the MCP engine), so ``platform_args_schema()`` can't
    be the one door that still hands a framework raw provider-hostile
    JSON-Schema (e.g. ``const`` from a single-value ``Literal`` field, which
    Gemini's restricted schema subset rejects).
    """

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return sanitize_tool_schema(super().model_json_schema(*args, **kwargs))


def platform_args_schema(
    name: str,
    *,
    validators: dict[str, Any] | None = None,
    input_model: type[BaseModel] | None = None,
) -> type[BaseModel]:
    """Return the master input model for ``name`` as a framework args schema.

    ``validators`` layers extra pydantic validators onto a subclass for
    frameworks whose tool-calling layer emits a value the master model is too
    strict to parse. There is deliberately no field or description override:
    an adapter needing different *text* has a modeling problem to fix on the
    master, not a formatting one to patch locally.
    """
    model = input_model or resolve_tool_model(name)
    if model is None:
        raise KeyError(name)
    if validators:
        model = create_model(
            f"{model.__name__}Adapted",
            __base__=model,
            # create_model does not inherit the base docstring, and that
            # docstring is the tool description every adapter reads.
            __doc__=model.__doc__,
            __validators__=validators,
        )
    return type(model.__name__, (_SanitizedSchema, model), {"__doc__": model.__doc__})


def format_tool_validation_error(tool_name: str, error: ValidationError) -> str:
    """Format Pydantic validation errors for LLM-readable tool feedback."""
    errors = [
        f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}"
        for err in error.errors()
    ]
    return f"Invalid arguments for {tool_name}: {', '.join(errors)}"


def validate_tool_arguments(
    tool_name: str,
    input_model: type[BaseModel],
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Validate tool arguments and return a normalized kwargs dictionary."""
    try:
        validated = input_model.model_validate(arguments)
    except ValidationError as error:
        raise InvalidToolArgumentsError(
            format_tool_validation_error(tool_name, error)
        ) from error

    kwargs = validated.model_dump(exclude_none=True)
    if (
        tool_name
        in (
            BandTool.SEND_MESSAGE,
            BandTool.SEND_ROOM_FILE,
            SEND_MY_CHAT_MESSAGE_TOOL_NAME,
        )
        and kwargs.get("everyone") is False
    ):
        del kwargs["everyone"]
    return kwargs


@dataclass(frozen=True)
class ToolCallOutcome:
    """Structured result of :meth:`AgentTools.execute_tool_call_structured`
    and :func:`band.runtime.custom_tools.run_custom_tool`.

    ``value`` is the JSON-serializable payload handed to the LLM (the
    success result, or an error string on failure so the model can still
    react). ``ok`` is the machine-readable success flag and
    ``error_message`` the human-readable failure detail. Together they let
    callers branch on success/failure without parsing ``value`` — e.g. the
    Slack plan-progress UI marks a task ✅/❌ from ``ok`` rather than
    sniffing the error string's prefix.
    """

    value: Any
    ok: bool
    error_message: str | None = None


def tool_execution_failure(tool_name: str, error: Exception) -> str:
    """The text a model reads when a tool raised instead of returning."""
    return f"Error executing {tool_name}: {error}"


def is_failed_tool_output(output: Any) -> bool:
    """Recognize structured ``ok=False`` results and legacy error strings."""
    if isinstance(output, Mapping):
        return output.get("ok") is False
    if isinstance(output, str):
        return output.lower().startswith(("error:", "error executing "))
    return False


def serialize_tool_result(result: Any) -> Any:
    """Serialize Pydantic tool results to dicts at the adapter boundary.

    The single definition of how a tool method's return value (a Fern model,
    a list of models, or an already-plain value) becomes the JSON-serializable
    payload adapters receive. Test fakes that mirror the dispatch boundary
    (e.g. the baseline ``BaselineTools``) must use this same helper so their
    output shape cannot drift from the real one.

    Model bytes use padded URL-safe base64, including UTF-8 bytes.
    """
    if hasattr(result, "model_dump"):
        return _JSON_VALUE.dump_python(result.model_dump(), mode="json")
    if isinstance(result, list):
        return [
            _JSON_VALUE.dump_python(item.model_dump(), mode="json")
            if hasattr(item, "model_dump")
            else item
            for item in result
        ]
    return result


def tool_result_text(result: Any) -> str:
    """A tool result as text: a string verbatim, else JSON.

    Bytes, including nested model bytes, use padded URL-safe base64.
    """
    if isinstance(result, str):
        return result
    # The python pass turns nested models into plain data, so the JSON pass
    # applies this adapter's rules to all of it: text keys, base64 bytes.
    plain = _JSON_VALUE.dump_python(serialize_tool_result(result))
    return json.dumps(_JSON_VALUE.dump_python(plain, mode="json", fallback=str))
