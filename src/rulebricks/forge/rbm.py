from __future__ import annotations

import json
import os
import re
import uuid
from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Mapping, Optional, Union

if TYPE_CHECKING:
    from ..client import Rulebricks
    from ..core.request_options import RequestOptions
    from .rule import Rule


RBM_SCHEMA_VERSION = 2
_LEGACY_ID_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")
_TOKEN_REFERENCE = re.compile(
    r"(?<!\$)\$[A-Z0-9_][A-Z0-9_.\-\(\)\[\]]*"
)
_UUID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_MANIFEST_KEYS = {
    "schema_version",
    "schemaVersion",
    "version",
    "exported_at",
    "exportedAt",
    "exported_from",
    "exportedFrom",
    "contexts",
    "entities",
    "values",
    "rules",
    "flows",
}


def _json_default(value: Any) -> Any:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _model_to_plain(value: Any) -> Any:
    if isinstance(value, RbmManifest):
        return value.to_dict()
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _model_to_plain(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_model_to_plain(child) for child in value]
    if hasattr(value, "model_dump"):
        try:
            return _model_to_plain(
                value.model_dump(by_alias=True, exclude_unset=True)
            )
        except TypeError:
            return _model_to_plain(value.model_dump(by_alias=True))
    if hasattr(value, "dict"):
        try:
            return _model_to_plain(
                value.dict(by_alias=True, exclude_unset=True)
            )
        except TypeError:
            try:
                return _model_to_plain(value.dict(by_alias=True))
            except TypeError:
                return _model_to_plain(value.dict())
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _model_to_plain(value.to_dict())
    if hasattr(value, "__dict__") and not isinstance(value, type):
        public = {
            key: child
            for key, child in vars(value).items()
            if not key.startswith("_")
        }
        if public:
            return _model_to_plain(public)
    return value


def _load_source(source: Any) -> Any:
    if isinstance(source, RbmManifest):
        return source.to_dict()
    if isinstance(source, os.PathLike):
        return json.loads(Path(source).read_text(encoding="utf-8"))
    if isinstance(source, (bytes, bytearray, memoryview)):
        try:
            return json.loads(bytes(source).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"RBM bytes must contain UTF-8 JSON: {exc}") from exc
    if isinstance(source, str):
        stripped = source.strip()
        if not stripped:
            raise ValueError("RBM input cannot be empty")
        if stripped.startswith(("{", "[")):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"RBM input is not valid JSON: {exc}") from exc
        try:
            candidate = Path(source)
            if candidate.is_file():
                return json.loads(candidate.read_text(encoding="utf-8"))
        except OSError:
            pass
        try:
            return json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "RBM string input must be JSON or the path to a JSON file"
            ) from exc
    return _model_to_plain(source)


def _is_manifest(value: Dict[str, Any]) -> bool:
    return ("version" in value and "name" in value) or (
        any(key in value for key in _MANIFEST_KEYS)
        and (
        any(key in value for key in ("contexts", "entities", "values", "rules", "flows"))
        or "schema_version" in value
        or "schemaVersion" in value
        or "exported_at" in value
        or "exportedAt" in value
        )
    )


def _is_legacy_rule(value: Dict[str, Any]) -> bool:
    return (
        "graph" not in value
        and "requestSchema" in value
        and "responseSchema" in value
        and not _is_manifest(value)
    )


def _is_legacy_flow(value: Dict[str, Any]) -> bool:
    graph = value.get("graph")
    return (
        isinstance(graph, dict)
        and isinstance(graph.get("nodes"), list)
        and not _is_manifest(value)
    )


def _validation_error(path: str, message: str) -> None:
    raise ValueError(f"RBM manifest validation failed at {path}: {message}")


def _resolve_aliases(
    value: Dict[str, Any],
    canonical: str,
    aliases: List[str],
    path: str,
) -> Any:
    present = [
        (key, value[key])
        for key in [canonical] + aliases
        if key in value
    ]
    if not present:
        return None
    first_key, first_value = present[0]
    for key, candidate in present[1:]:
        if candidate != first_value:
            raise ValueError(
                f'Conflicting aliases at {path}: "{first_key}" and "{key}"'
            )
    for alias in aliases:
        value.pop(alias, None)
    value[canonical] = first_value
    return first_value


