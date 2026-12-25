"""Export and check Datamatic's HTTP contract (OpenAPI) without starting anything.

    python -m app.datamatic.contract export --out FILE [--pinned FILE]
    python -m app.datamatic.contract check --pinned FILE
    python -m app.datamatic.contract compat --baseline FILE [--candidate FILE]

The export is built from the supported factory with a fixed synthetic
configuration, so the process environment and any dotenv file cannot change
it. Output is canonical JSON (sorted keys, two-space indent, LF, UTF-8) with no
timestamps or machine paths; the checksum is SHA-256 of those exact bytes.

Compatibility rule (see contracts/README.md): within one major ``info.version``
only additive changes are allowed. A breaking change needs a major version
bump and a re-pinned contract. ``check`` fails on any unpinned difference;
``compat`` judges a candidate against an *approved earlier release* (never only
against its own pin), following every ``$ref`` into request bodies, parameters
and responses: fields, requiredness, types, nullability and enum direction.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

#: Which way data flows: a request is sent by the client, a response read by it.
Direction = Literal["request", "response"]


def export_document() -> dict[str, Any]:
    """The data-mode contract, with company sign-in (DM-04): built, never started.

    The settings are synthetic and the readiness object is a placeholder, so the
    export reads no password file and opens no connection.
    """
    from app.datamatic.factory import create_app
    from app.datamatic.settings import RuntimeSettings

    synthetic = RuntimeSettings(  # type: ignore[call-arg]
        _env_file=None,
        env="test",
        log_level="ERROR",
        modules="",
        mode="data",
        db_host="contract.invalid",
        db_user="datamatic_runtime",
        db_password_file="unused-by-the-export",  # noqa: S106 - a path the export never reads
        # DM-04: the production contract includes company sign-in and the signed-in API.
        identity="oidc",
        oidc_issuer="https://issuer.invalid/realm",
        oidc_client_id="datamatic",
        oidc_client_secret_file="unused-by-the-export",  # noqa: S106 - never read
        oidc_authorization_endpoint="https://issuer.invalid/auth",
        oidc_token_endpoint="https://issuer.invalid/token",  # noqa: S106 - an address
        oidc_jwks_uri="https://issuer.invalid/certs",
        oidc_redirect_uri="https://web.invalid/api/auth/callback",
        identity_key_file="unused-by-the-export",  # never read
    )
    placeholder: Any = object()
    return create_app(
        synthetic,
        readiness_factory=lambda *_: placeholder,
        identity_factory=lambda *_: placeholder,
    ).openapi()


def render(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Change:
    kind: str  # "breaking" or "additive"
    where: str
    what: str

    def __str__(self) -> str:
        return f"{self.kind:9} {self.where}: {self.what}"


# ── schemas ──────────────────────────────────────────────────────────────────────


def _resolve(document: dict[str, Any], schema: Any) -> tuple[Any, str | None]:
    """Follow ``$ref`` (and a lone ``allOf`` wrapper) to the schema; the last ref's name."""
    name = None
    for _ in range(32):
        if not isinstance(schema, dict):
            break
        if "$ref" in schema:
            ref = schema["$ref"]
            if not isinstance(ref, str) or not ref.startswith("#/"):
                break
            name = ref.rsplit("/", 1)[-1]
            node: Any = document
            for part in ref[2:].split("/"):
                node = node.get(part, {}) if isinstance(node, dict) else {}
            schema = node
            continue
        all_of = schema.get("allOf")
        if isinstance(all_of, list) and len(all_of) == 1 and len(schema) <= 3:
            schema = all_of[0]
            continue
        break
    return schema, name


