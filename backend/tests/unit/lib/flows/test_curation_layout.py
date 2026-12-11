"""Unit tests for Curation window layout schema, qualification, validation, matching, and pre-run checks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from src.lib.flows import curation_layout, execution_revisions, export_fields, profile_authoring, repin
from src.lib.flows.profile_projection import profile_projection_fields
from src.schemas.agent_execution_revision import AgentExecutionReceipt, AgentOutputContract
from src.schemas.flows import (
    CurationLayoutHideRule,
    CurationLayoutSource,
    FlowCurationLayout,
    FlowDefinition,
    FlowNodeData,
)
from src.schemas.generic_extraction_profile import (
    ArrayValueSchema,
    EnumValueSchema,
    GenericProfileContract,
    ObjectValueSchema,
    ProfileField,
    ScalarValueSchema,
)
from src.schemas.profile_validator_mapping import (
    ProfileMappingInput,
    ProfileMappingPolicy,
    ProfileValidatorMapping,
    ValidatorCapabilityRef,
)


def _sample_profile(
    *,
    choices: list[str] | None = None,
    with_validator_mapping: bool = False,
    with_nested: bool = False,
    extra_optional_field: bool = False,
) -> GenericProfileContract:
    fields: list[ProfileField] = [
        ProfileField(
            key="widget_names",
            display_name="Names used in paper",
            required=True,
            nullable=False,
            value_schema=ScalarValueSchema(kind="string"),
        ),
        ProfileField(
            key="source",
            display_name="Source",
            required=False,
            nullable=False,
            value_schema=ScalarValueSchema(kind="string"),
        ),
        ProfileField(
            key="associated_item",
            display_name="Associated item",
            required=True,
            nullable=True,
            value_schema=ScalarValueSchema(kind="string"),
        ),
        ProfileField(
            key="widget_type",
            display_name="Widget type",
            required=True,
            nullable=True,
            value_schema=EnumValueSchema(
                kind="enum",
                values=choices if choices is not None else ["Gear", "Gadget", "Sprocket or bolt", "Clamp"],
            ),
        ),
        ProfileField(
            key="count",
            display_name="Count",
            required=False,
            nullable=True,
            value_schema=ScalarValueSchema(kind="integer"),
        ),
        ProfileField(
            key="confirmed",
            display_name="Confirmed",
            required=False,
            nullable=True,
            value_schema=ScalarValueSchema(kind="boolean"),
        ),
        ProfileField(
            key="tags",
            display_name="Tags",
            required=False,
            nullable=True,
            value_schema=ArrayValueSchema(kind="array", items=ScalarValueSchema(kind="string")),
        ),
    ]
    if with_nested:
        fields.append(
            ProfileField(
                key="details",
                display_name="Details",
                required=False,
                nullable=True,
                value_schema=ObjectValueSchema(
                    kind="object",
                    fields=[
                        ProfileField(
                            key="code",
                            display_name="Code",
                            required=True,
                            nullable=False,
                            value_schema=ScalarValueSchema(kind="string"),
                        ),
                        ProfileField(
                            key="note",
                            display_name="Note",
                            required=False,
                            nullable=True,
                            value_schema=ScalarValueSchema(kind="string"),
                        ),
                    ],
                ),
            )
        )
        fields.append(
            ProfileField(
                key="items",
                display_name="Items",
                required=False,
                nullable=True,
                value_schema=ArrayValueSchema(
                    kind="array",
                    items=ObjectValueSchema(
                        kind="object",
                        fields=[
                            ProfileField(
                                key="symbol",
                                display_name="Symbol",
                                required=False,
                                nullable=True,
                                value_schema=ScalarValueSchema(kind="string"),
                            )
                        ],
                    ),
                ),
            )
        )
    if extra_optional_field:
        fields.append(
            ProfileField(
                key="curator_note",
                display_name="Curator note",
                required=False,
                nullable=True,
                value_schema=ScalarValueSchema(kind="string"),
            )
        )

    mappings: list[ProfileValidatorMapping] = []
    if with_validator_mapping:
        cap = ValidatorCapabilityRef(
            package_id="example.pkg",
            package_version="1.0.0",
            domain_pack_id="example.pack",
            domain_pack_version="1.0.0",
            binding_id="lookup_item",
        )
        policy = ProfileMappingPolicy(unresolved="requires_curator_review", blocks_readiness=True)
        mappings.append(
            ProfileValidatorMapping(
                mapping_id="check_associated",
                capability_ref=cap,
                capability_fingerprint="sha256:" + ("a" * 64),
                inputs={
                    "mention": ProfileMappingInput(source="field", field_path="attributes.associated_item"),
                    "const_arg": ProfileMappingInput(source="constant", value="default"),
                },
                outputs={"resolved_source": "attributes.source"},
                policy=policy,
            )
        )
        if with_nested:
            mappings.append(
                ProfileValidatorMapping(
                    mapping_id="check_nested_symbol",
                    capability_ref=cap,
                    capability_fingerprint="sha256:" + ("b" * 64),
                    inputs={
                        "symbol": ProfileMappingInput(source="field", field_path="attributes.items[].symbol"),
                    },
                    outputs={},
                    policy=policy,
                    mode="per_element",
                )
            )
    return GenericProfileContract.model_validate(
        {
            "name": "Widget Profile",
            "description": "Invented widget test profile",
            "semantic_class": "widget",
            "fields": [f.model_dump(mode="json") for f in fields],
            "validator_mappings": [m.model_dump(mode="json") for m in mappings],
        }
    )


def _custom_receipt(agent_key: str) -> dict:
    return AgentExecutionReceipt(
        agent_id=uuid4(),
        agent_key=agent_key,
        agent_revision_id=uuid4(),
        revision=1,
        fingerprint="sha256:" + ("1" * 64),
        output_contract=AgentOutputContract(
            output_state="structured_extraction",
            output_mode="profile_bound_generic",
            output_schema_key=None,
            generic_profile_ref={
                "profile_id": str(uuid4()),
                "profile_revision_id": str(uuid4()),
                "revision": 1,
                "fingerprint": "sha256:" + ("2" * 64),
            },
        ),
    ).model_dump(mode="json")


def _flow_definition(
    *,
    curation_layout_payload: dict | None = None,
    include_builtin: bool = False,
    extra_handoff_layout: dict | None = None,
    custom_after_handoff: bool = False,
) -> tuple[FlowDefinition, dict[str, dict]]:
    ca_key = f"ca_{uuid4().hex[:12]}"
    receipt = _custom_receipt(ca_key)
    rev_id = receipt["agent_revision_id"]
    nodes: list[dict] = [
        {
            "id": "task_input",
            "type": "task_input",
            "position": {"x": 0, "y": 0},
            "data": {
                "agent_id": "task_input",
                "agent_display_name": "Task Input",
                "task_instructions": "Extract widgets.",
                "output_key": "task_input",
            },
        },
        {
            "id": "node_custom",
            "type": "agent",
            "position": {"x": 100, "y": 0},
            "data": {
                "agent_id": ca_key,
                "agent_display_name": "Widget Extractor",
                "output_key": "widget_out",
                "agent_revision_id": rev_id,
                "execution_receipt": receipt,
            },
        },
    ]
    chain = ["task_input", "node_custom"]
    if include_builtin:
        nodes.append(
            {
                "id": "node_builtin",
                "type": "agent",
                "position": {"x": 200, "y": 0},
                "data": {
                    "agent_id": "gene_extractor",
                    "agent_display_name": "Built-in Extractor",
                    "output_key": "builtin_out",
                },
            }
        )
        chain.append("node_builtin")

    handoff_data: dict = {
        "agent_id": "curation_handoff",
        "agent_display_name": "Curation Handoff",
        "output_key": "handoff_out",
    }
    if curation_layout_payload is not None:
        handoff_data["curation_layout"] = curation_layout_payload
    nodes.append(
        {
            "id": "node_handoff",
            "type": "agent",
            "position": {"x": 300, "y": 0},
            "data": handoff_data,
        }
    )
    chain.append("node_handoff")

    entries: dict[str, dict] = {
        "node_custom": {
            "agent_id": ca_key,
            "execution_receipt": receipt,
            "produces_flow_artifacts": True,
        }
    }

    if custom_after_handoff:
        later_key = f"ca_{uuid4().hex[:12]}"
        later_receipt = _custom_receipt(later_key)
        nodes.append(
            {
                "id": "node_later",
                "type": "agent",
                "position": {"x": 400, "y": 0},
                "data": {
                    "agent_id": later_key,
                    "agent_display_name": "Later Extractor",
                    "output_key": "later_out",
                    "agent_revision_id": later_receipt["agent_revision_id"],
                    "execution_receipt": later_receipt,
                },
            }
        )
        chain.append("node_later")
        entries["node_later"] = {
            "agent_id": later_key,
            "execution_receipt": later_receipt,
            "produces_flow_artifacts": True,
        }

    if extra_handoff_layout is not None:
        nodes.append(
            {
                "id": "node_handoff_2",
                "type": "agent",
                "position": {"x": 450, "y": 0},
                "data": {
                    "agent_id": "curation_handoff",
                    "agent_display_name": "Second Curation Handoff",
                    "output_key": "handoff_out_2",
                    "curation_layout": extra_handoff_layout,
                },
            }
        )
        chain.append("node_handoff_2")

    edges = [
        {"id": f"e_{i}", "source": chain[i], "target": chain[i + 1]}
        for i in range(len(chain) - 1)
    ]
    definition = FlowDefinition.model_validate(
        {"version": "1.1", "entry_node_id": "task_input", "nodes": nodes, "edges": edges}
    )
    return definition, entries


class TestSchemaConstraints:
    def test_curation_layout_allowed_on_curation_handoff(self):
        data = FlowNodeData(
            agent_id="curation_handoff",
            agent_display_name="Curation Handoff",
            output_key="handoff_out",
            curation_layout=FlowCurationLayout(
                sources=[
                    CurationLayoutSource(
                        source_node_id="node_custom",
                        visible_fields=["object.attribute.widget_names"],
                        hide_rules=[
                            CurationLayoutHideRule(
                                field="object.attribute.widget_type",
                                values=["Gadget"],
                            )
                        ],
                    )
                ]
            ),
        )
        assert data.curation_layout is not None
        assert len(data.curation_layout.sources) == 1

    @pytest.mark.parametrize("agent_id", ["gene_extractor", "tsv_formatter", "task_input", "ca_abc123"])
    def test_curation_layout_rejected_on_non_handoff_nodes(self, agent_id: str):
        with pytest.raises(ValidationError, match="curation_layout is only supported on Curation Handoff"):
            FlowNodeData(
                agent_id=agent_id,
                agent_display_name="Other",
                output_key="other_out",
                curation_layout={"sources": []},
            )

    def test_curation_layout_forbids_unknown_fields(self):
        with pytest.raises(ValidationError):
            FlowCurationLayout.model_validate({"sources": [], "unexpected": True})

    def test_curation_layout_normalizes_padded_identifiers(self):
        layout = FlowCurationLayout.model_validate(
            {
                "sources": [
                    {
                        "source_node_id": "  node_custom  ",
                        "visible_fields": ["  object.attribute.widget_names  ", "  object.attribute.source\t"],
                        "hide_rules": [
                            {
                                "field": "  object.attribute.widget_type  ",
                                "values": ["  Gadget  "],
                            }
                        ],
                    }
                ]
            }
        )
        source = layout.sources[0]
        assert source.source_node_id == "node_custom"
        assert source.visible_fields == [
            "object.attribute.widget_names",
            "object.attribute.source",
        ]
        assert source.hide_rules[0].field == "object.attribute.widget_type"
        # Rule values preserve exact case/raw text for error messages while matching strips+casefolds
        assert source.hide_rules[0].values == ["  Gadget  "]


class TestQualificationLockingAndFingerprintInvariance:
    def test_qualification_table_and_locked_rules(self):
        contract = _sample_profile(with_validator_mapping=True, with_nested=True)
        exported = export_fields.profile_export_fields(
            profile_projection_fields(contract), contract=contract
        )
        by_ref = {field["ref"]: field for field in exported}

        # Top-level string & enum: column + rule eligible
        assert by_ref["object.attribute.widget_names"]["curation_column_eligible"] is True
        assert by_ref["object.attribute.widget_names"]["curation_rule_eligible"] is True
        assert by_ref["object.attribute.widget_names"]["curation_locked"] is True
        assert by_ref["object.attribute.widget_names"]["curation_lock_reason"] == "Required field"

        # Required + nullable enum: NOT locked (can be removed), column + rule eligible
        assert by_ref["object.attribute.widget_type"]["curation_column_eligible"] is True
        assert by_ref["object.attribute.widget_type"]["curation_rule_eligible"] is True
        assert by_ref["object.attribute.widget_type"]["curation_locked"] is False
        assert by_ref["object.attribute.widget_type"]["curation_lock_reason"] is None

        # Validator input (source == "field") and output both lock top-level columns
        assert by_ref["object.attribute.associated_item"]["curation_locked"] is True
        assert by_ref["object.attribute.associated_item"]["curation_lock_reason"] == "Used by a validator"
        assert by_ref["object.attribute.source"]["curation_locked"] is True
        assert by_ref["object.attribute.source"]["curation_lock_reason"] == "Used by a validator"

        # Top-level number, boolean, list, object: column eligible, rule ineligible
        for ref in (
            "object.attribute.count",
            "object.attribute.confirmed",
            "object.attribute.tags",
            "object.attribute.details",
            "object.attribute.items",
        ):
            assert by_ref[ref]["curation_column_eligible"] is True
            assert by_ref[ref]["curation_rule_eligible"] is False

        # Nested required non-nullable part locks containing top-level object column
        assert by_ref["object.attribute.details"]["curation_locked"] is True
        assert by_ref["object.attribute.details"]["curation_lock_reason"] == "Contains a required field"

        # Nested validator mapping locks containing top-level array column
        assert by_ref["object.attribute.items"]["curation_locked"] is True
        assert by_ref["object.attribute.items"]["curation_lock_reason"] == "Used by a validator"

        # Nested fields and rationale are neither column nor rule eligible
        for ref in (
            "object.attribute.details.code",
            "object.attribute.details.note",
            "object.attribute.items[].symbol",
            "object.payload.rationale",
        ):
            assert by_ref[ref]["curation_column_eligible"] is False
            assert by_ref[ref]["curation_rule_eligible"] is False
            assert by_ref[ref]["curation_locked"] is False

    def test_array_of_array_nullable_field_does_not_falsely_lock(self):
        contract = GenericProfileContract.model_validate(
            {
                "name": "Matrix Profile",
                "semantic_class": "matrix",
                "fields": [
                    {
                        "key": "matrix",
                        "display_name": "Matrix",
                        "required": True,
                        "nullable": True,
                        "value_schema": {
                            "kind": "array",
                            "items": {
                                "kind": "array",
                                "items": {"kind": "string"},
                            },
                        },
                    }
                ],
            }
        )
        exported = export_fields.profile_export_fields(
            profile_projection_fields(contract), contract=contract
        )
        by_ref = {field["ref"]: field for field in exported}
        assert by_ref["object.attribute.matrix"]["curation_column_eligible"] is True
        assert by_ref["object.attribute.matrix"]["curation_locked"] is False

    def test_catalog_fingerprint_is_invariant_with_curation_layout_metadata(self):
        contract = _sample_profile(with_validator_mapping=True, with_nested=True)
        projected = profile_projection_fields(contract)
        receipt = {"agent_revision_id": "rev-1", "fingerprint": "sha256:abc"}

        plain_fields = export_fields.profile_export_fields(projected)
        annotated_fields = export_fields.profile_export_fields(projected, contract=contract)

        plain_catalog = export_fields.source_catalog(plain_fields, receipt)
        annotated_catalog = export_fields.source_catalog(
            annotated_fields,
            receipt,
            curation_layout_supported=True,
        )

        assert plain_catalog["schema_fingerprint"] == annotated_catalog["schema_fingerprint"]
        assert (
            export_fields.catalog_fingerprint(plain_catalog["fields"], receipt)
            == export_fields.catalog_fingerprint(annotated_catalog["fields"], receipt)
        )


class TestMatchingTables:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("Gear", None),
            ("Gadget", "Gadget"),
            ("gadget", "Gadget"),
            ("  GADGET  ", "Gadget"),
            ("Sprocket or bolt", "Sprocket or bolt"),
            ("", None),
            ("   ", None),
            (None, None),
            (["Gadget"], None),
            ({"label": "Gadget"}, None),
            (42, None),
            (True, None),
        ],
    )
    def test_fixed_choice_matching_table(self, value, expected):
        matched = curation_layout.matches_hide_rule_value(
            value, ["Gadget", "Sprocket or bolt"]
        )
        assert matched == expected

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("Acme", "Acme"),
            (" acme", "Acme"),
            ("ACM", None),
            ("Acme Supply Depot", None),
        ],
    )
    def test_typed_text_matching_table_has_no_contains(self, value, expected):
        matched = curation_layout.matches_hide_rule_value(value, ["Acme"])
        assert matched == expected

    def test_display_value_prefers_resolution_display_text_and_workspace_fields(self):
        metadata = {
            "review_row_metadata": {
                "workspace_fields": [
                    {
                        "field_path": "attributes.widget_type",
                        "label": "Widget type",
                        "value": "raw_code",
                        "primary_label": "A different display name",
                        "identifier_text": "CODE:7",
                        "resolution": {"display_text": "Gadget"},
                    }
                ]
            },
            "summary_fields": [
                {
                    "field_path": "attributes.widget_type",
                    "label": "Widget type",
                    "value": "Gear",
                }
            ],
        }
        rule = CurationLayoutHideRule(field="object.attribute.widget_type", values=["Gadget"])
        matched = curation_layout.evaluate_hide_rules_for_candidate(metadata, [], [rule])
        assert matched == {"field_label": "Widget type", "value": "Gadget"}

    def test_display_value_falls_back_to_summary_fields_when_workspace_fields_absent(self):
        metadata = {
            "review_row_metadata": {},
            "summary_fields": [
                {
                    "field_path": "attributes.source",
                    "label": "Source",
                    "value": " acme ",
                }
            ],
        }
        rule = CurationLayoutHideRule(field="object.attribute.source", values=["Acme"])
        matched = curation_layout.evaluate_hide_rules_for_candidate(metadata, [], [rule])
        assert matched == {"field_label": "Source", "value": "Acme"}


class TestValidatorFindingsAndCatalogDiscovery:
    def _run_validation(
        self,
        monkeypatch,
        *,
        profile: GenericProfileContract,
        curation_layout_payload: dict | None,
        include_builtin: bool = False,
        extra_handoff_layout: dict | None = None,
        custom_after_handoff: bool = False,
    ):
        definition, entries = _flow_definition(
            curation_layout_payload=curation_layout_payload,
            include_builtin=include_builtin,
            extra_handoff_layout=extra_handoff_layout,
            custom_after_handoff=custom_after_handoff,
        )
        monkeypatch.setattr(
            profile_authoring,
            "resolve_receipt_profile",
            lambda db, receipt: SimpleNamespace(contract=profile),
        )
        monkeypatch.setattr(
            profile_authoring,
            "_is_system_extraction_agent",
            lambda agent_id: agent_id == "gene_extractor",
        )
        monkeypatch.setattr(
            profile_authoring,
            "packaged_export_fields",
            lambda agent_id, entry=None: [{"ref": "object.pack.gene.symbol", "label": "Symbol", "value_type": "string"}],
        )
        catalogs: dict[str, dict] = {}
        findings = profile_authoring.profile_projection_findings(
            db=Mock(),
            definition=definition,
            entries=entries,
            catalogs=catalogs,
        )
        return findings, catalogs, definition

    def test_valid_layout_and_unrelated_catalog_change_emit_no_findings(self, monkeypatch):
        layout = {
            "sources": [
                {
                    "source_node_id": "node_custom",
                    "visible_fields": [
                        "object.attribute.associated_item",
                        "object.attribute.widget_names",
                        "object.attribute.source",
                    ],
                    "hide_rules": [
                        {
                            "field": "object.attribute.widget_type",
                            "values": ["Gadget", "Sprocket or bolt"],
                        }
                    ],
                }
            ]
        }
        findings, catalogs, _ = self._run_validation(
            monkeypatch,
            profile=_sample_profile(),
            curation_layout_payload=layout,
            include_builtin=True,
        )
        assert findings == []
        # Both earlier custom and built-in domain extraction steps are supported in catalogs
        assert catalogs["node_custom"]["curation_layout_supported"] is True
        assert catalogs["node_builtin"]["curation_layout_supported"] is True

        # Unrelated catalog change (new optional field + new choice) produces zero findings
        updated_profile = _sample_profile(
            choices=["Gear", "Gadget", "Sprocket or bolt", "Clamp", "Spring"],
            extra_optional_field=True,
        )
        findings_after, _, _ = self._run_validation(
            monkeypatch,
            profile=updated_profile,
            curation_layout_payload=layout,
        )
        assert findings_after == []

    def test_visible_fields_null_with_hide_rules_is_valid(self, monkeypatch):
        layout = {
            "sources": [
                {
                    "source_node_id": "node_custom",
                    "visible_fields": None,
                    "hide_rules": [
                        {"field": "object.attribute.source", "values": ["Acme"]}
                    ],
                }
            ]
        }
        findings, _, _ = self._run_validation(
            monkeypatch, profile=_sample_profile(), curation_layout_payload=layout
        )
        assert findings == []

    def test_rejects_removed_choice_with_curator_friendly_message(self, monkeypatch):
        layout = {
            "sources": [
                {
                    "source_node_id": "node_custom",
                    "visible_fields": ["object.attribute.widget_names"],
                    "hide_rules": [
                        {"field": "object.attribute.widget_type", "values": ["Gadget"]}
                    ],
                }
            ]
        }
        findings, _, _ = self._run_validation(
            monkeypatch,
            profile=_sample_profile(choices=["Gear", "Clamp"]),
            curation_layout_payload=layout,
        )
        assert len(findings) == 1
        assert findings[0].code == "curation_layout_choice_unavailable"
        assert findings[0].path == "flow_definition.nodes.node_handoff.data.curation_layout"
        assert (
            findings[0].message
            == "The Curation window layout hides 'Gadget', but Widget type no longer offers that choice. "
            "Open the Curation Handoff step and update the layout."
        )

    def test_rejects_missing_field_in_visible_fields_and_rules(self, monkeypatch):
        layout = {
            "sources": [
                {
                    "source_node_id": "node_custom",
                    "visible_fields": [
                        "object.attribute.widget_names",
                        "object.attribute.vanished_col",
                    ],
                    "hide_rules": [
                        {"field": "object.attribute.vanished_rule", "values": ["X"]}
                    ],
                }
            ]
        }
        findings, _, _ = self._run_validation(
            monkeypatch, profile=_sample_profile(), curation_layout_payload=layout
        )
        assert [f.code for f in findings] == [
            "curation_layout_field_unavailable",
            "curation_layout_field_unavailable",
        ]

    def test_rejects_ineligible_rule_field_and_locked_field_removal(self, monkeypatch):
        layout = {
            "sources": [
                {
                    "source_node_id": "node_custom",
                    # Removes locked widget_names, associated_item, source, details, items
                    "visible_fields": ["object.attribute.widget_type"],
                    "hide_rules": [
                        {"field": "object.attribute.count", "values": ["5"]},
                        {"field": "object.attribute.tags", "values": ["alpha"]},
                    ],
                }
            ]
        }
        findings, _, _ = self._run_validation(
            monkeypatch,
            profile=_sample_profile(with_validator_mapping=True, with_nested=True),
            curation_layout_payload=layout,
        )
        codes = [f.code for f in findings]
        assert codes.count("curation_layout_locked_field_removed") == 5
        assert codes.count("curation_layout_rule_field_ineligible") == 2

    def test_rejects_unprofiled_source_later_source_multiple_handoffs_and_empty_inputs(self, monkeypatch):
        # Unprofiled free-form built-in extractor (pdf_extraction) is rejected using real agent discovery
        raw_unprofiled = {
            "version": "1.1",
            "entry_node_id": "task_input",
            "nodes": [
                {
                    "id": "task_input",
                    "type": "task_input",
                    "position": {"x": 0, "y": 0},
                    "data": {
                        "agent_id": "task_input",
                        "agent_display_name": "Task Input",
                        "task_instructions": "Extract.",
                        "output_key": "task_input",
                    },
                },
                {
                    "id": "node_pdf",
                    "type": "agent",
                    "position": {"x": 100, "y": 0},
                    "data": {
                        "agent_id": "pdf_extraction",
                        "agent_display_name": "General PDF Extraction",
                        "output_key": "pdf_out",
                    },
                },
                {
                    "id": "node_handoff",
                    "type": "agent",
                    "position": {"x": 200, "y": 0},
                    "data": {
                        "agent_id": "curation_handoff",
                        "agent_display_name": "Curation Handoff",
                        "output_key": "handoff_out",
                        "curation_layout": {
                            "sources": [
                                {"source_node_id": "node_pdf", "visible_fields": None, "hide_rules": []}
                            ]
                        },
                    },
                },
            ],
            "edges": [
                {"id": "e1", "source": "task_input", "target": "node_pdf"},
                {"id": "e2", "source": "node_pdf", "target": "node_handoff"},
            ],
        }
        findings_unprofiled = execution_revisions.flow_execution_revision_findings(
            Mock(), raw_unprofiled, user_id=1, active_group_ids=[]
        )
        assert any(f["code"] == "curation_layout_unsupported_source" for f in findings_unprofiled)

        # Built-in domain extractor IS supported (ALL-1481)
        findings_builtin, _, _ = self._run_validation(
            monkeypatch,
            profile=_sample_profile(),
            include_builtin=True,
            curation_layout_payload={
                "sources": [{"source_node_id": "node_builtin", "visible_fields": None, "hide_rules": []}]
            },
        )
        assert findings_builtin == []

        # Later step (after handoff) rejected
        findings_later, _, _ = self._run_validation(
            monkeypatch,
            profile=_sample_profile(),
            custom_after_handoff=True,
            curation_layout_payload={
                "sources": [{"source_node_id": "node_later", "visible_fields": None, "hide_rules": []}]
            },
        )
        assert [f.code for f in findings_later] == ["curation_layout_invalid_source"]

        # Multiple handoffs setting layout rejected
        valid_sources = {"sources": [{"source_node_id": "node_custom", "visible_fields": None, "hide_rules": []}]}
        findings_multi, _, _ = self._run_validation(
            monkeypatch,
            profile=_sample_profile(),
            curation_layout_payload=valid_sources,
            extra_handoff_layout=valid_sources,
        )
        assert [f.code for f in findings_multi] == [
            "curation_layout_multiple_handoffs",
            "curation_layout_multiple_handoffs",
        ]

        # Empty field names and empty rule values rejected
        findings_empty, _, _ = self._run_validation(
            monkeypatch,
            profile=_sample_profile(),
            curation_layout_payload={
                "sources": [
                    {
                        "source_node_id": "node_custom",
                        "visible_fields": ["object.attribute.widget_names", "   "],
                        "hide_rules": [
                            {"field": "", "values": ["Acme"]},
                            {"field": "object.attribute.source", "values": []},
                            {"field": "object.attribute.source", "values": ["  "]},
                        ],
                    }
                ]
            },
        )
        assert sorted(f.code for f in findings_empty) == [
            "curation_layout_empty_field",
            "curation_layout_empty_field",
            "curation_layout_empty_rule_value",
            "curation_layout_empty_rule_value",
        ]

    def test_unprofiled_source_and_saved_flows_curator_message(self, monkeypatch):
        from src.lib.benchmarks import saved_flows

        definition, _ = _flow_definition(
            curation_layout_payload={
                "sources": [{"source_node_id": "node_custom", "visible_fields": None, "hide_rules": []}]
            }
        )
        # Convert node_custom entry into unprofiled_generic
        unprofiled_receipt = AgentExecutionReceipt(
            agent_id=uuid4(),
            agent_key=definition.nodes[1].data.agent_id,
            agent_revision_id=uuid4(),
            revision=1,
            fingerprint="sha256:" + ("3" * 64),
            output_contract=AgentOutputContract(
                output_state="structured_extraction",
                output_mode="unprofiled_generic",
                output_schema_key=None,
                generic_profile_ref=None,
            ),
        ).model_dump(mode="json")
        entries = {
            "node_custom": {
                "agent_id": definition.nodes[1].data.agent_id,
                "execution_receipt": unprofiled_receipt,
                "produces_flow_artifacts": True,
            }
        }
        findings = profile_authoring.profile_projection_findings(
            db=Mock(),
            definition=definition,
            entries=entries,
            catalogs={},
        )
        assert [f.code for f in findings] == ["curation_layout_unsupported_source"]
        assert curation_layout.CURATION_LAYOUT_UNPROFILED_UNSUPPORTED_REASON in findings[0].message

        # Benchmark saved-flows message points at Curation Handoff, not file output steps
        msg = saved_flows.run_problem_for_code("curation_layout_choice_unavailable")
        assert "Curation Handoff" in msg
        assert "file output" not in msg.lower()


class TestRepinAndPreRunBlocking:
    def test_repin_move_layouts_preserves_valid_and_rejects_broken_curation_layout(self, monkeypatch):
        layout = {
            "sources": [
                {
                    "source_node_id": "node_custom",
                    "visible_fields": ["object.attribute.widget_names"],
                    "hide_rules": [
                        {"field": "object.attribute.widget_type", "values": ["Gadget"]}
                    ],
                }
            ]
        }
        definition, _ = _flow_definition(curation_layout_payload=layout)
        receipt = definition.nodes[1].data.execution_receipt.model_dump(mode="json")

        good_profile = _sample_profile()
        good_catalog = export_fields.source_catalog(
            export_fields.profile_export_fields(profile_projection_fields(good_profile), contract=good_profile),
            receipt,
            curation_layout_supported=True,
        )
        assert repin.move_layouts(definition, {"node_custom": good_catalog}, {"node_custom": receipt}) == []
        assert definition.nodes[2].data.curation_layout is not None

        broken_profile = _sample_profile(choices=["Gear"])
        broken_catalog = export_fields.source_catalog(
            export_fields.profile_export_fields(profile_projection_fields(broken_profile), contract=broken_profile),
            receipt,
            curation_layout_supported=True,
        )
        with pytest.raises(ValueError, match="no longer offers that choice"):
            repin.move_layouts(definition, {"node_custom": broken_catalog}, {"node_custom": receipt})

    def test_flow_execution_revision_findings_validates_builtin_only_flow_with_curation_layout(self):
        raw_flow = {
            "version": "1.1",
            "entry_node_id": "task_input",
            "nodes": [
                {
                    "id": "task_input",
                    "type": "task_input",
                    "position": {"x": 0, "y": 0},
                    "data": {
                        "agent_id": "task_input",
                        "agent_display_name": "Task Input",
                        "task_instructions": "Extract genes.",
                        "output_key": "task_input",
                    },
                },
                {
                    "id": "node_builtin",
                    "type": "agent",
                    "position": {"x": 100, "y": 0},
                    "data": {
                        "agent_id": "gene_extractor",
                        "agent_display_name": "Gene Extractor",
                        "output_key": "gene_out",
                    },
                },
                {
                    "id": "node_handoff",
                    "type": "agent",
                    "position": {"x": 200, "y": 0},
                    "data": {
                        "agent_id": "curation_handoff",
                        "agent_display_name": "Curation Handoff",
                        "output_key": "handoff_out",
                        "curation_layout": {
                            "sources": [
                                {
                                    "source_node_id": "node_builtin",
                                    "visible_fields": ["object.pack.gene_mention_evidence.gene_symbol"],
                                    "hide_rules": [],
                                }
                            ]
                        },
                    },
                },
            ],
            "edges": [
                {"id": "e1", "source": "task_input", "target": "node_builtin"},
                {"id": "e2", "source": "node_builtin", "target": "node_handoff"},
            ],
        }
        findings = execution_revisions.flow_execution_revision_findings(
            Mock(), raw_flow, user_id=1, active_group_ids=[]
        )
        assert findings == []

        # An invalid field ref on a built-in-only flow must still be caught pre-run
        raw_flow["nodes"][2]["data"]["curation_layout"]["sources"][0]["visible_fields"] = [
            "object.pack.gene_mention_evidence.nonexistent_field"
        ]
        bad_findings = execution_revisions.flow_execution_revision_findings(
            Mock(), raw_flow, user_id=1, active_group_ids=[]
        )
        assert any(f["code"] == "curation_layout_field_unavailable" for f in bad_findings)

    @pytest.mark.asyncio
    async def test_chat_and_batch_stop_before_extraction_on_stale_curation_layout(self, monkeypatch):
        from src.api import batch as batch_api
        from src.api import chat_execute_flow
        from src.schemas.batch import BatchCreateRequest, BatchDocumentInput
        from src.schemas.flows import ExecuteFlowRequest

        stale_finding = {
            "code": "curation_layout_choice_unavailable",
            "severity": "error",
            "path": "flow_definition.nodes.node_handoff.data.curation_layout",
            "message": "The Curation window layout hides 'Gadget', but Widget type no longer offers that choice.",
        }
        specialist_started = False

        def _fail_if_started(*args, **kwargs):
            nonlocal specialist_started
            specialist_started = True
            raise AssertionError("No specialist or batch worker should start on stale layout")

        fake_flow = SimpleNamespace(
            id=uuid4(),
            name="Widget Flow",
            user_id=7,
            flow_definition={"version": "1.1", "nodes": [], "edges": [], "entry_node_id": "task_input"},
        )
        fake_user_row = SimpleNamespace(id=7)

        # Chat pre-run check
        async def _fake_provision(_principal):
            return fake_user_row

        monkeypatch.setattr(chat_execute_flow, "provision_user_async", _fake_provision)
        monkeypatch.setattr(chat_execute_flow, "get_visible_flow", lambda db, fid, uid: fake_flow)
        monkeypatch.setattr(chat_execute_flow, "exclude_benchmark_document", lambda db, doc_id: None)
        monkeypatch.setattr(
            chat_execute_flow,
            "flow_execution_revision_findings",
            lambda db, definition, *, user_id, active_group_ids: [stale_finding],
        )
        monkeypatch.setattr(chat_execute_flow, "inaccessible_flow_agent_keys", _fail_if_started)

        with pytest.raises(HTTPException) as chat_exc:
            await chat_execute_flow.execute_flow_endpoint(
                request=ExecuteFlowRequest(flow_id=fake_flow.id, session_id="sess-1"),
                user={"sub": "curator-1", "cognito:groups": []},
                db=Mock(),
            )
        assert chat_exc.value.status_code == 422
        assert chat_exc.value.detail["findings"] == [stale_finding]
        assert specialist_started is False

        # Batch pre-run check
        db_mock = Mock()
        db_mock.query.return_value.filter.return_value.first.return_value = fake_flow
        monkeypatch.setattr(batch_api, "provision_user_async", _fake_provision)
        monkeypatch.setattr(
            batch_api,
            "flow_execution_revision_findings",
            lambda db, definition, *, user_id, active_group_ids: [stale_finding],
        )
        monkeypatch.setattr(batch_api, "start_batch_processing_thread", _fail_if_started)

        with pytest.raises(HTTPException) as batch_exc:
            await batch_api.create_batch(
                request=BatchCreateRequest(
                    flow_id=fake_flow.id,
                    documents=[BatchDocumentInput(document_id=uuid4(), selected_file_ids=[uuid4()])],
                ),
                user={"sub": "curator-1", "cognito:groups": []},
                db=db_mock,
            )
        assert batch_exc.value.status_code == 422
        assert batch_exc.value.detail["findings"] == [stale_finding]
        assert specialist_started is False


class TestBuiltInDomainPackLayouts:
    """ALL-1481: built-in pack qualification, deduplication, boolean choices, clones & scalar matching."""

    def test_all_seven_builtin_packs_qualify_without_locks_or_duplicate_columns(self):
        expected_supporting = {
            "disease_extractor": True,
            "allele_extractor": True,
            "phenotype_extractor": True,
            "gene_extractor": False,
            "gene_expression_extractor": False,
            "rgd_go_paper_curator": False,
            "gene_expression_topic_tag": False,
        }
        from src.lib.config.agent_loader import canonical_system_agent_key, list_agents

        seen_packs: set[str] = set()
        for agent in list_agents():
            key = canonical_system_agent_key(agent)
            pack = export_fields.packaged_domain_pack(key)
            if pack is None:
                continue
            spec = curation_layout.domain_pack_curation_layout_spec(pack)
            assert spec.columns, f"{key} should expose built-in columns"
            paths = [col.field_path for col in spec.columns]
            # Deduplicated by bare table column field_path (e.g. disease 4 subtypes -> 1 list)
            assert len(paths) == len(set(paths)), f"Duplicate paths in {key}: {paths}"
            # Rationale is never a table column
            assert "rationale" not in paths

            annotated = export_fields.packaged_export_fields(key)
            eligible = [f for f in annotated if f.get("curation_column_eligible")]
            assert len(eligible) == len(spec.columns)
            # Decision #3: no hard locks on built-in agents
            assert all(not f.get("curation_locked") for f in eligible)
            # Fingerprint stability: adding curation layout metadata never alters catalog_fingerprint
            plain = export_fields._pack_export_fields(pack)
            assert export_fields.catalog_fingerprint(annotated, None) == export_fields.catalog_fingerprint(plain, None)

            if key in expected_supporting:
                assert spec.has_supporting_rows is expected_supporting[key], key
            seen_packs.add(pack.metadata.pack_id)

        assert {
            "agr.alliance.disease",
            "agr.alliance.gene_expression",
            "agr.alliance.phenotype",
            "agr.alliance.allele",
            "agr.alliance.go",
            "gene",
            "agr.alliance.topic_entity_tag",
        }.issubset(seen_packs)

    def test_pack_specific_rules_gene_review_policy_phenotype_brackets_and_topic_boolean_labels(self):
        # Gene pack respects review_policy decision_groups=['identity'] and skips covered leaves & proposed_*
        gene_pack = export_fields.packaged_domain_pack("gene_extractor")
        gene_spec = curation_layout.domain_pack_curation_layout_spec(gene_pack)
        gene_paths = [c.field_path for c in gene_spec.columns]
        assert "gene_symbol" in gene_paths
        assert "primary_external_id" in gene_paths
        assert "resolution_state" not in gene_paths
        assert "proposed_gene_symbol" not in gene_paths
        assert "section" not in gene_paths  # outside decision_groups=['identity']
        assert gene_spec.has_supporting_rows is False

        # Phenotype pack: indexed path is column-eligible but NOT rule-eligible; negated boolean has Yes/No
        pheno_pack = export_fields.packaged_domain_pack("phenotype_extractor")
        pheno_spec = curation_layout.domain_pack_curation_layout_spec(pheno_pack)
        by_path = pheno_spec.column_by_path
        assert "phenotype_terms[0].curie" in by_path
        assert by_path["phenotype_terms[0].curie"].rule_eligible is False
        assert by_path["negated"].rule_eligible is True
        assert by_path["negated"].choices == ("Yes", "No")

        # Topic entity tag: negated boolean exposes value_labels choices and matches booleans cleanly
        topic_pack = export_fields.packaged_domain_pack("gene_expression_topic_tag")
        topic_spec = curation_layout.domain_pack_curation_layout_spec(topic_pack)
        neg_col = topic_spec.column_by_path["negated"]
        assert neg_col.rule_eligible is True
        assert neg_col.choices == ("Has data (Positive)", "No data (Negative)")
        matched_true = curation_layout.matches_hide_rule_value(
            True, ["No data (Negative)"], boolean_value_labels=neg_col.boolean_value_labels
        )
        assert matched_true == "No data (Negative)"
        assert (
            curation_layout.matches_hide_rule_value(
                False, ["No data (Negative)"], boolean_value_labels=neg_col.boolean_value_labels
            )
            is None
        )

    def test_scalar_identity_hide_rule_matches_coupled_label_or_id_and_ignores_unresolved_raw(self):
        rule_by_curie = [CurationLayoutHideRule(field="object.pack.DiseaseAnnotation.disease_annotation_object.curie", values=["DOID:14330"])]
        rule_by_label = [CurationLayoutHideRule(field="object.pack.DiseaseAnnotation.disease_annotation_object.curie", values=["parkinson's disease"])]
        paths = {"object.pack.DiseaseAnnotation.disease_annotation_object.curie": "disease_annotation_object.curie"}
        labels = {"object.pack.DiseaseAnnotation.disease_annotation_object.curie": "Disease term"}

        resolved_meta = {
            "review_row_metadata": {
                "workspace_fields": [
                    {
                        "field_path": "disease_annotation_object.curie",
                        "label": "Disease term",
                        "value": "DOID:14330",
                        "resolution": {
                            "display_text": "Parkinson's disease (DOID:14330)",
                            "values": [
                                {
                                    "resolution_state": "resolved",
                                    "value_path": "disease_annotation_object",
                                    "id_key": "curie",
                                    "label_key": "name",
                                    "stored_identity": {"curie": "DOID:14330", "name": "Parkinson's disease"},
                                }
                            ],
                        },
                    }
                ]
            }
        }
        assert curation_layout.evaluate_hide_rules_for_candidate(
            resolved_meta, (), rule_by_curie, field_paths_by_ref=paths, field_labels_by_ref=labels
        ) == {"field_label": "Disease term", "value": "DOID:14330"}
        assert curation_layout.evaluate_hide_rules_for_candidate(
            resolved_meta, (), rule_by_label, field_paths_by_ref=paths, field_labels_by_ref=labels
        ) == {"field_label": "Disease term", "value": "parkinson's disease"}

        # Separate validated_key (taxon) on object-root resolvable must NEVER cross-match gene_symbol or id
        gene_meta = {
            "review_row_metadata": {
                "workspace_fields": [
                    {
                        "field_path": "taxon",
                        "label": "Taxon",
                        "value": "NCBITaxon:6239",
                        "resolution": {
                            "display_text": "NCBITaxon:6239",
                            "values": [
                                {
                                    "resolution_state": "resolved",
                                    "value_path": "",
                                    "id_key": "primary_external_id",
                                    "label_key": "gene_symbol",
                                    "validated_keys": ["taxon"],
                                    "stored_identity": {
                                        "primary_external_id": "WB:WBGene00000898",
                                        "gene_symbol": "daf-2",
                                        "taxon": "NCBITaxon:6239",
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        }
        taxon_paths = {"object.pack.gene_mention_evidence.taxon": "taxon"}
        taxon_labels = {"object.pack.gene_mention_evidence.taxon": "Taxon"}
        assert (
            curation_layout.evaluate_hide_rules_for_candidate(
                gene_meta,
                (),
                [CurationLayoutHideRule(field="object.pack.gene_mention_evidence.taxon", values=["daf-2"])],
                field_paths_by_ref=taxon_paths,
                field_labels_by_ref=taxon_labels,
            )
            is None
        )
        assert curation_layout.evaluate_hide_rules_for_candidate(
            gene_meta,
            (),
            [CurationLayoutHideRule(field="object.pack.gene_mention_evidence.taxon", values=["NCBITaxon:6239"])],
            field_paths_by_ref=taxon_paths,
            field_labels_by_ref=taxon_labels,
        ) == {"field_label": "Taxon", "value": "NCBITaxon:6239"}

        # Pack-declared id_key/label_key pairs (e.g. allele_identifier/allele_label, eco_curie/code) match cleanly
        allele_meta = {
            "review_row_metadata": {
                "workspace_fields": [
                    {
                        "field_path": "allele_identifier",
                        "label": "Allele",
                        "value": "WB:WBVar001",
                        "resolution": {
                            "display_text": "e1370 (WB:WBVar001)",
                            "values": [
                                {
                                    "resolution_state": "resolved",
                                    "value_path": "",
                                    "id_key": "allele_identifier",
                                    "label_key": "allele_label",
                                    "stored_identity": {
                                        "allele_identifier": "WB:WBVar001",
                                        "allele_label": "e1370",
                                    },
                                }
                            ],
                        },
                    }
                ]
            }
        }
        assert curation_layout.evaluate_hide_rules_for_candidate(
            allele_meta,
            (),
            [CurationLayoutHideRule(field="object.pack.Allele.allele_identifier", values=["e1370"])],
            field_paths_by_ref={"object.pack.Allele.allele_identifier": "allele_identifier"},
            field_labels_by_ref={"object.pack.Allele.allele_identifier": "Allele"},
        ) == {"field_label": "Allele", "value": "e1370"}

        # Unresolved field must never falsely match raw unvalidated value
        unresolved_meta = {
            "review_row_metadata": {
                "workspace_fields": [
                    {
                        "field_path": "disease_annotation_object.curie",
                        "label": "Disease term",
                        "value": "DOID:14330",
                        "resolution": {
                            "display_text": "UNRESOLVED",
                            "values": [
                                {
                                    "resolution_state": "unresolved",
                                    "value_path": "disease_annotation_object",
                                    "id_key": "curie",
                                    "label_key": "name",
                                    "stored_identity": {"curie": "DOID:14330"},
                                }
                            ],
                        },
                    }
                ]
            }
        }
        assert (
            curation_layout.evaluate_hide_rules_for_candidate(
                unresolved_meta, (), rule_by_curie, field_paths_by_ref=paths, field_labels_by_ref=labels
            )
            is None
        )

    def test_custom_domain_clone_supports_curation_layout(self):
        from src.schemas.agent_execution_revision import DomainExtractionRef

        receipt = AgentExecutionReceipt(
            agent_id=uuid4(),
            agent_key="ca_custom_disease_clone",
            agent_revision_id=uuid4(),
            revision=1,
            fingerprint="sha256:" + ("7" * 64),
            output_contract=AgentOutputContract(
                output_state="structured_extraction",
                output_mode="domain",
                domain_extraction_ref=DomainExtractionRef(
                    package_id="agr.alliance",
                    agent_id="disease_extractor",
                    domain_pack_id="agr.alliance.disease",
                ),
            ),
        )
        definition = FlowDefinition.model_validate(
            {
                "version": "1.1",
                "entry_node_id": "task_input",
                "nodes": [
                    {
                        "id": "task_input",
                        "type": "task_input",
                        "position": {"x": 0, "y": 0},
                        "data": {
                            "agent_id": "task_input",
                            "agent_display_name": "Task Input",
                            "task_instructions": "Extract disease.",
                            "output_key": "task_input",
                        },
                    },
                    {
                        "id": "node_clone",
                        "type": "agent",
                        "position": {"x": 100, "y": 0},
                        "data": {
                            "agent_id": "ca_custom_disease_clone",
                            "agent_display_name": "MOD Disease Clone",
                            "output_key": "clone_out",
                        },
                    },
                    {
                        "id": "node_handoff",
                        "type": "agent",
                        "position": {"x": 200, "y": 0},
                        "data": {
                            "agent_id": "curation_handoff",
                            "agent_display_name": "Curation Handoff",
                            "output_key": "handoff_out",
                            "curation_layout": {
                                "sources": [
                                    {
                                        "source_node_id": "node_clone",
                                        "visible_fields": [
                                            "object.pack.DiseaseAnnotation.disease_annotation_object.curie"
                                        ],
                                        "hide_rules": [
                                            {
                                                "field": "object.pack.DiseaseAnnotation.disease_annotation_subject.subject_type",
                                                "values": ["agm"],
                                            }
                                        ],
                                    }
                                ]
                            },
                        },
                    },
                ],
                "edges": [
                    {"id": "e1", "source": "task_input", "target": "node_clone"},
                    {"id": "e2", "source": "node_clone", "target": "node_handoff"},
                ],
            }
        )
        entries = {
            "node_clone": {
                "execution_receipt": receipt.model_dump(mode="json"),
                "curation": {"domain_pack_id": "agr.alliance.disease"},
            }
        }
        catalogs: dict[str, dict] = {}
        findings = profile_authoring.profile_projection_findings(
            db=Mock(), definition=definition, entries=entries, catalogs=catalogs
        )
        assert findings == []
        assert catalogs["node_clone"]["curation_layout_supported"] is True
        assert catalogs["node_clone"]["curation_has_supporting_rows"] is True
