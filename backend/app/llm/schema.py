"""Derive a constrained-decoding JSON schema from a Pydantic model.

Provider structured-output features accept only a JSON Schema subset: no recursion,
no numeric/string/array constraints, ``additionalProperties: false`` everywhere. The
schema sent to a provider is therefore *derived* from the real model (never a second
hand-written format):

* self-recursive definitions are unrolled into levels (``Name__1 .. Name__N``); at the
  last level the recursive alternative is dropped, which encodes the DSL's own depth
  limit (AnalysisPlan expressions are at most ``MAX_EXPRESSION_DEPTH`` deep);
* ``oneOf`` becomes ``anyOf`` and ``discriminator`` is removed;
* unsupported keywords are removed.

Removed constraints are still enforced: every response is validated against the
original strict Pydantic model. The derived schema only improves the odds of a valid
first answer; it is never the security boundary.
"""

import copy
from typing import Any, cast

from pydantic import BaseModel

_UNSUPPORTED_KEYWORDS = frozenset(
    {
        "minLength", "maxLength", "pattern", "minimum", "maximum", "exclusiveMinimum",
        "exclusiveMaximum", "multipleOf", "minItems", "maxItems", "uniqueItems",
        "discriminator", "default", "examples", "title",
    }
)  # fmt: skip
_REF_PREFIX = "#/$defs/"


class SchemaDerivationError(ValueError):
    pass


def provider_json_schema(model: type[BaseModel], *, recursion_levels: int) -> dict[str, Any]:
    source = model.model_json_schema()
    definitions: dict[str, Any] = source.pop("$defs", {})
    edges = {name: _refs(body) & definitions.keys() for name, body in definitions.items()}
    # Only direct self-recursion can be unrolled; any longer cycle is refused.
    for name, targets in edges.items():
        if name in _reachable(targets - {name}, edges):
            raise SchemaDerivationError(f"mutual recursion through {name!r} is not supported")
    recursive = {name for name, targets in edges.items() if name in targets}

    output_defs: dict[str, Any] = {}
    for name, body in definitions.items():
        if name not in recursive:
            output_defs[name] = _clean(body, recursive, level=None)
            continue
        for level in range(1, recursion_levels + 1):
            output_defs[f"{name}__{level}"] = _clean(
                body, recursive, level=level, max_level=recursion_levels, self_name=name
            )
    root = cast(dict[str, Any], _clean(source, recursive, level=None))
    if output_defs:
        root["$defs"] = output_defs
    return root


def _reachable(start: set[str], edges: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    pending = list(start)
    while pending:
        name = pending.pop()
        if name not in seen:
            seen.add(name)
            pending.extend(edges[name])
    return seen


def _refs(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_REF_PREFIX):
            found.add(ref[len(_REF_PREFIX) :])
        for value in node.values():
            found |= _refs(value)
    elif isinstance(node, list):
        for item in node:
            found |= _refs(item)
    return found


def _clean(
    node: Any,
    recursive: set[str],
    *,
    level: int | None,
    max_level: int = 0,
    self_name: str | None = None,
) -> Any:
    """Copy ``node`` without unsupported keywords, rewriting refs to recursive defs.

    ``level`` is the unrolling level of the definition being copied (None outside).
    A ref from a recursive def to itself points one level deeper; at the last level it
    is removed (returns None, and the enclosing anyOf drops that alternative).
    """
    if isinstance(node, list):
        cleaned = [
            _clean(item, recursive, level=level, max_level=max_level, self_name=self_name)
            for item in node
        ]
        return [item for item in cleaned if item is not None]
    if not isinstance(node, dict):
        return copy.deepcopy(node)

    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith(_REF_PREFIX):
        target = ref[len(_REF_PREFIX) :]
        if target in recursive:
            if target == self_name and level is not None:
                if level >= max_level:
                    return None
                return {"$ref": f"{_REF_PREFIX}{target}__{level + 1}"}
            return {"$ref": f"{_REF_PREFIX}{target}__1"}
        return {"$ref": ref}

    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in _UNSUPPORTED_KEYWORDS:
            continue
        cleaned = _clean(value, recursive, level=level, max_level=max_level, self_name=self_name)
        if cleaned is None:  # a required (non-union) recursive reference: no finite form
            raise SchemaDerivationError(f"{key!r} is recursive without an alternative")
        result["anyOf" if key == "oneOf" else key] = cleaned
    if "anyOf" in result and not result["anyOf"]:
        raise SchemaDerivationError("a union lost all its alternatives")
    if result.get("type") == "object" and "properties" in result:
        result["additionalProperties"] = False
    return result
