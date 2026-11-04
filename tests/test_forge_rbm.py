import json
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import httpx

import rulebricks
from rulebricks.forge import RbmManifest, Rule, Vocabulary
from rulebricks.types import (
    ExportManifestResponse,
    ExportManifestResponseManifest,
)


STABLE_ID = "00000000-0000-4000-8000-000000000001"


def make_rule() -> Rule:
    rule = Rule().set_name("Portable Rule").set_description("A local draft")
    rule.labels = [" Risk Team ", "risk-team", "ALPHA", "alpha", 42]
    rule.metadata = {"future": {"enabled": True}}
    rule.add_number_field("score", default=1)
    rule.add_boolean_response("approved")
    rule.when(score=rule.get_number_field("score").greater_than(10)).then(
        approved=True
    )
    return rule


def canonical_document() -> dict:
    return {
        "schema_version": 2,
        "name": "Canonical",
        "exported_at": "2026-09-06T00:00:00.000Z",
        "contexts": [],
        "values": [],
        "rules": [],
        "flows": [],
    }


def legacy_rule_document() -> dict:
    return {
        "id": "legacy-rule",
        "name": "Legacy",
        "slug": "legacy",
        "requestSchema": [],
        "responseSchema": [],
    }


def canonical_rule_wrapper() -> dict:
    return {
        "_exportId": "rule_000",
        "stableId": STABLE_ID,
        "data": {
            "slug": "canonical",
            "name": "Canonical",
            "conditions": [],
        },
        "entityExportId": None,
        "valueExportIds": [],
        "currentVersion": None,
        "versions": [],
    }


def test_from_rule_builds_explicit_v2_manifest_with_stable_uuid() -> None:
    rule = make_rule()
    before = deepcopy(rule.to_dict())

    assert rule.stable_id == rule.id
    assert before["stable_id"] == rule.id

    first = RbmManifest.from_rule(rule).to_dict()
    second = RbmManifest.from_rule(rule).to_dict()

    assert set(first) == {
        "schema_version",
        "name",
        "description",
        "exported_at",
        "contexts",
        "values",
        "rules",
        "flows",
    }
    assert first["schema_version"] == 2
    assert first["contexts"] == first["values"] == first["flows"] == []
    assert len(first["rules"]) == 1

    exported_rule = first["rules"][0]
    assert exported_rule["_exportId"] == "rule_000"
    assert uuid.UUID(exported_rule["stableId"])
    assert exported_rule["stableId"] == second["rules"][0]["stableId"]
    assert exported_rule["entityExportId"] is None
    assert exported_rule["valueExportIds"] == []
    assert exported_rule["currentVersion"] is None
    assert exported_rule["versions"] == []
    assert exported_rule["data"]["labels"] == ["riskteam", "alpha"]
    assert exported_rule["data"]["metadata"] == rule.metadata
    assert exported_rule["data"]["published"] is False
    assert rule.to_dict() == before


def test_rule_export_defaults_to_canonical_and_retains_legacy_option(
    tmp_path: Path,
) -> None:
    rule = make_rule()

    canonical_path = Path(rule.export(str(tmp_path)))
    legacy_path = Path(
        rule.export(str(tmp_path), format="legacy-rule-json")
    )

    assert canonical_path.name == "Portable_Rule-Generated.rbm"
    assert legacy_path.name == "Portable_Rule-Generated_1.rbm"
    assert json.loads(canonical_path.read_text())["schema_version"] == 2
    assert json.loads(legacy_path.read_text()) == rule.to_dict()


def test_canonical_v2_golden_fixture_round_trips_identically() -> None:
    fixture_path = Path(__file__).parent / "fixtures" / "rbm-v2-rule.json"
    fixture_json = fixture_path.read_text(encoding="utf-8")
    fixture_document = json.loads(fixture_json)

    serialized = RbmManifest.parse(fixture_path).to_json()

    assert RbmManifest.parse(serialized).to_dict() == fixture_document
    assert serialized + "\n" == fixture_json


