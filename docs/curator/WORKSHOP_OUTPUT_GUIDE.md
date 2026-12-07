# Ask Workshop about results and outputs

Use AI Chat in Agent Studio to explain an agent, review a saved flow, or prepare
changes. Ask in your own curation vocabulary. You do not need to know tool names
or internal field keys. Review each proposal: **Apply** updates the draft;
**Save** keeps it in your account. Neither action means the flow has run.

## Paper wording and checked values

Extraction records what the paper says and preserves supporting evidence.
Validators check supported identities against the relevant database or ontology.
A name or identifier printed in the paper is not automatically a confirmed match.
Species must be supported by the paper; your selected group does not establish it.

In CSV, TSV and chat, a resolved value normally appears as **label (ID)**. A value
the validator could not resolve appears as **UNRESOLVED**, or as its name followed
by **(unresolved)**. That mark comes from what was saved for that value, not from
the reviewer's doubts. One other mark exists: a saved word that is not one of a
field's allowed values appears as **Invalid value (word)**. Ask for paper wording in a
separate column if you need to compare it with the checked answer. The application
does not fill a missing checked value with a different field. All other values
appear exactly as they were saved.

## Why a record looks the way it does

Four optional columns hold the review's decision and the reasons that were saved
with each record. None of them is added unless you choose it.

- **Rationale**: why the extractor picked the item.
- **Review status**: "accepted", or "set aside" when the reviewer left the record
  for a person to check or did not accept it. The paper still finishes and its
  file is still written. Records that were set aside are in your file only when
  your output includes Review status; otherwise they are left out, and the run
  tells you how many were left out. You can always read them, with the
  reviewer's reason, from the run's set-aside records view. If a set-aside
  answer added another record, the batch row counts both records.
- **Review reason**: any explanation the reviewer, or you, recorded for the
  record, in plain words. Cleanly accepted records may leave this cell blank
  unless a caveat or applicability note was recorded. When a validator checked
  some of the record's values and a reason was recorded for a checked value, it
  is shown after the name of its column, for example "Gene: The figure legend
  names this gene." If something was decided again later, only the later reason
  is shown. For a record that was set aside, it shows the reason the reviewer
  gave for setting it aside. If the value in the file is one the reviewer
  accepted with a reason before setting the record aside, both reasons are
  shown: "Accepted earlier: ... | Set aside later: ..." (if the earlier
  acceptance had no reason, only the set-aside reason is shown). A value whose
  acceptance was withdrawn adds nothing; the cell is blank when no reason was
  recorded or when nothing on the record has been accepted or set aside.
- **Review uncertainty**: the fields the reviewer accepted but still had doubts
  about, each with the reviewer's explanation, for example
  "Organ: The table does not show which column this belongs to." An item in a
  list is named by its column and its position, for example "Evidence code 2",
  when the column has a name. It is blank when
  the reviewer had no doubt. Confirming the field in the curation
  workspace settles the doubt, and it no longer appears.

General PDF extraction results with no saved output structure offer no fields
in **Choose output fields** and never offer **Review status**, so records the
reviewer set aside are always left out of their files and shown only in the
run's set-aside records view. To include **Review status** and set-aside
records in exported files (or select review columns in **Choose output
fields**), save a custom output structure for the extractor in
[Agent Workshop](CUSTOM_OUTPUT_STRUCTURES.md), use that saved extractor
revision in your flow, and add **Review status** (and optionally **Review
reason** and **Review uncertainty**) in **Choose output fields**.

In Review & Curate, records that were set aside appear undecided. The paper cannot
be sent to the curation database until you decide them. If you defer or reject one
of them there, you cannot export that run's results again until you accept or remove
the record. Files you already have are not changed. The set-aside records view will
say a curator is deciding them.

Useful requests:

