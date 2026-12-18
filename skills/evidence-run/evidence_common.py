"""Shared by evidence_lint.py, render.py and rerun.py: loading, ids and redaction.

Standard library only, like every other script Locus ships beside a skill. The JSON Schema
in schema/ is the contract for other readers (Review Desk validates with a full JSON Schema
validator); `schema_errors` checks it here, and this module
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
STUB_ORIGINS = ("run", "change")
SHOT_SCOPES = ("full_page", "viewport", "element")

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
    r"auth_?token|session_?id|bearer|private_?key|client_?secret|code_?verifier|"
    r"token|csrf_?token|xsrf_?token|otp|one_?time_?(code|password)|totp|mfa_?code|recovery_?code)"
    r"(_(confirmation|confirm|again|repeat|new|old|current|plain|value))?$",
    re.I,
)

# `key=value` inside a string: a form-encoded body, a URL's query, a log line. The key is the
# name as a form sends it, so `user[password]` and `password_confirmation` both count.
FORM_PAIR = re.compile(r"(?:(?<=^)|(?<=[?&;\s]))([A-Za-z0-9_.\-\[\]]+)=([^&\s#\"']*)")

# An OAuth authorization code is only a secret beside its `state`: a bare `code=` is a
# discount code as often as anything else, so it is matched only where `state=` is present too.
OAUTH_STATE = re.compile(r"(?:^|[?&])state=", re.I)


def _form_key(key: str) -> str:
    """`user[password]` → `password`; `data.password` → `password`."""
    return re.split(r"[\[\].]", key.rstrip("]"))[-1] or key


def _secret_pairs(text: str) -> list[tuple[str, str, int, int]]:
    """Every `key=value` in `text` whose value is a credential: (key, what, start, end) of the value."""
    hits = []
    oauth = bool(OAUTH_STATE.search(text))
    for m in FORM_PAIR.finditer(text):
        key, value = m.group(1), m.group(2)
        if not value or value.startswith(REDACTED) or value.startswith("%5BREDACTED"):
            continue
        name = _form_key(key)
        if SECRET_KEY.match(name):
            hits.append((key, f"a value for the form field {key!r}", m.start(2), m.end(2)))
        elif oauth and name.lower() == "code":
            hits.append((key, "an OAuth authorization code", m.start(2), m.end(2)))
    return hits


def _json_in_string(text: str):
    """The parsed value when a string holds a JSON object or array, else None."""
    t = text.strip()
    if len(t) < 2 or t[0] not in "{[" or t[-1] not in "}]":
        return None
    try:
        parsed = json.loads(t)
    except ValueError:
        return None
    return parsed if isinstance(parsed, (dict, list)) else None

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


SCHEMA_FILE = Path(__file__).resolve().parent / "schema" / "evidence-run.v1.schema.json"
_TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}


def _type_ok(value, t: str) -> bool:
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, _TYPES[t])


def schema_errors(doc, schema: dict | None = None, limit: int = 50) -> list[str]:
    """Check doc against schema/evidence-run.v1.schema.json, standard library only.

    Covers exactly the keywords the schema uses (type, required, properties,
    additionalProperties, items, minItems, minLength, minimum, enum, const, pattern, oneOf,
    $ref to $defs); `format` is an annotation and is not checked. Other readers (Review
    Desk) run a full validator against the same file, so a document that passes here and
    fails there is a bug in this function.
    """
    root = schema or json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    errs: list[str] = []

    def walk(v, s: dict, at: str) -> None:
        if len(errs) >= limit:
            return
        if "$ref" in s:
            s = root["$defs"][s["$ref"].rsplit("/", 1)[-1]]
        if "oneOf" in s:
            hits = [b for b in s["oneOf"] if not _sub(v, b)]
            if len(hits) != 1:
                errs.append(f"{at}: matches {len(hits)} of the oneOf branches, not exactly 1")
            return
        t = s.get("type")
        if t is not None:
            ts = t if isinstance(t, list) else [t]
            if not any(_type_ok(v, x) for x in ts):
                errs.append(f"{at}: is {type(v).__name__}, the schema wants {' or '.join(ts)}")
                return
        if "const" in s and v != s["const"]:
            errs.append(f"{at}: must be {s['const']!r}")
        if "enum" in s and v not in s["enum"]:
            errs.append(f"{at}: {v!r} is not one of {s['enum']}")
        if isinstance(v, str):
            if len(v) < s.get("minLength", 0):
                errs.append(f"{at}: shorter than {s['minLength']}")
            if "pattern" in s and not re.search(s["pattern"], v):
                errs.append(f"{at}: {v!r} does not match {s['pattern']}")
        if isinstance(v, (int, float)) and not isinstance(v, bool) and "minimum" in s and v < s["minimum"]:
            errs.append(f"{at}: below {s['minimum']}")
        if isinstance(v, list):
            if len(v) < s.get("minItems", 0):
                errs.append(f"{at}: fewer than {s['minItems']} items")
            if "items" in s:
                for i, x in enumerate(v):
                    walk(x, s["items"], f"{at}[{i}]")
        if isinstance(v, dict):
            props = s.get("properties", {})
            for k in s.get("required", []):
                if k not in v:
                    errs.append(f"{at}: missing {k!r}")
            for k, x in v.items():
                if k in props:
                    walk(x, props[k], f"{at}.{k}")
                elif s.get("additionalProperties") is False:
                    errs.append(f"{at}: {k!r} is not in the schema")
                elif isinstance(s.get("additionalProperties"), dict):
                    walk(x, s["additionalProperties"], f"{at}.{k}")

    def _sub(v, s) -> list[str]:
        saved = len(errs)
        walk(v, s, "$")
        found = errs[saved:]
        del errs[saved:]
        return found

    walk(doc, root, "$")
    return errs


def stub_list(item: dict) -> list[str]:
    """An item's stub ids: `stub` may be one id or a list."""
    s = item.get("stub")
    return [s] if isinstance(s, str) else list(s or [])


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
        inner = _json_in_string(node)
        if inner is not None:
            # A body captured as text is still a body: look inside it as if it were parsed.
            hits.extend((p.replace("$", f"{path}<json>", 1), what) for p, what in find_secrets(inner))
        else:
            hits.extend((path, what) for _, what, _, _ in _secret_pairs(node))
    return hits


# A home directory in a stack trace names the person's username: personal, never needed.
# Mirrors capture.mjs's HOME_PATH.
HOME_PATH = re.compile(r"""(?:/Users|/home)/[^/\s"'\\]+(?=/)|[A-Za-z]:\\{1,2}Users\\{1,2}[^\\\s"']+(?=\\)""")


def strip_home(node):
    """A copy of `node` with every home directory in its strings written as `~`."""
    if isinstance(node, dict):
        return {k: strip_home(v) for k, v in node.items()}
    if isinstance(node, list):
        return [strip_home(v) for v in node]
    return HOME_PATH.sub("~", node) if isinstance(node, str) else node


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
        inner = _json_in_string(node)
        if inner is not None and find_secrets(inner):
            return json.dumps(redact(inner), ensure_ascii=False)
        for name, rx in SECRET_VALUE_PATTERNS:
            node = rx.sub(f"{REDACTED} ({name})", node)
        # Replace from the end, so earlier offsets stay valid.
        for _, _, start, end in reversed(_secret_pairs(node)):
            node = node[:start] + REDACTED + node[end:]
        return node
    return node