def test_parse_preserves_unknown_fields_and_normalizes_metadata_aliases() -> None:
    source = {
        "schemaVersion": 3,
        "name": "Future manifest",
        "exportedAt": "2026-09-06T00:00:00.000Z",
        "entities": [],
        "values": [],
        "rules": [
            {
                **canonical_rule_wrapper(),
                "future_rule_field": {"nested": True},
            }
        ],
        "flows": [],
        "future_capability": {"enabled": True},
    }

    parsed = RbmManifest.parse(source).to_dict()

    assert parsed["schema_version"] == 3
    assert parsed["exported_at"] == source["exportedAt"]
    assert parsed["contexts"] == []
    assert parsed["future_capability"] == {"enabled": True}
    assert parsed["rules"][0]["future_rule_field"] == {"nested": True}
    assert "schemaVersion" not in parsed
    assert "entities" not in parsed
    assert source["schemaVersion"] == 3


def test_parse_accepts_json_bytes_paths_envelopes_legacy_and_compressed(
    tmp_path: Path,
) -> None:
    canonical = canonical_document()
    path = tmp_path / "manifest.rbm"
    path.write_text(json.dumps(canonical))

    for source in (
        canonical,
        json.dumps(canonical),
        json.dumps(canonical).encode(),
        path,
        {"success": True, "manifest": canonical},
    ):
        assert RbmManifest.parse(source).to_dict()["schema_version"] == 2

    legacy_rule = legacy_rule_document()
    legacy_flow = {
        "id": "legacy-flow",
        "name": "Legacy Flow",
        "graph": {"nodes": [], "edges": []},
    }
    assert RbmManifest.parse(legacy_rule).to_dict() == legacy_rule
    assert RbmManifest.parse(legacy_flow).to_dict() == legacy_flow

    compressed = ["compressed", {"dictionary": ["payload"]}]
    assert RbmManifest.parse(compressed).to_dict() == compressed


def test_local_export_rejects_unresolved_dependencies() -> None:
    structured_rule = make_rule()
    structured_rule.metadata = {
        "nested": {
            "$rb": "globalValue",
            "id": "workspace-value-id",
            "name": "Approval",
        }
    }
    with pytest.raises(ValueError, match="unresolved vocabulary"):
        RbmManifest.from_rule(structured_rule)

    function_rule = Rule.from_json(
        {
            "name": "Function rule",
            "slug": "function-rule",
            "requestSchema": [],
            "responseSchema": [
                {
                    "key": "formula",
                    "name": "Formula",
                    "type": "function",
                    "defaultValue": None,
                }
            ],
            "conditions": [
                {
                    "request": {},
                    "response": {
                        "formula": {"value": "return $PRICING.RATE"}
                    },
                }
            ],
        }
    )
    with pytest.raises(ValueError, match=r"token \$PRICING\.RATE"):
        RbmManifest.from_rule(function_rule)

    context_rule = Rule.from_json(
        {
            "name": "Bound",
            "requestSchema": [],
            "responseSchema": [],
            "entity_id": "workspace-context-id",
        }
    )
    with pytest.raises(ValueError, match="Context-bound"):
        RbmManifest.from_rule(context_rule)

    published_rule = make_rule()
    published_rule.published = True
    with pytest.raises(ValueError, match="canonical version snapshots"):
        RbmManifest.from_rule(published_rule)


def test_token_like_text_outside_function_cells_is_not_a_dependency() -> None:
    rule = make_rule()
    rule.description = "Metadata mentions $PRICING.RATE for documentation."
    rule.metadata = {"example": "return $PRICING.RATE"}
    rule.conditions[0]["response"]["approved"]["value"] = (
        "literal $PRICING.RATE"
    )

    manifest = RbmManifest.from_rule(rule).to_dict()

    assert manifest["rules"][0]["data"]["metadata"] == rule.metadata
    assert manifest["rules"][0]["data"]["description"] == rule.description


def test_structured_value_reference_in_any_rule_field_is_rejected() -> None:
    rule = make_rule()
    rule.sample_response = {
        "value": {
        "$rb": "globalValue",
        "id": "workspace-value-id",
        "name": "Approval",
        }
    }

    with pytest.raises(ValueError, match="unresolved vocabulary"):
        RbmManifest.from_rule(rule)


def test_server_export_uses_generated_client_without_download_or_compression() -> None:
    assets = SimpleNamespace(export_rbm=MagicMock())
    client = SimpleNamespace(assets=assets)
    assets.export_rbm.return_value = {
        "success": True,
        "manifest": canonical_document(),
    }

    result = RbmManifest.export_rule(
        client,
        "rule-id",
        manifest_name="Portable rule",
    )

    assert result.to_dict()["name"] == "Canonical"
    assets.export_rbm.assert_called_once_with(
        request={
            "root_type": "rule",
            "root_ids": ["rule-id"],
            "preview_only": False,
            "compress": False,
            "download": False,
            "manifest_name": "Portable rule",
        },
        request_options=None,
    )


