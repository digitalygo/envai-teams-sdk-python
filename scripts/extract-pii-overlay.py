"""Extract only the PII feature overlay from an exact reviewed Teams OpenAPI.

Usage: python scripts/extract-pii-overlay.py SOURCE_YAML SOURCE_COMMIT
The base contract stays byte-exact. The output is a derived 151-op subset.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

root = Path(__file__).resolve().parents[1]
contracts = root / 'src/envai/_contracts'
source = Path(sys.argv[1])
commit = sys.argv[2]
if not re.fullmatch(r"[a-f0-9]{40}", commit):
    raise ValueError("An exact source commit is required")
base = yaml.safe_load((contracts / "openapi.yaml").read_text())
new = yaml.safe_load(source.read_text())
names = (
    "ProtectedContextMessage", "ProtectedContextInput", "ProtectedContextResponse",
    "ToolPIIFieldMode", "ToolPIIFieldMap", "ToolPIIPolicy", "ToolPIISelection",
    "ToolOutputRequest", "ProjectTool", "ProjectToolCreateRequest", "ProjectToolUpdateRequest",
)
patch = {key: new["components"]["schemas"][key] for key in names}


def refs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "$ref" and isinstance(item, str) and item.startswith("#/components/schemas/"):
                yield item.rsplit("/", 1)[1]
            else:
                yield from refs(item)
    elif isinstance(value, list):
        for item in value:
            yield from refs(item)


while True:
    missing = set(refs(patch)) - set(base["components"]["schemas"]) - set(patch)
    if not missing:
        break
    for name in sorted(missing):
        patch[name] = new["components"]["schemas"][name]
chat = new["components"]["schemas"]["ChatMessageRequest"]
old_chat = base["components"]["schemas"]["ChatMessageRequest"]
for key in ("protected_context", "tool_pii_fields", "resume_after_seq"):
    if key in chat["properties"]:
        old_chat["properties"][key] = chat["properties"][key]
for clause in chat.get("allOf", []):
    if "protected_context" in json.dumps(clause) or "tool_pii_fields" in json.dumps(clause) or "resume_after_seq" in json.dumps(clause):
        old_chat.setdefault("allOf", []).append(clause)
patch["ChatMessageRequest"] = old_chat
path = "/atp/v3/chats/{chat_id}/protected-context"
overlay = {
    "source_commit": commit,
    "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    "base_commit": "3d0ea93c37c311d37311a352781117978d7c27b7",
    "paths": {path: new["paths"][path]},
    "schemas": patch,
}
(contracts / "pii-overlay.json").write_text(json.dumps(overlay, indent=2, ensure_ascii=False) + "\n")
