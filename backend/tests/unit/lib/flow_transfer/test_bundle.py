from copy import deepcopy
from uuid import UUID

import pytest

from src.lib.flow_transfer.bundle import (BundleTooLarge, InvalidBundle, bundle_sha256,
                                          check_bundle)

from src.schemas.agent_execution_revision import AgentExecutionSnapshot

from .support import PROFILE_CONTRACT, make_bundle, snapshot_data


def test_a_valid_bundle_is_exactly_its_closure():
    raw = make_bundle()
    checked = check_bundle(raw)
    revision_id = checked.bundle.agents[0].revisions[0].source_revision_id
    assert checked.pins == {"node_0": (checked.bundle.agents[0].source_agent_id, revision_id)}
    assert set(checked.snapshots) == {revision_id}
    assert checked.receipts["node_0"]["agent_revision_id"] == str(revision_id)
    assert checked.sha256 == bundle_sha256(raw)


def test_a_bundle_with_an_output_structure_carries_exactly_that_revision():
    checked = check_bundle(make_bundle(with_profile=True))
    assert len(checked.bundle.profiles) == 1


def test_profile_mapping_requires_exact_custom_revision_and_packaged_binding_needs_no_copy():
    [validator] = make_bundle()["agents"]
    [revision] = validator["revisions"]
    saved = AgentExecutionSnapshot.model_validate(snapshot_data(output_contract={
        "output_state": "structured_extraction", "output_mode": "domain", "output_schema_key": "ValidatorResult"}))
    revision.update(snapshot=saved.model_dump(mode="json"), fingerprint=saved.fingerprint())
    ref = {"binding_id": "lookup--custom--review", "package_id": "example", "package_version": "1",
           "domain_pack_id": "example", "domain_pack_version": "1"}
    mapping = {"mapping_id": "check", "capability_ref": ref, "capability_fingerprint": "sha256:" + "a" * 64,
               "inputs": {}, "outputs": {}, "policy": {"unresolved": "error", "blocks_readiness": True}}
    contract = {**PROFILE_CONTRACT, "validator_mappings": [mapping]}
    assert not check_bundle(make_bundle(with_profile=True, profile_contract=contract)).validators
    ref["binding_id"] += f"--custom--{revision['source_revision_id']}"
    raw = make_bundle(with_profile=True, profile_contract=contract)
    with pytest.raises(InvalidBundle, match="validator revision"):
        check_bundle(raw)
    raw["agents"].append(validator)
    checked = check_bundle(raw)
    assert list(checked.validators) == [UUID(revision["source_revision_id"])]
    assert set(checked.pins) == {"node_0"}
    revision.update(snapshot=snapshot_data(), fingerprint=AgentExecutionSnapshot.model_validate(snapshot_data()).fingerprint())
    with pytest.raises(InvalidBundle, match="validator revision"):
        check_bundle(raw)


def test_a_flow_of_only_standard_agents_is_a_valid_bundle():
    raw = make_bundle(with_agent=False)
    raw["flow"]["definition"]["nodes"].append({
        "id": "node_s", "type": "agent", "position": {"x": 1, "y": 1},
        "data": {"agent_id": "pdf_extraction", "agent_display_name": "PDF", "output_key": "pdf"}})
    raw["flow"]["definition"]["edges"].append({"id": "e_s", "source": "task", "target": "node_s"})
    checked = check_bundle(raw)
    assert checked.pins == {} and checked.bundle.agents == [] and checked.bundle.profiles == []


def test_the_hash_does_not_depend_on_key_order():
    raw = make_bundle()
    reordered = dict(reversed(list(deepcopy(raw).items())))
    assert bundle_sha256(raw) == bundle_sha256(reordered)


def _mutated(change):
    raw = make_bundle(with_profile=True)
    change(raw)
    return raw


@pytest.mark.parametrize("change", [
    lambda raw: raw.update(format_version=2),
    lambda raw: raw.update(unexpected=True),
    lambda raw: raw["agents"][0]["revisions"][0]["snapshot"].update(instructions="Changed"),
    lambda raw: raw["agents"][0]["revisions"].append(deepcopy(raw["agents"][0]["revisions"][0]) | {
        "source_revision_id": "00000000-0000-4000-8000-000000000001", "revision": 9}),
    lambda raw: raw["agents"].clear(),
    lambda raw: raw["profiles"].clear(),
    lambda raw: raw["profiles"][0]["revisions"][0]["contract"].update(name="Other"),
    lambda raw: raw["flow"]["definition"]["nodes"][1]["data"].pop("execution_receipt"),
    lambda raw: raw["flow"]["definition"]["nodes"][1]["data"]["execution_receipt"].update(revision=4),
    lambda raw: raw["flow"]["definition"].update(nodes=[]),
], ids=["format", "extra-key", "tampered-snapshot", "extra-revision", "missing-agent",
        "missing-profile", "tampered-profile", "unpinned-step", "receipt-mismatch", "no-nodes"])
def test_anything_but_the_exact_closure_is_refused(change):
    with pytest.raises(InvalidBundle):
        check_bundle(_mutated(change))


def test_an_oversized_bundle_is_refused(monkeypatch):
    monkeypatch.setenv("FLOW_TRANSFER_BUNDLE_MAX_BYTES", "100")
    with pytest.raises(BundleTooLarge):
        check_bundle(make_bundle())



def _second_agent(raw):
    raw["agents"].append(deepcopy(raw["agents"][0]))


def _second_agent_revision(raw):
    raw["agents"][0]["revisions"].append(deepcopy(raw["agents"][0]["revisions"][0]))


def _second_output_structure_revision(raw):
    raw["profiles"][0]["revisions"].append(deepcopy(raw["profiles"][0]["revisions"][0]))


@pytest.mark.parametrize("key,change,later_check", [
    ("FLOW_TRANSFER_MAX_AGENTS", _second_agent, "duplicate agent"),
    ("FLOW_TRANSFER_MAX_REVISIONS_PER_AGENT", _second_agent_revision, "duplicate revision"),
    ("FLOW_TRANSFER_MAX_OUTPUT_STRUCTURE_REVISIONS", _second_output_structure_revision,
     "duplicate profile revision"),
], ids=["agents", "revisions-per-agent", "output-structure-revisions"])
def test_count_bounds_follow_their_env_settings(monkeypatch, key, change, later_check):
    """Within the default bound the second item reaches the closure checks; with the
    bound set to one, the bundle model itself refuses it."""
    raw = _mutated(change)
    with pytest.raises(InvalidBundle) as within:
        check_bundle(raw)
    assert str(within.value) == later_check
    monkeypatch.setenv(key, "1")
    with pytest.raises(InvalidBundle) as over:
        check_bundle(raw)
    assert str(over.value) == "schema"
    check_bundle(make_bundle(with_profile=True))  # one of each stays inside a bound of one