def test_server_export_parses_actual_generated_response_without_null_defaults() -> None:
    generated_manifest = ExportManifestResponseManifest(
        schema_version=2,
        name="Generated model",
        exported_at=datetime(2026, 9, 6, tzinfo=timezone.utc),
        contexts=[],
        values=[],
        rules=[],
        flows=[],
    )
    generated_response = ExportManifestResponse(
        success=True,
        manifest=generated_manifest,
    )
    assets = SimpleNamespace(export_rbm=MagicMock(return_value=generated_response))
    client = SimpleNamespace(assets=assets)

    exported = RbmManifest.export_rule(client, "rule-id").to_dict()

    assert exported["name"] == "Generated model"
    assert exported["exported_at"] == "2026-09-06T00:00:00Z"
    assert "description" not in exported
    assert "exported_from" not in exported


def test_server_export_uses_real_generated_transport() -> None:
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"success": True, "manifest": canonical_document()})

    with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
        client = rulebricks.Rulebricks(api_key="test-key", httpx_client=transport)
        result = RbmManifest.export_rule(client, "rule-id", manifest_name="Portable rule")

    assert result.to_dict()["name"] == "Canonical"
    assert len(requests) == 1
    assert requests[0].url.path == "/api/v1/admin/export"
    assert json.loads(requests[0].content) == {
        "root_type": "rule",
        "root_ids": ["rule-id"],
        "preview_only": False,
        "compress": False,
        "download": False,
        "manifest_name": "Portable rule",
    }


def test_import_rejects_unsupported_policy_before_sending() -> None:
    assets = SimpleNamespace(import_rbm=MagicMock())
    with pytest.raises(ValueError, match="'block' or 'override'"):
        RbmManifest.import_to(SimpleNamespace(assets=assets), canonical_document(), conflict_strategy="preserve")
    assets.import_rbm.assert_not_called()


@pytest.mark.parametrize("shared_rows", [False, True])
def test_versioned_exports_preserve_absent_drafts_and_tests(shared_rows) -> None:
    document = canonical_document()
    document["schema_version"] = 3
    rule = canonical_rule_wrapper()
    rule["data"] = {"slug": "risk", "name": "Risk", "published": True}
    if shared_rows:
        rule["data"]["conditions_from_version"] = 1
    rule["currentVersion"] = 1
    rule["versions"] = [{"version": 1, "rows": [{"id": "row-1"}], "content": {}}]
    document["rules"] = [rule]
    document["flows"] = [{
        "_exportId": "flow_000",
        "stableId": "00000000-0000-4000-8000-000000000002",
        "originRuleExportId": "rule_000",
        "data": {"slug": "risk-flow", "name": "Risk Flow", "published": True},
        "currentVersion": 1,
        "versions": [{"version": 1, "content": {"published_graph": {"nodes": [], "edges": []}}}],
    }]

    parsed = RbmManifest.parse(document).to_dict()
    assert "conditions" not in parsed["rules"][0]["data"]
    assert "no_conditions" not in parsed["rules"][0]["data"]
    assert parsed["rules"][0]["versions"][0]["rows"] == [{"id": "row-1"}]
    for key in ("graph", "published_graph", "testSuite"):
        assert key not in parsed["flows"][0]["data"]

    document["rules"][0]["data"]["conditions"] = []
    document["flows"][0]["data"].update(graph={"nodes": [], "edges": []}, testSuite=[])
    explicit = RbmManifest.parse(document).to_dict()
    assert explicit["rules"][0]["data"]["conditions"] == []
    assert explicit["flows"][0]["data"]["graph"] == {"nodes": [], "edges": []}
    assert explicit["flows"][0]["data"]["testSuite"] == []