def _split_null(document: dict[str, Any], schema: Any) -> tuple[Any, bool, str | None]:
    """A schema without its ``null`` alternative, whether null is allowed, and its ref name."""
    schema, name = _resolve(document, schema)
    if not isinstance(schema, dict):
        return schema, False, name
    nullable = schema.get("type") == "null" or schema.get("nullable") is True
    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if not isinstance(variants, list):
            continue
        rest = [v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")]
        if len(rest) < len(variants):
            nullable = True
            if len(rest) == 1:
                inner, inner_nullable, inner_name = _split_null(document, rest[0])
                return inner, True, inner_name or name
            schema = {**schema, key: rest}
    types = schema.get("type")
    if isinstance(types, list) and "null" in types:
        nullable = True
        others = [t for t in types if t != "null"]
        schema = {**schema, "type": others[0] if len(others) == 1 else others}
    return schema, nullable, name


def _values(schema: dict[str, Any]) -> set[str] | None:
    """The values a schema allows when it lists them (enum or const), else None."""
    if "const" in schema:
        return {json.dumps(schema["const"], sort_keys=True)}
    if isinstance(schema.get("enum"), list):
        return {json.dumps(v, sort_keys=True) for v in schema["enum"]}
    return None


def _type(schema: dict[str, Any]) -> Any:
    t = schema.get("type")
    if t is None and "properties" in schema:
        return "object"
    return tuple(t) if isinstance(t, list) else t


#: Request constraints, and which way loosens each (a client already sending valid data keeps
#: passing only if the new bound is at least as loose).
_LOOSER_IF_HIGHER = ("maxLength", "maxItems", "maximum", "exclusiveMaximum", "maxProperties")
_LOOSER_IF_LOWER = ("minLength", "minItems", "minimum", "exclusiveMinimum", "minProperties")


@dataclass
class _Walk:
    old_doc: dict[str, Any]
    new_doc: dict[str, Any]
    out: list[Change]
    seen: set[tuple[str, str, str]]

    def add(self, kind: str, where: str, what: str) -> None:
        self.out.append(Change(kind, where, what))

    def schema(self, old: Any, new: Any, where: str, direction: Direction) -> None:
        old_s, old_null, old_name = _split_null(self.old_doc, old)
        new_s, new_null, new_name = _split_null(self.new_doc, new)
        # Nullability belongs to the place a schema is used: a response that may now be null
        # breaks a reader that never expected it; a request that may no longer be null breaks
        # a sender that sends it.
        if old_null != new_null:
            widened = new_null and not old_null
            breaking = widened if direction == "response" else not widened
            self.add(
                "breaking" if breaking else "additive",
                where,
                f"{direction} {'may now be null' if widened else 'is no longer nullable'}",
            )
        if old_name and new_name:
            # A named component is compared once per direction; later uses say where it is.
            key = (old_name, new_name, direction)
            if key in self.seen:
                return
            self.seen.add(key)
            where = (
                f"{where} ({new_name})"
                if old_name == new_name
                else (f"{where} ({old_name} -> {new_name})")
            )
        if old_s is None and new_s is None:
            return
        if not isinstance(old_s, dict) or not isinstance(new_s, dict):
            if old_s != new_s:
                self.add("breaking", where, "schema replaced")
            return
        old_t, new_t = _type(old_s), _type(new_s)
        if old_t != new_t:
            self.add("breaking", where, f"type changed: {old_t} -> {new_t}")
            return
        self._enum(old_s, new_s, where, direction)
        if direction == "request":
            self._constraints(old_s, new_s, where)
        for alt in ("anyOf", "oneOf"):
            old_v, new_v = old_s.get(alt), new_s.get(alt)
            if isinstance(old_v, list) or isinstance(new_v, list):
                old_v, new_v = old_v or [], new_v or []
                if len(old_v) != len(new_v):
                    self.add("breaking", where, f"{alt} alternatives changed")
                for i, (a, b) in enumerate(zip(old_v, new_v, strict=False)):
                    self.schema(a, b, f"{where}<{alt}[{i}]>", direction)
        if old_t == "array" or "items" in old_s or "items" in new_s:
            self.schema(old_s.get("items"), new_s.get("items"), f"{where}[]", direction)
        if old_t == "object" or "properties" in old_s or "properties" in new_s:
            self._object(old_s, new_s, where, direction)

    def _enum(self, old_s: dict[str, Any], new_s: dict[str, Any], where: str, d: str) -> None:
        old_v, new_v = _values(old_s), _values(new_s)
        if old_v is None and new_v is None:
            return
        if old_v is None or new_v is None:
            # A free value became a fixed list (narrowed) or the reverse (widened).
            narrowed = new_v is not None
            breaking = narrowed if d == "request" else not narrowed
            self.add(
                "breaking" if breaking else "additive",
                where,
                f"{d} values {'restricted to a list' if narrowed else 'no longer listed'}",
            )
            return
        added, removed = sorted(new_v - old_v), sorted(old_v - new_v)
        if added:
            # A reader meeting a value it does not know breaks; a server accepting more is fine.
            self.add(
                "breaking" if d == "response" else "additive",
                where,
                f"{d} enum value(s) added: {', '.join(added)}",
            )
        if removed:
            self.add(
                "breaking" if d == "request" else "additive",
                where,
                f"{d} enum value(s) removed: {', '.join(removed)}",
            )

    def _constraints(self, old_s: dict[str, Any], new_s: dict[str, Any], where: str) -> None:
        if old_s.get("pattern") != new_s.get("pattern") and new_s.get("pattern") is not None:
            self.add("breaking", where, "request pattern changed")
        if old_s.get("format") != new_s.get("format") and new_s.get("format") is not None:
            self.add("breaking", where, "request format changed")
        for key in (*_LOOSER_IF_HIGHER, *_LOOSER_IF_LOWER):
            a, b = old_s.get(key), new_s.get(key)
            if a == b:
                continue
            if b is None:
                looser = True
            elif a is None:
                looser = False
            else:
                looser = b > a if key in _LOOSER_IF_HIGHER else b < a
            self.add(
                "additive" if looser else "breaking",
                where,
                f"request {key} {'loosened' if looser else 'tightened'}: {a} -> {b}",
            )

    def _object(self, old_s: dict[str, Any], new_s: dict[str, Any], where: str, d: str) -> None:
        old_props, new_props = old_s.get("properties", {}), new_s.get("properties", {})
        old_req, new_req = set(old_s.get("required", [])), set(new_s.get("required", []))
        closed = new_s.get("additionalProperties") is False
        for name in sorted(old_props):
            at = f"{where}.{name}"
            if name not in new_props:
                # A reader loses a field; a sender's field is refused by a closed object.
                breaking = d == "response" or closed
                self.add("breaking" if breaking else "additive", at, "property removed")
                continue
            if name in old_req and name not in new_req:
                self.add(
                    "breaking" if d == "response" else "additive",
                    at,
                    "no longer always present" if d == "response" else "no longer required",
                )
            elif name not in old_req and name in new_req:
                self.add(
                    "breaking" if d == "request" else "additive",
                    at,
                    "now required" if d == "request" else "now always present",
                )
            self.schema(old_props[name], new_props[name], at, d)  # type: ignore[arg-type]
        for name in sorted(set(new_props) - set(old_props)):
            required = name in new_req
            self.add(
                "breaking" if d == "request" and required else "additive",
                f"{where}.{name}",
                "required property added" if required else "property added",
            )
        old_extra, new_extra = old_s.get("additionalProperties"), new_s.get("additionalProperties")
        if isinstance(old_extra, dict) or isinstance(new_extra, dict):
            self.schema(old_extra, new_extra, f"{where}{{*}}", d)  # type: ignore[arg-type]
        elif old_extra is not False and new_extra is False and d == "request":
            self.add("breaking", where, "request no longer accepts other properties")


def _json_schema(part: Any) -> Any:
    return (part or {}).get("content", {}).get("application/json", {}).get("schema")


def _operation(w: _Walk, before: dict[str, Any], after: dict[str, Any], where: str) -> None:
    if before.get("operationId") != after.get("operationId"):
        w.add("breaking", where, "operationId changed")
    params_before = {(p.get("in"), p.get("name")): p for p in before.get("parameters", [])}
    params_after = {(p.get("in"), p.get("name")): p for p in after.get("parameters", [])}
    for key in sorted(set(params_before) | set(params_after), key=str):
        old_p, new_p = params_before.get(key), params_after.get(key)
        at = f"{where} {key[0]}:{key[1]}"
        if new_p is None:
            w.add("breaking" if key[0] == "path" else "additive", at, "parameter removed")
        elif old_p is None:
            w.add(
                "breaking" if new_p.get("required") else "additive",
                at,
                "new required parameter" if new_p.get("required") else "optional parameter added",
            )
        else:
            if new_p.get("required") and not old_p.get("required"):
                w.add("breaking", at, "parameter now required")
            w.schema(old_p.get("schema"), new_p.get("schema"), at, "request")
    body_before, body_after = before.get("requestBody"), after.get("requestBody")
    if body_before and not body_after:
        w.add("breaking", f"{where} body", "request body removed")
    elif body_after and not body_before:
        w.add(
            "breaking" if body_after.get("required") else "additive",
            f"{where} body",
            "request body added",
        )
    elif body_before and body_after:
        if body_after.get("required") and not body_before.get("required"):
            w.add("breaking", f"{where} body", "request body now required")
        w.schema(_json_schema(body_before), _json_schema(body_after), f"{where} body", "request")
    responses_before, responses_after = before.get("responses", {}), after.get("responses", {})
    for status in sorted(set(responses_before) | set(responses_after)):
        old_r, new_r = responses_before.get(status), responses_after.get(status)
        at = f"{where} {status}"
        if new_r is None:
            w.add("breaking", at, "response removed")
        elif old_r is None:
            w.add("additive", at, "response added")
        else:
            w.schema(_json_schema(old_r), _json_schema(new_r), at, "response")


def compare(old: dict[str, Any], new: dict[str, Any]) -> list[Change]:
    """Differences a client would notice, classified as breaking or additive.

    Every operation's parameters, request body and responses are followed through their
    referenced schemas. A change is reported once per component and direction, at the first
    place it is met; breaking changes are reported even when operations were also added.
    """
    w = _Walk(old, new, [], set())
    old_paths, new_paths = old.get("paths", {}), new.get("paths", {})
    for path in sorted(set(old_paths) | set(new_paths)):
        for method in HTTP_METHODS:
            before = old_paths.get(path, {}).get(method)
            after = new_paths.get(path, {}).get(method)
            where = f"{method.upper()} {path}"
            if before and not after:
                w.add("breaking", where, "operation removed")
            elif after and not before:
                w.add("additive", where, "operation added")
            elif before and after:
                _operation(w, before, after, where)
    if old.get("info", {}).get("version") != new.get("info", {}).get("version"):
        w.add(
            "additive",
            "info.version",
            f"{old.get('info', {}).get('version')} -> {new.get('info', {}).get('version')}",
        )
    return w.out


def _version(document: dict[str, Any]) -> tuple[int, int, int]:
    raw = str(document.get("info", {}).get("version", "0.0.0"))
    parts = (raw.split("-", 1)[0].split(".") + ["0", "0", "0"])[:3]
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return 0, 0, 0


def _major(document: dict[str, Any]) -> str:
    return str(_version(document)[0])


def judge(baseline: dict[str, Any], candidate: dict[str, Any]) -> tuple[bool, list[str]]:
    """Whether ``candidate`` may follow the approved ``baseline`` under the version rule.

    Breaking changes need a higher major version; any other change needs a higher version;
    a version never goes down.
    """
    changes = [c for c in compare(baseline, candidate) if c.where != "info.version"]
    breaking = [c for c in changes if c.kind == "breaking"]
    before, after = _version(baseline), _version(candidate)
    shown = ".".join(map(str, before)), ".".join(map(str, after))
    lines = [
        f"baseline {shown[0]} -> candidate {shown[1]}: {len(breaking)} breaking, "
        f"{len(changes) - len(breaking)} additive"
    ]
    ok = True
    if after < before:
        ok = False
        lines.append("refused: the version went down")
    if breaking and after[0] <= before[0]:
        ok = False
        lines.append(f"refused: breaking change(s) need major version {before[0] + 1}.0.0")
    elif changes and after <= before:
        ok = False
        lines.append("refused: changes need a new version")
    lines.append("accepted" if ok else "rejected")
    lines.extend(str(c) for c in changes)
    return ok, lines


Exporter = Callable[[], dict[str, Any]]


def check(pinned_path: Path, exporter: Exporter | None = None) -> tuple[bool, list[str]]:
    """True when the factory's contract equals the pinned bytes and checksum.

    ``exporter`` defaults to the production contract; the DM-03 preview harness passes
    its own, so both documents follow the same rule without sharing a file.
    """
    lines: list[str] = []
    pinned_bytes = pinned_path.read_bytes()
    checksum_path = pinned_path.with_name(pinned_path.name + ".sha256")
    recorded = (
        checksum_path.read_text(encoding="utf-8").split()[0] if checksum_path.exists() else ""
    )
    ok = True
    if recorded != sha256(pinned_bytes):
        ok = False
        lines.append("pinned contract does not match its recorded checksum")
    candidate = (exporter or export_document)()
    candidate_bytes = render(candidate)
    if candidate_bytes != pinned_bytes:
        ok = False
        changes = compare(json.loads(pinned_bytes), candidate)
        breaking = [c for c in changes if c.kind == "breaking"]
        lines.append(
            f"contract drift: {len(breaking)} breaking, {len(changes) - len(breaking)} other change(s)"
            if changes
            else "contract drift: formatting or metadata differs"
        )
        lines.extend(str(c) for c in changes)
    if ok:
        lines.append(f"contract matches pinned {pinned_path.name} sha256={recorded}")
    return ok, lines


def baseline_document(path: Path) -> dict[str, Any]:
    """An approved earlier release, refused unless it matches its recorded checksum."""
    data = path.read_bytes()
    recorded = path.with_name(path.name + ".sha256").read_text(encoding="utf-8").split()[0]
    if recorded != sha256(data):
        raise SystemExit(f"baseline {path.name} does not match its recorded checksum")
    document: dict[str, Any] = json.loads(data)
    return document


def write(out: Path, pinned: Path | None, exporter: Exporter | None = None) -> list[str]:
    """Write the contract and checksum. Refuses a breaking change without a major bump."""
    candidate = (exporter or export_document)()
    if pinned is not None and pinned.exists():
        old = json.loads(pinned.read_bytes())
        breaking = [c for c in compare(old, candidate) if c.kind == "breaking"]
        if breaking and _version(candidate)[0] <= _version(old)[0]:
            raise SystemExit(
                "refusing to pin: breaking change(s) without a major version bump\n"
                + "\n".join(str(c) for c in breaking)
            )
    data = render(candidate)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(data)
    out.with_name(out.name + ".sha256").write_bytes(f"{sha256(data)}  {out.name}\n".encode())
    return [f"wrote {out.name} sha256={sha256(data)} version={candidate['info']['version']}"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.datamatic.contract")
    sub = parser.add_subparsers(dest="command", required=True)
    exp = sub.add_parser("export")
    exp.add_argument("--out", type=Path, required=True)
    exp.add_argument("--pinned", type=Path)
    chk = sub.add_parser("check")
    chk.add_argument("--pinned", type=Path, required=True)
    cmp_ = sub.add_parser("compat")
    cmp_.add_argument("--baseline", type=Path, required=True)
    cmp_.add_argument("--candidate", type=Path, help="a document file (default: the factory's)")
    args = parser.parse_args(argv)
    if args.command == "export":
        print("\n".join(write(args.out, args.pinned)))
        return 0
    if args.command == "compat":
        base = baseline_document(args.baseline)
        candidate = json.loads(args.candidate.read_bytes()) if args.candidate else export_document()
        ok, lines = judge(base, candidate)
        print("\n".join(lines))
        return 0 if ok else 1
    ok, lines = check(args.pinned)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
