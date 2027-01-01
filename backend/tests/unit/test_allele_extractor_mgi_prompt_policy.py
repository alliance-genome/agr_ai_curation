from pathlib import Path

import yaml

from src.lib.config.agent_sources import resolve_agent_config_sources


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _load_allele_extractor_mgi_group_rule() -> str:
    source = next(
        source
        for source in resolve_agent_config_sources(_repo_root() / "packages")
        if source.folder_name == "allele_extractor"
    )
    mgi_path = next(path for path in source.group_rule_files if path.stem == "mgi")
    data = yaml.safe_load(mgi_path.read_text(encoding="utf-8"))
    return str(data.get("content") or "")


def _load_allele_extractor_prompt() -> str:
    source = next(
        source
        for source in resolve_agent_config_sources(_repo_root() / "packages")
        if source.folder_name == "allele_extractor"
    )
    assert source.prompt_yaml is not None
    data = yaml.safe_load(source.prompt_yaml.read_text(encoding="utf-8"))
    return str(data.get("content") or "")


def test_allele_extractor_mgi_overlay_includes_lab_code_disambiguation_workflow():
    content = _load_allele_extractor_mgi_group_rule()

    assert "tm1.1Hko" in content
    assert "em1Cya" in content
    assert "em1Gpt" in content
    assert "Active allele" in content
    assert "paper-backed context that can help validation" in content
    assert "do not" in content
    # The metadata-framing cleanup reworded the ambiguity line off the impossible
    # `metadata.ambiguities[]` write (AlleleStageInput has no such param) onto the
    # builder-accurate "leave that field for the validator" framing; the curation
    # DECISION (uncertain same-gene candidates are not guessed) is preserved.
    assert "the validator rather than guessing" in content


def test_allele_extractor_prompt_declares_allele_domain_envelope_contract():
    content = _load_allele_extractor_prompt()

    # Builder-pattern contract: the agent stages observations and the backend
    # materializes the 4-object AllelePaperEvidenceAssociation graph.
    assert "Do not hand-author `curatable_objects[]`" in content
    assert "`AllelePaperEvidenceAssociation`" in content
    assert "`AlleleMention`" in content
    assert "`EvidenceQuote`" in content
    assert "stage_allele_observation" in content
    assert "finalize_allele_extraction" in content
    assert "BLOCKED write/export behavior" in content
    assert "AlleleExtractionResultEnvelope" in content


def test_allele_extractor_prompt_uses_validator_dispatch_for_unresolved_values():
    content = _load_allele_extractor_prompt()

    assert (
        "Active validator bindings declared by the allele domain pack are the "
        "authority for final normalized allele identity" in content
    )
    assert "the active allele validator owns final allele identity" in content
    assert "does not repair validator failures" in content
    assert "repair_mode" not in content
    assert "repair_notes" not in content


def test_allele_extractor_excludes_somatic_cre_excision_genotypes_and_splits_compound_strings():
    """KANBAN-2380 / ALL-2034: exclude somatic Cre-excision shorthands and split compound strings."""
    base_content = _load_allele_extractor_prompt()
    mgi_content = _load_allele_extractor_mgi_group_rule()

    # Project-agnostic base prompt: somatic excision exclusion (with fallback guard) + compound splitting.
    assert "Exclude somatic recombinase-excision genotypes" in base_content
    assert "NOT separate inherited alleles" in base_content
    assert "do NOT stage the somatic excision genotype shorthand or deletion phrase as an extra allele" in base_content
    assert "If the paper provides no separate notation for the underlying inherited allele, stage it once using the paper's own wording" in base_content
    assert "independently maintained germline-recombined derivative allele" in base_content
    assert 'geneA-Cre; reporter' in base_content
    assert 'compound "allele1/allele2"' in base_content
    assert 'single-allele zygosity notation like "f/f" or "+/-"' in base_content
    assert 'internal symbol slashes like "cre/ERT2"' in base_content
    assert 'repository substrain suffixes like "/J" intact' in base_content
    assert "never fuse two alleles into one `mention`" in base_content
    # Keep MGI-specific examples in group_rules/mgi.yaml, not the base prompt.
    for mgi_example in ("Adar1PKO", "Mettl14 Δhep", "deleting hepatic Ythdf2", "Cx3cr1-CreERT;YFP"):
        assert mgi_example not in base_content

    # MGI group rules: concrete mouse examples, fallback guard, and slash/zygosity protection.
    assert "Adar1PKO" in mgi_content
    assert "Adar1f/f; Elf5-Cre" in mgi_content
    assert "Mettl14 Δhep" in mgi_content
    assert "deleting hepatic Ythdf2" in mgi_content
    assert "NOT separate inherited alleles" in mgi_content
    assert "stage those inherited allele(s) separately and do NOT stage the somatic excision genotype shorthand or deletion phrase as an extra allele" in mgi_content
    assert "if the paper gives no separate notation for the underlying inherited allele, stage it once using the paper's wording" in mgi_content
    assert "heritable `tm1.1` null line" in mgi_content
    assert "Cx3cr1-CreERT;YFP" in mgi_content
    assert "stage `Cx3cr1-CreERT` AND `YFP` as two separate observations" in mgi_content
    assert "single-allele zygosity notation like `f/f`/`fl/fl`/`+/-`" in mgi_content
    assert "internal symbol slashes like `cre/ERT2` or `cre/Esr1*`" in mgi_content
    assert "repository substrain suffixes like `/J` intact" in mgi_content
    assert "never fuse two alleles into one `mention`" in mgi_content


def test_allele_extractor_pairs_methods_and_results_on_single_stage_call_and_excludes_genotyping_protocol_refs():
    """KANBAN-2383 / ALL-2037: multi-section pairing on one stage call & exclude genotyping-protocol refs."""
    base_content = _load_allele_extractor_prompt()

    assert "rather than forcing duplicate stage calls" in base_content
    assert "a sentence naming several alleles is still one stage call per allele" in base_content
    assert "record the Results/figure quote and the Methods source quote as separate `record_evidence` records" in base_content
    assert "attach both `evidence_record_ids` to that single staged allele observation" in base_content
    assert "routine PCR or genotyping-protocol citations" in base_content
    assert "do NOT attach unrelated genotyping-protocol references to allele evidence records" in base_content
    assert "One allele with two distinct retained quotes is two pairings, so it is two stage calls" not in base_content
    assert "When one allele needs two retained quotes, make two stage calls" not in base_content