@pytest.mark.parametrize(
    "source",
    [
        canonical_document(),
        legacy_rule_document(),
        ["compress-json", {"payload": True}],
        {"success": True, "manifest": canonical_document()},
    ],
)
def test_import_to_sends_required_json_byte_envelope(source) -> None:
    assets = SimpleNamespace(import_rbm=MagicMock(return_value="imported"))
    client = SimpleNamespace(assets=assets)

    result = RbmManifest.import_to(
        client,
        source,
        conflict_strategy="override",
        target_folder_name="Imported",
        parent_folder_id="parent-id",
        clear_history=True,
        preview_only=True,
    )

    assert result == "imported"
    request = assets.import_rbm.call_args.kwargs
    assert set(request) == {"request"}
    assert isinstance(request["request"], bytes)
    envelope = json.loads(request["request"])
    assert envelope == {
        "manifest": RbmManifest.parse(source).to_dict(),
        "conflict_strategy": "override",
        "target_folder_name": "Imported",
        "parent_folder_id": "parent-id",
        "clear_history": True,
        "preview_only": True,
    }


def test_import_to_default_options_omit_unspecified_folder_fields() -> None:
    assets = SimpleNamespace(import_rbm=MagicMock(return_value="imported"))
    client = SimpleNamespace(assets=assets)

    RbmManifest.import_to(client, legacy_rule_document())

    envelope = json.loads(assets.import_rbm.call_args.kwargs["request"])
    assert envelope == {
        "manifest": legacy_rule_document(),
        "conflict_strategy": "block",
        "clear_history": False,
        "preview_only": False,
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("contexts", {}),
        ("values", "not-a-list"),
        ("rules", None),
        ("flows", {"flow": "invalid"}),
    ],
)
def test_parse_rejects_wrong_canonical_collection_types(field, value) -> None:
    document = canonical_document()
    document[field] = value

    with pytest.raises(ValueError, match=rf"\$\.{field}"):
        RbmManifest.parse(document)


@pytest.mark.parametrize("missing", ["name", "exported_at"])
def test_parse_rejects_missing_required_manifest_metadata(missing) -> None:
    document = canonical_document()
    document.pop(missing)

    with pytest.raises(ValueError, match=missing):
        RbmManifest.parse(document)


@pytest.mark.parametrize(
    ("collection", "asset", "path"),
    [
        ("contexts", {}, r"contexts\[0\]\._exportId"),
        (
            "values",
            {
                "_exportId": "value_000",
                "stableId": STABLE_ID,
                "data": {"name": "Rate", "type": "number"},
            },
            r"values\[0\]\.data\.value",
        ),
        (
            "rules",
            {
                "_exportId": "rule_000",
                "stableId": STABLE_ID,
                "data": {"slug": "missing-name"},
            },
            r"rules\[0\]\.data\.name",
        ),
        (
            "flows",
            {
                "_exportId": "flow_000",
                "stableId": STABLE_ID,
                "data": {"slug": "flow", "name": "Flow"},
            },
            r"flows\[0\]\.originRuleExportId",
        ),
    ],
)
def test_parse_rejects_malformed_nested_canonical_assets(
    collection,
    asset,
    path,
) -> None:
    document = canonical_document()
    document[collection] = [asset]

    with pytest.raises(ValueError, match=path):
        RbmManifest.parse(document)


@pytest.mark.parametrize(
    "updates",
    [
        {"schemaVersion": 3},
        {"version": 1},
        {"exportedAt": "2027-01-01T00:00:00.000Z"},
        {"entities": [{"different": True}]},
    ],
)
def test_parse_rejects_conflicting_top_level_aliases(updates) -> None:
    document = canonical_document()
    document.update(updates)

    with pytest.raises(ValueError, match="Conflicting aliases"):
        RbmManifest.parse(document)


def test_parse_rejects_conflicting_nested_asset_aliases() -> None:
    rule = canonical_rule_wrapper()
    rule["exportId"] = "different-rule"
    document = canonical_document()
    document["rules"] = [rule]

    with pytest.raises(ValueError, match="Conflicting aliases.*_exportId"):
        RbmManifest.parse(document)


def test_vocabulary_set_only_sends_user_groups_when_explicit() -> None:
    update = MagicMock()
    Vocabulary.configure(SimpleNamespace(values=SimpleNamespace(update=update)))

    Vocabulary.set({"rate": 0.2}, user_groups=[])

    update.assert_called_once_with(values={"rate": 0.2}, user_groups=[])


def test_rbm_exports_are_visible_from_forge_and_package_root() -> None:
    from rulebricks import RbmManifest as RootRbmManifest
    from rulebricks import forge

    assert RootRbmManifest is RbmManifest
    assert forge.RbmManifest is RbmManifest
    assert "RbmManifest" in rulebricks.__all__