- “Show the paper's wording beside the resolved term and its validation result.”
- “Explain why this term is unresolved, using this run's evidence.”
- “Show the stored reason this item was selected.”
- “Add the review reason and the review uncertainty as the last two columns.”
- “Include the records the review set aside, with their review status and reason.”

These reasons are stored text, not new explanations written by the output agent,
and not proof that validation passed. Older results may not have a recorded
rationale. Review the evidence separately. A curator validation
override records your deliberate decision; it is not a fresh database confirmation.

## One cell or several columns

A list can remain in one readable CSV/TSV/chat cell, or its items can appear in
separate columns. JSON preserves the list and its structure.

- “Keep every phenotype term in one cell.”
- “Put the terms in columns named Term 1, Term 2, and so on.”
- “Name the first two columns First term and Second term.”

Named split columns represent positions in the list. Naming them “Maternal” and
“Paternal” would not make the application sort the biology into those categories.
A single value occupies one column; splitting does not break ordinary text at
commas. Separate parts of an answer, such as supplier name and stock number, can
also be selected as distinct fields.

All items must fit: if a result has more terms than the supplied names or the
server's column limit, the output reports an error rather than silently dropping
terms. Ask for additional names, numbered names, or the whole list in one cell.
Workshop checks the configuration before proposing it; the actual longest list
can only be checked once results exist.

## Layout and execution are separate choices

**Use selected fields** keeps a saved layout. **Let AI arrange the output** lets
instructions guide a supported layout. In either case, outputs use saved results,
not model-written substitutes for the data. Conditional columns such as “use the
resolved term, otherwise the paper wording” are not supported; use two columns.

For file outputs, direct structured export skips the formatter AI and copies the
selected saved values. Formatter prompts do not run in this mode. Choose AI output
when you need its supported instruction-guided arrangement. Selecting fields does
not by itself authorize switching modes, and changing an agent's default does not
change existing flow steps. Ask Workshop to explain the proposed choice.

An output branch attaches to its extraction source. Multiple branches can produce
different files. Records from different sources stay separate; they are not
automatically joined into combined gene–allele–phenotype rows.

## Check what validation is available

Ask “Which checks will actually run, and what remains unchecked?” An attached
validator is configuration, not an already successful result. Some declared checks
remain under development and do not run automatically. Downloadable output and
database-submission readiness are different things.

- Phenotype assertions can retain several ontology terms. Select the full term
  list, not just the primary display label. Term validation is active; subject
  and reference resolution remain under development.
- Disease subjects can be genes, alleles or affected genomic models. Their allowed
  relationships and subject checks differ. A model line is not interchangeable
  with a gene merely because both appear in the paper.
- Gene-expression extraction includes measured expression changes after a
  perturbation, but not rescue-only overexpression or marker-only cell labeling.
  Reagent context can be retained without reagent, specimen or allele validation.
- Custom structures collect the details you define. Only compatible, explicitly
  attached validators check those details; a custom structure is not automatically
  a submission format.

## Troubleshoot without losing your work

Give Workshop the affected paper, flow or Run ID and describe what you expected.
It can inspect saved results and available run evidence without repeating the
extraction. A shortened preview does not mean the full answer or evidence is lost.
If inspection is incomplete, the assistant should identify what remains unchecked,
not call the flow verified.

After an extractor's structure changes, an output step may need its fields
reconfirmed: open the output step, choose **Choose output fields**, review the
selection, and save. Not every error has this cause; inspect the reported error
first. **New chat** does not repair an incompatible saved layout.

Saved flows keep exact agent revisions. Updating an agent alone does not replace
the revision used by a flow. For an unavailable model or unsupported setting, ask
Workshop to inspect the saved revision and offer current supported options; review
the corresponding flow update too. Existing custom instructions should be preserved.

Tools can be loaded on demand, so a tool not listed in an initial view is not
necessarily unavailable. You do not need to manage tool-search groups. If a run
hits a server limit, ask for the specific limit and a supported next step. A cost
that is missing or shown as zero without pricing information is not proof of a
free run.
