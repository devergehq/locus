"""Shared by evidence_lint.py, render.py and rerun.py: loading, ids and redaction.

Standard library only, like every other script Locus ships beside a skill. The JSON Schema
in schema/ is the contract for other readers (Review Desk validates with ajv); this module
does the checks a schema cannot — references between collections, files on disk, secrets —
and none of the ones it can, except where a missing field would crash a check below.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

SCHEMA_ID = "evidence-run/v1"

STATUSES = ("met", "partial", "not_met", "diverges", "outside", "not_run")
# A row in one of these is what a surgical re-run goes back for. `met` and `outside` are
# settled unless the diff touches the flow that showed them.
OPEN_STATUSES = ("partial", "not_met", "diverges", "not_run")
SEVERITIES = ("blocker", "should", "nit", "question")
EVIDENCE_KINDS = ("screenshot", "video", "http", "log", "db", "cli", "file", "note")
LAYERS = ("original", "ticket", "work")
DECISIONS = ("ready", "ready_with_fixes", "request_changes", "blocked", "cannot_verify")
AUTH_MODES = ("real_signin", "bypass", "token_injected", "none")

REDACTED = "[REDACTED]"

# Header names whose value is a credential whatever it looks like.
SECRET_HEADERS = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-token",
    "x-csrf-token",
    "x-xsrf-token",
}

# A key that names a secret. Matched against the whole key, case-insensitively: a prefix is
# free (`client_secret`, `user_password`), a suffix only where it still names the secret
# (`password_confirmation`, `current_password`), so `token_type` and `password_policy` pass.
SECRET_KEY = re.compile(
    r"^(.*_)?(password|passwd|pwd|secret|api_?key|access_?token|refresh_?token|id_?token|"
    r"auth_?token|session_?id|bearer|private_?key|client_?secret|code_?verifier)"
    r"(_(confirmation|confirm|again|repeat|new|old|current|plain|value))?$",
    re.I,
)

# Values that are a credential wherever they appear: inside a log line, a response body
# pasted as a string, a curl command.
SECRET_VALUE_PATTERNS = (
    ("bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9\-._~+/]{12,}=*", re.I)),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("basic auth", re.compile(r"\bBasic\s+[A-Za-z0-9+/]{12,}=*")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("Linear key", re.compile(r"\blin_(api|oauth)_[A-Za-z0-9]{20,}")),
    ("Anthropic key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("AWS key id", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("password in URL", re.compile(r"://[^/\s:@]+:[^/\s@]+@")),
)


def load(path: str | Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def dump(doc: dict, path: str | Path) -> None:
    Path(path).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def current_run(doc: dict) -> int:
    runs = doc.get("runs") or []
    return max((r.get("n", 0) for r in runs), default=1) or 1


def evidence_number(eid: str) -> int:
    m = re.fullmatch(r"E-(\d+)", eid or "")
    return int(m.group(1)) if m else 0


def next_evidence_number(doc: dict) -> int:
    return max((evidence_number(e.get("id", "")) for e in doc.get("evidence", [])), default=0) + 1


# ---------------------------------------------------------------- secrets


def _is_redacted(value) -> bool:
    return value in (None, "", REDACTED) or (isinstance(value, str) and value.startswith(REDACTED))


def find_secrets(node, path: str = "$") -> list[tuple[str, str]]:
    """Every place in `node` that still holds a credential, as (json-path, what)."""
    hits: list[tuple[str, str]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}"
            if key.lower() == "headers" and isinstance(value, dict):
                for h, hv in value.items():
                    if h.lower() in SECRET_HEADERS and not _is_redacted(hv):
                        hits.append((f"{here}.{h}", f"unredacted {h} header"))
            if isinstance(key, str) and SECRET_KEY.match(key) and isinstance(value, str) and not _is_redacted(value):
                hits.append((here, f"a value under the secret-like key {key!r}"))
            hits.extend(find_secrets(value, here))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            hits.extend(find_secrets(value, f"{path}[{i}]"))
    elif isinstance(node, str):
        for name, rx in SECRET_VALUE_PATTERNS:
            if rx.search(node):
                hits.append((path, f"a {name}"))
    return hits


def redact(node):
    """A copy of `node` with every credential `find_secrets` would report replaced.

    Header values and secret-keyed values are replaced whole; a credential inside a longer
    string is replaced in place, so a log line keeps the words around it.
    """
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key.lower() == "headers" and isinstance(value, dict):
                out[key] = {
                    h: (REDACTED if h.lower() in SECRET_HEADERS and not _is_redacted(hv) else redact(hv))
                    for h, hv in value.items()
                }
            elif isinstance(key, str) and SECRET_KEY.match(key) and isinstance(value, str) and not _is_redacted(value):
                out[key] = REDACTED
            else:
                out[key] = redact(value)
        return out
    if isinstance(node, list):
        return [redact(v) for v in node]
    if isinstance(node, str):
        for name, rx in SECRET_VALUE_PATTERNS:
            node = rx.sub(f"{REDACTED} ({name})", node)
        return node
    return node
