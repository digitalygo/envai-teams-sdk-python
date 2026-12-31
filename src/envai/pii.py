"""Tool PII policy helpers. The server remains the authoritative validator."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

PIIMode = Literal["none", "optional", "required"]


class ToolPIIPolicy(TypedDict, total=False):
    input: dict[str, PIIMode]
    output: dict[str, PIIMode]


def validate_pii_policy(value: Any) -> None:
    if not isinstance(value, dict) or set(value) - {"input", "output"}:
        raise ValueError("Invalid tool PII policy")
    for rules in value.values():
        if not isinstance(rules, dict) or len(rules) > 256:
            raise ValueError("Invalid tool PII fields")
        for path, mode in rules.items():
            if not isinstance(path, str) or not re.fullmatch(r"/(?:[^~]|~[01])*", path) or len(path.encode("utf-8")) > 512 or path.count("/") > 32 or mode not in ("none", "optional", "required"):
                raise ValueError("Invalid tool PII rule")


@dataclass(frozen=True)
class PIIToolOutput:
    """Explicit call-local output and optional field selection.

    Never place policy metadata inside the tool's application output.
    """
    value: Any = field(repr=False)
    pii_fields: tuple[str, ...] = ()


def selected_fields(value: PIIToolOutput, policy: ToolPIIPolicy | None) -> list[str]:
    fields = list(value.pii_fields)
    rules = (policy or {}).get("output", {})
    if any(not isinstance(path, str) or rules.get(path) != "optional" for path in fields):
        raise ValueError("Only declared optional output paths may be selected")
    if len(set(fields)) != len(fields):
        raise ValueError("Duplicate tool PII fields")
    return fields