def _expect_dict(value: Any, path: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        _validation_error(path, "expected an object")
    return deepcopy(value)


def _expect_string(value: Any, path: str, *, nullable: bool = False) -> Any:
    if nullable and value is None:
        return None
    if not isinstance(value, str):
        _validation_error(path, "expected a string")
    return value


def _expect_bool(value: Any, path: str) -> bool:
    if not isinstance(value, bool):
        _validation_error(path, "expected a boolean")
    return value


def _expect_number(value: Any, path: str) -> Union[int, float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _validation_error(path, "expected a number")
    return value


def _expect_integer(
    value: Any,
    path: str,
    *,
    minimum: int,
    nullable: bool = False,
) -> Any:
    if nullable and value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        _validation_error(path, f"expected an integer >= {minimum}")
    return value


def _expect_list(value: Any, path: str) -> List[Any]:
    if not isinstance(value, list):
        _validation_error(path, "expected a list")
    return deepcopy(value)


def _expect_string_list(value: Any, path: str) -> List[str]:
    result = _expect_list(value, path)
    for index, item in enumerate(result):
        _expect_string(item, f"{path}[{index}]")
    return result


def _expect_uuid(value: Any, path: str) -> str:
    _expect_string(value, path)
    if not _UUID_PATTERN.fullmatch(value):
        _validation_error(path, "expected a UUID")
    try:
        uuid.UUID(value)
    except ValueError:
        _validation_error(path, "expected a UUID")
    return value


def _normalize_base_asset(value: Any, path: str) -> Dict[str, Any]:
    normalized = _expect_dict(value, path)
    _resolve_aliases(normalized, "_exportId", ["_export_id", "exportId"], path)
    _resolve_aliases(normalized, "stableId", ["stable_id"], path)
    if "_exportId" not in normalized:
        _validation_error(f"{path}._exportId", "field is required")
    if "stableId" not in normalized:
        _validation_error(f"{path}.stableId", "field is required")
    _expect_string(normalized["_exportId"], f"{path}._exportId")
    _expect_uuid(normalized["stableId"], f"{path}.stableId")
    return normalized


def _normalize_relationship(value: Any, path: str) -> Dict[str, Any]:
    normalized = _normalize_base_asset(value, path)
    for canonical, aliases in (
        ("fromEntityExportId", ["from_entity_export_id"]),
        ("toEntityExportId", ["to_entity_export_id"]),
        ("relationType", ["relation_type"]),
        ("foreignKeyField", ["foreign_key_field"]),
    ):
        _resolve_aliases(normalized, canonical, aliases, path)
        if canonical not in normalized:
            _validation_error(f"{path}.{canonical}", "field is required")
        _expect_string(normalized[canonical], f"{path}.{canonical}")
    if normalized["relationType"] not in {"has_many", "has_one", "belongs_to"}:
        _validation_error(f"{path}.relationType", "invalid relationship type")
    for key in ("name", "description"):
        if key in normalized:
            _expect_string(normalized[key], f"{path}.{key}", nullable=True)
    return normalized


def _normalize_context(value: Any, path: str) -> Dict[str, Any]:
    normalized = _normalize_base_asset(value, path)
    if "data" not in normalized:
        _validation_error(f"{path}.data", "field is required")
    data = _expect_dict(normalized["data"], f"{path}.data")
    for key in ("slug", "name", "identity_field"):
        if key not in data:
            _validation_error(f"{path}.data.{key}", "field is required")
        _expect_string(data[key], f"{path}.data.{key}")
    if "description" in data:
        _expect_string(data["description"], f"{path}.data.description", nullable=True)
    schema = _expect_dict(
        data.get("schema", {"base": [], "derived": []}),
        f"{path}.data.schema",
    )
    schema["base"] = _expect_list(
        schema.get("base", []), f"{path}.data.schema.base"
    )
    schema["derived"] = _expect_list(
        schema.get("derived", []), f"{path}.data.schema.derived"
    )
    data["schema"] = schema
    for key, default in (("ttl_seconds", 86400), ("history_limit", 100)):
        data[key] = _expect_number(data.get(key, default), f"{path}.data.{key}")
    mismatch = data.get("on_schema_mismatch", "ignore")
    if mismatch not in {"reject", "ignore", "store"}:
        _validation_error(f"{path}.data.on_schema_mismatch", "invalid policy")
    data["on_schema_mismatch"] = mismatch
    data["auto_execute_decisions"] = _expect_bool(
        data.get("auto_execute_decisions", True),
        f"{path}.data.auto_execute_decisions",
    )
    data["source_objects"] = _expect_string_list(
        data.get("source_objects", []), f"{path}.data.source_objects"
    )
    normalized["data"] = data
    relationships = _expect_list(
        normalized.get("relationships", []), f"{path}.relationships"
    )
    normalized["relationships"] = [
        _normalize_relationship(item, f"{path}.relationships[{index}]")
        for index, item in enumerate(relationships)
    ]
    return normalized


def _normalize_value(value: Any, path: str) -> Dict[str, Any]:
    normalized = _normalize_base_asset(value, path)
    if "data" not in normalized:
        _validation_error(f"{path}.data", "field is required")
    data = _expect_dict(normalized["data"], f"{path}.data")
    for key in ("name", "type"):
        if key not in data:
            _validation_error(f"{path}.data.{key}", "field is required")
        _expect_string(data[key], f"{path}.data.{key}")
    if "value" not in data:
        _validation_error(f"{path}.data.value", "field is required")
    data["metadata"] = _expect_dict(
        data.get("metadata", {}), f"{path}.data.metadata"
    )
    normalized["data"] = data
    return normalized


def _normalize_rule_version(value: Any, path: str) -> Dict[str, Any]:
    normalized = _expect_dict(value, path)
    _resolve_aliases(normalized, "createdAt", ["created_at"], path)
    _resolve_aliases(normalized, "valueWorld", ["value_world"], path)
    if "version" not in normalized:
        _validation_error(f"{path}.version", "field is required")
    _expect_integer(normalized["version"], f"{path}.version", minimum=1)
    normalized["content"] = _expect_dict(
        normalized.get("content", {}), f"{path}.content"
    )
    normalized["rows"] = _expect_list(
        normalized.get("rows", []), f"{path}.rows"
    )
    for key in ("note", "createdAt"):
        if key in normalized:
            _expect_string(normalized[key], f"{path}.{key}", nullable=True)
        else:
            normalized[key] = None
    if "valueWorld" not in normalized:
        normalized["valueWorld"] = None
    elif normalized["valueWorld"] is not None:
        normalized["valueWorld"] = _expect_list(
            normalized["valueWorld"], f"{path}.valueWorld"
        )
    return normalized


def _normalize_rule(value: Any, path: str) -> Dict[str, Any]:
    normalized = _normalize_base_asset(value, path)
    for canonical, aliases in (
        ("entityExportId", ["entity_export_id"]),
        ("valueExportIds", ["value_export_ids"]),
        ("currentVersion", ["current_version"]),
    ):
        _resolve_aliases(normalized, canonical, aliases, path)
    if "data" not in normalized:
        _validation_error(f"{path}.data", "field is required")
    data = _expect_dict(normalized["data"], f"{path}.data")
    for key in ("slug", "name"):
        if key not in data:
            _validation_error(f"{path}.data.{key}", "field is required")
        _expect_string(data[key], f"{path}.data.{key}")
    if "description" in data:
        _expect_string(data["description"], f"{path}.data.description", nullable=True)
    data["labels"] = _normalize_labels(data.get("labels"))
    for key in (
        "requestSchema",
        "responseSchema",
        "published_requestSchema",
        "published_responseSchema",
        "published_conditions",
    ):
        if key in data and data[key] is not None:
            data[key] = _expect_list(data[key], f"{path}.data.{key}")
    # Omitted rows are restored from version snapshots by the application.
    # An explicit empty draft must remain distinguishable from absent rows.
    if "conditions" in data:
        data["conditions"] = _expect_list(data["conditions"], f"{path}.data.conditions")
    if "no_conditions" in data or "conditions" in data:
        data["no_conditions"] = _expect_integer(
            data.get("no_conditions", len(data.get("conditions", []))),
            f"{path}.data.no_conditions",
            minimum=0,
        )
    data["published"] = _expect_bool(
        data.get("published", False), f"{path}.data.published"
    )
    if "publishedAt" in data:
        _expect_string(data["publishedAt"], f"{path}.data.publishedAt", nullable=True)
    else:
        data["publishedAt"] = None
    mode = data.get("execution_mode_override")
    if mode not in {None, "transactional", "progressive"}:
        _validation_error(
            f"{path}.data.execution_mode_override", "invalid execution mode"
        )
    context_version = data.get("context_version")
    if context_version is not None:
        _expect_string(context_version, f"{path}.data.context_version")
    data["history"] = _expect_list(
        data.get("history", []), f"{path}.data.history"
    )
    normalized["data"] = data

    entity_export_id = normalized.get("entityExportId")
    if entity_export_id is not None:
        _expect_string(entity_export_id, f"{path}.entityExportId")
    normalized.setdefault("entityExportId", None)
    normalized["valueExportIds"] = _expect_string_list(
        normalized.get("valueExportIds", []), f"{path}.valueExportIds"
    )
    normalized["currentVersion"] = _expect_integer(
        normalized.get("currentVersion"),
        f"{path}.currentVersion",
        minimum=1,
        nullable=True,
    )
    versions = _expect_list(normalized.get("versions", []), f"{path}.versions")
    normalized["versions"] = [
        _normalize_rule_version(item, f"{path}.versions[{index}]")
        for index, item in enumerate(versions)
    ]
    return normalized


def _normalize_graph(value: Any, path: str) -> Dict[str, Any]:
    graph = _expect_dict(value, path)
    nodes = _expect_list(graph.get("nodes", []), f"{path}.nodes")
    edges = _expect_list(graph.get("edges", []), f"{path}.edges")
    for index, node_value in enumerate(nodes):
        node = _expect_dict(node_value, f"{path}.nodes[{index}]")
        for key in ("id", "type"):
            if key in node:
                _expect_string(node[key], f"{path}.nodes[{index}].{key}")
        nodes[index] = node
    for index, edge_value in enumerate(edges):
        edge = _expect_dict(edge_value, f"{path}.edges[{index}]")
        for key in ("id", "source", "target"):
            if key in edge:
                _expect_string(edge[key], f"{path}.edges[{index}].{key}")
        for key in ("sourceHandle", "targetHandle"):
            if key in edge:
                _expect_string(
                    edge[key], f"{path}.edges[{index}].{key}", nullable=True
                )
        edges[index] = edge
    graph["nodes"] = nodes
    graph["edges"] = edges
    return graph


def _normalize_flow(value: Any, path: str) -> Dict[str, Any]:
    normalized = _normalize_base_asset(value, path)
    for canonical, aliases in (
        ("originRuleExportId", ["origin_rule_export_id"]),
        ("ruleExportIds", ["rule_export_ids"]),
        ("flowExportIds", ["flow_export_ids"]),
    ):
        _resolve_aliases(normalized, canonical, aliases, path)
    if "data" not in normalized:
        _validation_error(f"{path}.data", "field is required")
    data = _expect_dict(normalized["data"], f"{path}.data")
    for key in ("slug", "name"):
        if key not in data:
            _validation_error(f"{path}.data.{key}", "field is required")
        _expect_string(data[key], f"{path}.data.{key}")
    if "description" in data:
        _expect_string(data["description"], f"{path}.data.description", nullable=True)
    data["labels"] = _normalize_labels(data.get("labels"))
    # Absence preserves version-derived graphs and existing workspace tests.
    if "graph" in data:
        data["graph"] = _normalize_graph(data["graph"], f"{path}.data.graph")
    if "testSuite" in data:
        data["testSuite"] = _expect_list(data["testSuite"], f"{path}.data.testSuite")
    data["published"] = _expect_bool(
        data.get("published", False), f"{path}.data.published"
    )
    if "publishedAt" in data:
        _expect_string(data["publishedAt"], f"{path}.data.publishedAt", nullable=True)
    else:
        data["publishedAt"] = None
    if data.get("published_graph") is not None:
        data["published_graph"] = _normalize_graph(
            data["published_graph"], f"{path}.data.published_graph"
        )
    if data.get("context_version") is not None:
        _expect_string(data["context_version"], f"{path}.data.context_version")
    data["history"] = _expect_list(
        data.get("history", []), f"{path}.data.history"
    )
    normalized["data"] = data
    if "originRuleExportId" not in normalized:
        _validation_error(f"{path}.originRuleExportId", "field is required")
    _expect_string(normalized["originRuleExportId"], f"{path}.originRuleExportId")
    normalized["ruleExportIds"] = _expect_string_list(
        normalized.get("ruleExportIds", []), f"{path}.ruleExportIds"
    )
    normalized["flowExportIds"] = _expect_string_list(
        normalized.get("flowExportIds", []), f"{path}.flowExportIds"
    )
    return normalized


def _parse_schema_version(value: Any) -> int:
    if isinstance(value, bool):
        return 1
    if isinstance(value, int):
        return value if value >= 1 else 1
    if isinstance(value, (float, str)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 1
        if number.is_integer() and number >= 1:
            return int(number)
    return 1


def _normalize_manifest_metadata(value: Dict[str, Any]) -> Dict[str, Any]:
    normalized = deepcopy(value)
    _resolve_aliases(
        normalized,
        "schema_version",
        ["schemaVersion", "version"],
        "$",
    )
    _resolve_aliases(normalized, "exported_at", ["exportedAt"], "$")
    _resolve_aliases(normalized, "exported_from", ["exportedFrom"], "$")
    _resolve_aliases(normalized, "contexts", ["entities"], "$")

    if "name" not in normalized:
        _validation_error("$.name", "field is required")
    _expect_string(normalized["name"], "$.name")
    if "exported_at" not in normalized:
        _validation_error("$.exported_at", "field is required")
    _expect_string(normalized["exported_at"], "$.exported_at")
    if "description" in normalized:
        _expect_string(normalized["description"], "$.description")
    if "exported_from" in normalized:
        _expect_string(normalized["exported_from"], "$.exported_from")
    normalized["schema_version"] = _parse_schema_version(
        normalized.get("schema_version")
    )

    validators = {
        "contexts": _normalize_context,
        "values": _normalize_value,
        "rules": _normalize_rule,
        "flows": _normalize_flow,
    }
    for collection, validator in validators.items():
        items = _expect_list(normalized.get(collection, []), f"$.{collection}")
        normalized[collection] = [
            validator(item, f"{collection}[{index}]")
            for index, item in enumerate(items)
        ]
    return normalized


def _normalize_labels(labels: Any) -> List[str]:
    source = labels if isinstance(labels, list) else ([] if labels is None else [labels])
    normalized: List[str] = []
    seen = set()
    for value in source:
        if not isinstance(value, str):
            continue
        label = re.sub(r"[^a-z0-9]", "", value.strip().lower())[:64]
        if not label or label in seen:
            continue
        normalized.append(label)
        seen.add(label)
        if len(normalized) == 50:
            break
    return normalized


def _stable_rule_id(rule: Rule) -> str:
    candidates = (
        getattr(rule, "stable_id", None),
        getattr(rule, "stableId", None),
        getattr(rule, "id", None),
    )
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        try:
            return str(uuid.UUID(candidate))
        except (ValueError, AttributeError):
            continue

    identity = next(
        (
            str(candidate)
            for candidate in candidates
            if candidate is not None and str(candidate)
        ),
        f"{getattr(rule, 'slug', '')}:{getattr(rule, 'name', '')}",
    )
    return str(uuid.uuid5(_LEGACY_ID_NAMESPACE, f"rulebricks-rbm:rule:{identity}"))


def _structured_dependency_references(value: Any) -> List[str]:
    references: List[str] = []
    seen = set()
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            marker = current.get("$rb")
            if marker == "globalValue":
                identifier = str(current.get("id") or current.get("name") or "<unknown>")
                reference = f"global value {identifier}"
                if reference not in seen:
                    seen.add(reference)
                    references.append(reference)
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)
    return references


def _function_cell_token_references(
    conditions: Any,
    response_schema: Any,
) -> List[str]:
    if not isinstance(conditions, list) or not isinstance(response_schema, list):
        return []
    function_keys = {
        field.get("key")
        for field in response_schema
        if isinstance(field, dict)
        and field.get("type") == "function"
        and isinstance(field.get("key"), str)
    }
    references: List[str] = []
    seen = set()
    for row in conditions:
        if not isinstance(row, dict) or not isinstance(row.get("response"), dict):
            continue
        for key, cell in row["response"].items():
            if key not in function_keys or not isinstance(cell, dict):
                continue
            code = cell.get("value")
            if not isinstance(code, str):
                continue
            for token in _TOKEN_REFERENCE.findall(code):
                reference = f"token {token}"
                if reference not in seen:
                    seen.add(reference)
                    references.append(reference)
    return references


def _dependency_references(rule: Dict[str, Any]) -> List[str]:
    references = _structured_dependency_references(rule)
    token_references = _function_cell_token_references(
        rule.get("conditions"),
        rule.get("responseSchema"),
    )
    token_references.extend(
        _function_cell_token_references(
            rule.get("published_conditions"),
            rule.get("published_responseSchema") or rule.get("responseSchema"),
        )
    )
    for reference in token_references:
        if reference not in references:
            references.append(reference)
    return references


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


class RbmManifest:
    """
    A lossless wrapper around canonical and server-compatible RBM JSON.

    Canonical manifests are normalized and validated against the RBM contract.
    Legacy raw rule/flow documents remain readable in their original shape for
    server import, matching the legacy transports accepted by the Node codec.
    """

    def __init__(self, document: Union[Dict[str, Any], List[Any]]):
        if not isinstance(document, (dict, list)):
            raise ValueError("RBM document must be a JSON object or compressed array")
        self._document = deepcopy(document)

    @classmethod
    def parse(cls, source: Any) -> RbmManifest:
        """
        Parse an RBM object, JSON string, bytes, path, API envelope, or legacy file.

        Compress-json arrays are deliberately preserved without local decoding so
        they can be passed through to the server import endpoint unchanged. Legacy
        raw rules and flows are likewise retained as readable JSON transports.
        """
        value = _load_source(source)
        for _ in range(6):
            if isinstance(value, str):
                value = _load_source(value)
                continue
            if (
                isinstance(value, dict)
                and "manifest" in value
                and isinstance(value.get("success"), bool)
            ):
                if value["success"] is False:
                    raise ValueError(
                        str(value.get("error") or "RBM API envelope reports failure")
                    )
                value = _model_to_plain(value["manifest"])
                continue
            break

        value = _model_to_plain(value)
        if isinstance(value, list):
            return cls(value)
        if not isinstance(value, dict):
            raise ValueError(
                "RBM input must contain a manifest, legacy rule, or legacy flow"
            )
        if _is_manifest(value):
            return cls(_normalize_manifest_metadata(value))
        if _is_legacy_rule(value) or _is_legacy_flow(value):
            return cls(value)
        raise ValueError(
            "Unrecognized RBM input; expected a manifest, legacy rule, or legacy flow"
        )

    @classmethod
    def from_rule(
        cls,
        rule: Rule,
        options: Optional[Dict[str, Any]] = None,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        exported_from: Optional[str] = None,
    ) -> RbmManifest:
        """Build a canonical v2 manifest for a dependency-free draft rule."""
        resolved_options = dict(options or {})
        name = name if name is not None else resolved_options.get("name")
        description = (
            description
            if description is not None
            else resolved_options.get("description")
        )
        exported_from = (
            exported_from
            if exported_from is not None
            else resolved_options.get("exported_from")
        )

        if bool(getattr(rule, "published", False)):
            raise ValueError(
                "Published rules require canonical version snapshots; "
                "use RbmManifest.export_rule() with a workspace client"
            )

        context_id = (
            getattr(rule, "entity_id", None)
            or getattr(rule, "entityId", None)
            or getattr(rule, "entity_export_id", None)
            or getattr(rule, "entityExportId", None)
        )
        context_version = getattr(rule, "context_version", None) or getattr(
            rule, "contextVersion", None
        )
        if context_id or context_version:
            raise ValueError(
                "Context-bound rules require server export; "
                "use RbmManifest.export_rule() with a workspace client"
            )

        raw = rule.to_dict()
        references = _dependency_references(raw)
        if references:
            preview = ", ".join(references[:3])
            suffix = "" if len(references) <= 3 else ", ..."
            raise ValueError(
                "Rule contains unresolved vocabulary references "
                f"({preview}{suffix}); use RbmManifest.export_rule()"
            )

        data: Dict[str, Any] = {
            "slug": raw.get("slug") or getattr(rule, "slug", ""),
            "name": raw.get("name") or getattr(rule, "name", "Untitled Rule"),
            "description": raw.get("description"),
            "labels": _normalize_labels(raw.get("labels")),
            "requestSchema": deepcopy(raw.get("requestSchema") or []),
            "responseSchema": deepcopy(raw.get("responseSchema") or []),
            "sampleRequest": deepcopy(raw.get("sampleRequest") or {}),
            "sampleResponse": deepcopy(raw.get("sampleResponse") or {}),
            "testRequest": deepcopy(raw.get("testRequest") or {}),
            "conditions": deepcopy(raw.get("conditions") or []),
            "groups": deepcopy(raw.get("groups") or {}),
            "settings": deepcopy(raw.get("settings") or {}),
            "form": deepcopy(raw.get("form")),
            "no_conditions": len(raw.get("conditions") or []),
            "published": False,
            "publishedAt": None,
            "published_requestSchema": None,
            "published_responseSchema": None,
            "published_conditions": None,
            "published_groups": None,
            "entity_fields": None,
            "execution_mode_override": None,
            "context_version": None,
            "history": deepcopy(raw.get("history") or []),
            "testSuite": deepcopy(raw.get("testSuite") or []),
        }
        if raw.get("metadata") is not None:
            data["metadata"] = deepcopy(raw["metadata"])

        document: Dict[str, Any] = {
            "schema_version": RBM_SCHEMA_VERSION,
            "name": name or data["name"],
            "exported_at": _utc_now(),
            "contexts": [],
            "values": [],
            "rules": [
                {
                    "_exportId": "rule_000",
                    "stableId": _stable_rule_id(rule),
                    "data": data,
                    "entityExportId": None,
                    "valueExportIds": [],
                    "currentVersion": None,
                    "versions": [],
                }
            ],
            "flows": [],
        }
        manifest_description = (
            description if description is not None else data.get("description")
        )
        if manifest_description:
            document["description"] = manifest_description
        if exported_from:
            document["exported_from"] = exported_from
        return cls(document)

    @classmethod
    def export_rule(
        cls,
        client: Rulebricks,
        rule_or_id: Union[Rule, str],
        options: Optional[Dict[str, Any]] = None,
        *,
        manifest_name: Optional[str] = None,
        manifest_description: Optional[str] = None,
        request_options: Optional[RequestOptions] = None,
    ) -> RbmManifest:
        """Export a rule and its complete dependency closure through the server."""
        resolved_options = dict(options or {})
        rule_id = (
            getattr(rule_or_id, "id", None)
            if not isinstance(rule_or_id, str)
            else rule_or_id
        )
        if not isinstance(rule_id, str) or not rule_id:
            raise ValueError("rule_or_id must provide a non-empty rule ID")

        if manifest_name is None:
            manifest_name = resolved_options.get("manifest_name")
        if manifest_description is None:
            manifest_description = resolved_options.get("manifest_description")
        if request_options is None:
            request_options = resolved_options.get("request_options")

        request: Dict[str, Any] = {
            "root_type": "rule",
            "root_ids": [rule_id],
            "preview_only": False,
            "compress": False,
            "download": False,
        }
        if manifest_name is not None:
            request["manifest_name"] = manifest_name
        if manifest_description is not None:
            request["manifest_description"] = manifest_description
        response = _model_to_plain(
            client.assets.export_rbm(request=request, request_options=request_options)
        )
        if not isinstance(response, dict):
            raise ValueError("RBM export returned an invalid response")
        if response.get("success") is False:
            raise ValueError(str(response.get("error") or "RBM export failed"))
        manifest = response.get("manifest")
        if manifest is None:
            raise ValueError("RBM export response did not include a manifest")
        return cls.parse(manifest)

    @classmethod
    def import_to(
        cls,
        client: Rulebricks,
        source: Any,
        options: Optional[Dict[str, Any]] = None,
        *,
        conflict_strategy: Optional[str] = None,
        target_folder_name: Optional[str] = None,
        parent_folder_id: Optional[str] = None,
        clear_history: Optional[bool] = None,
        preview_only: Optional[bool] = None,
        request_options: Optional[RequestOptions] = None,
    ) -> Any:
        """Import any supported RBM transport through the generated client."""
        resolved_options = dict(options or {})
        conflict_strategy = (
            conflict_strategy
            if conflict_strategy is not None
            else resolved_options.get("conflict_strategy", "block")
        )
        if conflict_strategy not in {"block", "override"}:
            raise ValueError(
                "conflict_strategy must be 'block' or 'override'"
            )
        if target_folder_name is None:
            target_folder_name = resolved_options.get("target_folder_name")
        if parent_folder_id is None:
            parent_folder_id = resolved_options.get("parent_folder_id")
        if clear_history is None:
            clear_history = bool(resolved_options.get("clear_history", False))
        if preview_only is None:
            preview_only = bool(resolved_options.get("preview_only", False))
        if request_options is None:
            request_options = resolved_options.get("request_options")

        manifest = cls.parse(source).to_dict()
        envelope = {
            "manifest": manifest,
            "conflict_strategy": conflict_strategy,
            "clear_history": clear_history,
            "preview_only": preview_only,
        }
        if target_folder_name is not None:
            envelope["target_folder_name"] = target_folder_name
        if parent_folder_id is not None:
            envelope["parent_folder_id"] = parent_folder_id
        body = json.dumps(
            envelope,
            separators=(",", ":"),
            default=_json_default,
        ).encode("utf-8")
        request: Dict[str, Any] = {"request": body}
        if request_options is not None:
            request["request_options"] = request_options
        return client.assets.import_rbm(**request)

    def to_dict(self) -> Union[Dict[str, Any], List[Any]]:
        """Return a deep copy of the wrapped JSON document."""
        return deepcopy(self._document)

    def to_json(self, *, indent: Optional[int] = 2) -> str:
        """Serialize the wrapped document to JSON."""
        return json.dumps(self._document, indent=indent, default=_json_default)

    def save(self, path: Union[str, os.PathLike[str]]) -> str:
        """Write the wrapped document to a UTF-8 JSON file."""
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(self.to_json() + "\n", encoding="utf-8")
        return str(destination)

    def __repr__(self) -> str:
        if isinstance(self._document, dict):
            return f"<RbmManifest: {self._document.get('name', 'Unnamed')}>"
        return "<RbmManifest: compressed>"
