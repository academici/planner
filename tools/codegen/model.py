"""Schema discovery, canonical hashing, and data model for planner codegen."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from planner.bootstrap.modules import MANIFESTS
from planner.bootstrap.schema_loader import build_schema_registry

__all__ = [
    "CodegenError",
    "SchemaBundle",
    "SchemaDocument",
    "canonical_json",
    "discover_schema_roots",
    "load_schema_bundle",
    "schema_class_name",
    "schema_class_names",
    "schema_digest",
]

_SCHEMA_FILE_RE = re.compile(r".+\.v[1-9][0-9]*\.json")
_URN_RE = re.compile(r"urn:planner:(?P<module>[a-z][a-z0-9_-]*)(?::[a-z0-9][a-z0-9._-]*)+:v[1-9][0-9]*")
_CONTRACT_KINDS = frozenset({"command", "query", "result", "view", "event", "document", "api"})


class CodegenError(Exception):
    """Raised when schema loading or contract rendering fails."""


@dataclass(frozen=True, slots=True)
class SchemaDocument:
    urn: str
    rel_path: str
    module: str
    content: dict[str, Any]
    digest: str


@dataclass(frozen=True, slots=True)
class SchemaBundle:
    documents: dict[str, SchemaDocument]
    digest: str

    def raw_documents(self) -> dict[str, dict[str, Any]]:
        return {urn: doc.content for urn, doc in sorted(self.documents.items())}


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def schema_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def discover_schema_roots(root: Path) -> tuple[Path, ...]:
    """Return every packaged schema directory under ``src/planner``."""
    roots: list[Path] = []
    central = root / "src/planner/schemas"
    if central.is_dir():
        roots.append(central)
    modules_dir = root / "src/planner/modules"
    if modules_dir.is_dir():
        roots.extend(mod for mod in sorted(modules_dir.glob("*/schemas")) if mod.is_dir())
    return tuple(roots)


def _is_contract_urn(urn: str) -> bool:
    parts = urn.split(":")
    return len(parts) >= 5 and parts[3] in _CONTRACT_KINDS


def load_schema_bundle(root: Path, *, include_registered: bool = True) -> SchemaBundle:
    """Load all packaged ``*.v<N>.json`` schemas plus registered planner DTO/event contracts."""
    docs: dict[str, SchemaDocument] = {}
    for schema_root in discover_schema_roots(root):
        for path in sorted(schema_root.rglob("*.json")):
            if "data" in path.relative_to(schema_root).parts or path.name == "schema-lock.json":
                continue
            if _SCHEMA_FILE_RE.fullmatch(path.name) is None:
                continue
            try:
                parsed: object = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CodegenError(f"Failed to parse schema {path}: {exc}") from exc
            if not isinstance(parsed, dict):
                raise CodegenError(f"Schema {path} must be a JSON object")
            document = cast("dict[str, Any]", parsed)
            urn = document.get("$id")
            if not isinstance(urn, str) or _URN_RE.fullmatch(urn) is None:
                raise CodegenError(f"Schema {path} has invalid $id {urn!r}")
            match = _URN_RE.fullmatch(urn)
            assert match is not None  # noqa: S101
            rel = path.relative_to(root).as_posix()
            if urn in docs:
                raise CodegenError(f"Duplicate schema URN {urn!r} in {docs[urn].rel_path} and {rel}")
            docs[urn] = SchemaDocument(
                urn=urn,
                rel_path=rel,
                module=match.group("module"),
                content=document,
                digest=schema_digest(document),
            )

    if include_registered:
        registry = build_schema_registry(MANIFESTS)
        for urn in sorted(registry.urns()):
            if urn in docs or not _is_contract_urn(urn):
                continue
            match = _URN_RE.fullmatch(urn)
            if match is None:
                continue
            document = dict(registry.get(urn))
            docs[urn] = SchemaDocument(
                urn=urn,
                rel_path=f"<registry>/{urn}",
                module=match.group("module"),
                content=document,
                digest=schema_digest(document),
            )

    ordered = {urn: docs[urn] for urn in sorted(docs)}
    bundle_digest = schema_digest({urn: doc.content for urn, doc in ordered.items()})
    return SchemaBundle(documents=ordered, digest=bundle_digest)


def to_pascal_case(name: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", name)
    return "".join(part[:1].upper() + part[1:] for part in parts if part)


def schema_class_name(doc: SchemaDocument) -> str:
    title = doc.content.get("title")
    if isinstance(title, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", title):
        return title
    segments = doc.urn.split(":")
    return to_pascal_case("-".join(segments[2:-1]))


def schema_class_names(bundle: SchemaBundle) -> dict[str, str]:
    """Assign deterministic, globally unique type names for every object schema in ``bundle``."""
    object_docs = [doc for doc in bundle.documents.values() if doc.content.get("type") == "object"]
    raw_counts: dict[str, int] = {}
    for doc in object_docs:
        base = schema_class_name(doc)
        raw_counts[base] = raw_counts.get(base, 0) + 1

    assigned: dict[str, str] = {}
    used: set[str] = set()
    for doc in object_docs:
        base = schema_class_name(doc)
        if raw_counts[base] == 1 and base not in used:
            candidate = base
        else:
            segments = doc.urn.split(":")
            candidate = to_pascal_case("-".join(segments[2:-1]))
            if candidate in used:
                candidate = f"{to_pascal_case(doc.module)}{base}"
            suffix = 2
            final_name = candidate
            while final_name in used:
                final_name = f"{candidate}{suffix}"
                suffix += 1
            candidate = final_name
        assigned[doc.urn] = candidate
        used.add(candidate)
    return assigned


def object_properties(doc: Mapping[str, Any]) -> tuple[dict[str, Any], set[str]]:
    props = doc.get("properties")
    required = doc.get("required")
    prop_map = dict(cast("Mapping[str, Any]", props)) if isinstance(props, Mapping) else {}
    req_set = {str(item) for item in cast("list[object]", required)} if isinstance(required, list) else set()
    return prop_map, req_set
