import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-31-v0.15.6',
  version: '0.15.6',
  date: 'December 31, 2026',
  title: 'Allele Curation Accuracy, Candidate Visibility, Revalidation, and Review Reliability',
  sections: [
    {
      heading: 'Curation Workspace & Exports',
      bullets: [
        'Flow and batch sessions now separate supporting validated reference rows out of the main review grid into Hidden records by default, avoiding duplicate rows and inflated validation counts.',
        'Revalidate record / Revalidate all records and Validation history now traverse owned linked references (such as AllelePaperEvidenceAssociation -> AlleleMention) so revalidation runs the underlying validator instead of silently returning 0 targets.',
        'Unresolved fields now surface persisted validator candidate matches (with symbols, IDs, scientific dispositions, and explanations) directly in grid tooltips, the Validation & Edit inspector, override dialogs, live typeahead pickers, and default allele CSV exports ("Candidate matches").',
        'Single remaining unresolved candidates are no longer mislabeled as "Several matches".',
      ],
    },
    {
      heading: 'Allele Extraction, Validation & Lookup Quality',
      bullets: [
        'Allele validation can now look up alleles linked to cited bibliography references (PMID, AGRKB, MGI, or DOI) as corroborating evidence and sees curated reference counts plus Alliance mutation descriptions when disambiguating candidates.',
        'Improved allele query normalization for Unicode hyphens, multiplication signs (5xFAD vs 5×FAD), Greek letters (μ/β/α/γ/δ), apostrophes, trailing attribution punctuation, angle-bracket exact symbols (for example Il22<tm1.1(icre)Stck>), exact official gene-symbol precedence (fixing Sst vs Lmx1a), and transgene attribution ranking.',
        'Clarified mouse allele prompt guidance to resolve explicit official allele symbols (including /J repository suffixes) without blocking on uncorroborated distributor-vs-creator differences, exclude somatic Cre-excision genotypes when the inherited allele is staged, and split compound genotype strings cleanly.',
      ],
    },
    {
      heading: 'Text Fidelity & Validation Review Reliability',
      bullets: [
        'Preserved attached superscript notation (such as Ptprc<a> and Esr1<tm1Ksk+/->) during text preparation while maintaining PDF evidence highlighting, stopped citation brackets and DOIs from splitting evidence spans mid-sentence, rendered per-fragment section labels across multi-section quotes, and preserved Supplementary Figure locators.',
        'Prevented Validation Review from retiring valid staged records when a targeted follow-up did not recommend retirement, added bounded loop limits to stop runaway token spikes, synchronized post-review evidence additions back to exported payloads, and clarified Flow Builder extraction custom-instruction boundaries.',
      ],
    },
  ],
};

export default entry;
