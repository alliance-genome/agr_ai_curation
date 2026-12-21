# Getting started with AI Curation

Open [AI Curation](https://ai-curation.alliancegenome.org) and sign in with your account. If you are testing a development deployment, use the address provided by the development team. Available features and agents depend on the deployed version and your access.

## Open a paper and ask a question

1. Open **Documents** from the top navigation and upload your PDF.
2. Wait for document processing to finish, then open the paper in the chat workspace.
3. Ask a specific question, such as “Which Drosophila stocks were used in this study, and where did the authors obtain them?”
4. Review the answer and supporting passages in the paper.

An uploaded file may still be processing. Check its status before starting an extraction; uploading the same paper again does not fix an unfinished processing job.

## Work with supplemental files

Papers in your **Library** can include supplemental files alongside the main paper — either imported from your configured literature source or uploaded directly from your computer.

### Choose supplements when importing a paper

1. Open **Documents → Add Literature**, enter your identifiers under **Identifiers**, and click **Resolve**.
2. On a resolved paper, click **Choose supplements** to see its files (showing file sizes when ABC reports them). The main paper is always included; tick any supplemental files you want to import with it.
   - Supplements already converted by your configured literature source are ready to add right away.
   - Multi-sheet spreadsheets are checked sheet by sheet: if at least one worksheet passes while others are skipped, the workbook stays selectable as one file and displays an omitted-sheets warning naming the skipped sheets and reasons in Add Literature, Library Files, Document Viewer, and upload confirmation.
   - When an import can request conversion, you may also tick unconverted supplements. The import asks your literature source to convert them in the background while the main paper becomes usable right away. Each chosen supplement becomes readable on its own as soon as it finishes converting instead of waiting for every other supplement to finish first; if a supplement fails or times out, the main paper and any supplements that already finished stay ready, and **PDF Jobs** explains why the remaining file was not added.
   - While any chosen or uploaded supplements are still converting, paused, or being added, **Chat** (the **Reading** menu), **Curation Flows**, **Batch**, and **Prepare for Curation** / the review workspace warn you which files are not ready yet and have not been read.
   - Files that cannot be added (such as unsupported file types, large data files, or text that did not pass readability checks) explain why without a checkbox.
3. Click **Import with 1 supplement** (or **Import with {n} supplements**) to start the import. To import only the main paper, leave supplements unticked and click **Resolve and Import**.
4. Follow per-file progress in the **PDF Jobs** panel below. Each supplement reports whether it is waiting for the main paper, waiting to be added, waiting for conversion, being added, **Added**, or **Not added** with the reason. You can leave the page once the import starts.
   - If a background conversion wait pauses (for example, after your sign-in expires or the server restarts), **PDF Jobs** and the paper's **Files** section show **Paused — open AI Curation to continue**. Returning to any open AI Curation tab with an active sign-in automatically checks conversion status read-only and continues adding ready supplements without re-requesting conversion.
   - You can click **Cancel** on a paused wait to end it immediately. If a supplement was not converted or failed conversion, click **Retry / Add in Library** (or open the paper's **Files** section) to explicitly retry or add it.

If a paper is already in your **Library**, Add Literature links you to it there so you can add its files instead of importing it again.

### Add converted supplements later from the Library

1. Open **Documents → Library**. The **Source & Files** column shows each paper's source, link state, and how many ready files it holds.
2. Click **View Details** on a paper to open its details dialog. The **Files** section lists files already in the paper along with other files available from your configured literature source, showing file sizes when ABC reports them.
3. Tick any converted or unconverted supplements you want to include and click **Add 1 file** (or **Add {n} files**).
   - Ready supplements are added right away; unconverted supplements request conversion in the background when supported and become readable one by one as each finishes. Use **Refresh details** in the dialog header to check for newly available source files later.
   - Adding supplements from your literature source applies to papers imported from or linked to that source (your uploaded PDF stays private in AI Curation as the main paper and is never pushed to your literature source; for unlinked uploaded PDFs, link the paper under **Source** or use **Upload file** below). Adding or removing is paused while an import or add job is active on the paper (you can click **Cancel** on a paused wait to free the paper immediately).
4. When the files finish adding while the details dialog is open, the paper's file list, the Library **Source & Files** count, and any open PDF viewer for that paper refresh automatically. If you close the details dialog before the job finishes, reopen it later to check the result.

### Upload a supplemental file from your computer

1. Open **Documents → Library**, click **View Details** on any completed paper, and click **Upload file** in the **Files** section.
2. Drop a file or click **Choose file**. Supported formats are `.pdf`, `.xlsx`, `.docx`, `.csv`, `.tsv`, `.txt`, and `.md`.
   - Legacy `.xls` and `.doc` files are not supported — convert them to `.xlsx`, `.docx`, or `.pdf` first.
3. For papers imported from or linked to ABC, **Also save to ABC** is checked by default when your account has a single eligible upload group; uncheck it to store the file only in AI Curation. Curators who belong to multiple groups can tick **Also save to ABC** and choose which group to upload under.
   - For unlinked manually uploaded papers, supplements are stored locally in AI Curation. Link the paper to an ABC reference under **Source** if you also want to save supplements to ABC.
4. Click **Upload**.
   - If ABC rejects the upload or is temporarily unavailable, your selected file stays ready in the dialog so you can **Retry with ABC** or choose **Upload locally only** to store and index it in AI Curation anyway.
   - Local text and spreadsheet/document files become ready right away; PDFs and ABC-converted files process in the background with progress shown in **Files** and **PDF Jobs**, refreshing the paper's files, Library count, open viewer tabs, and Chat **Reading** menu automatically.

### Remove a supplement

1. Open the paper's details dialog from **Documents → Library** and click **Remove** next to a supplement in **Files**. (The main paper and a paper's only file cannot be removed individually.)
2. Review the confirmation dialog and click **Remove file**. AI Curation will no longer read the file or show it in the viewer, while evidence already saved stays intact. Any open PDF viewer and the Library **Source & Files** count update automatically.
   - If the paper's newest extraction result quotes that file, the confirmation dialog warns that Review & Curate will ask you to run the extraction again.
   - A file quoted in an existing review session cannot be removed on its own; to remove it, delete the paper.

### Delete a paper

1. From **Documents → Library**, click the delete icon on a paper's row, or open **View Details** and click **Delete**.
2. Review the confirmation dialog and click **Delete paper**. The paper and any added supplements or review sessions for it are permanently deleted from your Library; this cannot be undone.

## Find your way around

The main workspace has a PDF viewer, chat, and a right panel with **Audit** and **Tools**.

| Area | What you can do |
|------|-----------------|
| PDF viewer | Read the paper and inspect linked evidence |
| Chat | Ask questions and review extraction or lookup results |
| Audit | Follow agent and tool activity for the current work |
| Tools | Run saved flows and choose the Chat default |
| Agent Studio | Browse agents, create a custom agent, and build flows with AI Chat |

The main chat carries out curation tasks. **AI Chat in Agent Studio** helps you configure agents and flows or understand how a result was produced.

## Look up biological information

You can ask database questions without uploading a paper. Include enough context to identify what you mean:

- “Look up the C. elegans gene daf-16 in Alliance records.”
- “Show existing GO annotations for human TP53 with experimental evidence.”
- “Resolve ‘nucleus’ as a GO cellular component term.”

With **Automatic** selected under **Tools → Chat default**, the system routes requests to available specialists. If you choose an agent or flow, its name appears above the message box. Click **Switch to Automatic** there to clear your account default.

When you run a flow manually, **Automatic** handles subsequent messages in that conversation even if you previously chose an agent. Your other conversations keep that agent. To use it again here, select it again in **Tools → Chat default**. If your default is a flow, ordinary chat messages still run that flow.

See [available agents](AVAILABLE_AGENTS.md) for the main extraction and lookup tasks.

## Extract your own set of details

For a reusable custom extractor, open **Agent Studio → Agent Workshop → Custom data extraction**.

1. Name the type of item, such as **Stock**.
2. Describe what counts as one item and which details to collect, such as **Stock name** and **Source**.
3. Review the structure and the agent's settings, then **Save**.
4. Add the saved agent to a flow with a chat or file output, and save the flow.

You can ask AI Chat to guide you and propose changes throughout. **Apply** changes a draft; **Save** keeps the agent or flow in your account. The [custom output guide](CUSTOM_OUTPUT_STRUCTURES.md) explains fields, parts, and validators.

## Run and review a flow

Open a paper in the main chat, find your saved flow under **Tools**, and choose **Run**. Review the extracted records, evidence, and validation findings. Download files from the output cards if your flow has a file formatter. When a flow includes a **Curation Handoff** step and prepares at least one review session, chat shows an inline **Ready in Curation Review** card with **Open in Curation Review** (single session) or **Open Curation Queue** (multiple sessions). Separately, **Prepare for Curation** in the chat header previews eligible extraction findings across the current chat session—including completed flow results—for confirmation before creating review sessions.

Start with one paper before [running a batch](BATCH_PROCESSING.md). A successful run or a recognized identifier still needs curator review; custom records and ordinary CSV exports are not automatically ready for Alliance submission.

In the review workspace, **Accept** and **Reject** update the selected record once the server saves your decision. **Accept all validated** saves all selected pending, validated records together and adds a history entry for each. If another edit, deletion, or retirement causes a conflict, the workspace identifies the record. Refresh the session, review the current records, and retry the batch.

## Linking a paper to its ABC reference

You can use **Accept** with or without a reference, but the paper needs a reference before you can submit a curator-signed record to ABC. You can link or unlink an uploaded PDF from either **Documents → Library** or the paper’s **Curation Review** session; changes stay synchronized across both screens.

In **Documents → Library**, the **Source & Files** column shows each paper’s origin, link state, and ready-file count:

- **ABC Literature** (with its reference or PMID) — imported through **Add Literature** or matched automatically by file checksum. That reference comes from the import, so **View Details → Source** shows an **Imported from ABC** badge with no **Link** or **Unlink** button.
- **Uploaded PDF** + **Linked to ABC** (with its PMID/CURIE) — an uploaded PDF linked by a curator.
- **Uploaded PDF** + **Not linked** — an uploaded PDF with no ABC reference yet.

To link an unmatched uploaded PDF:

1. From **Documents → Library**, click **View Details** on the paper, scroll to **Source**, and select **Link to ABC** (or open the paper’s review session, look just below the paper title for **Not linked to ABC Literature**, and select **Link**). This option is available when importing from the literature source is enabled.
2. In **Link to ABC Literature**, enter the paper’s PMID or AGRKB ID in **Identifier**, using the examples below the field. Select **Find**.
3. At **Is this the same paper?**, compare the title and filename under **This document** with the title, reference, and external IDs under **Found in ABC Literature**. If they match, select **Link this paper** to save the link. If they differ, enter another identifier and select **Find** again, or select **Cancel** to leave without saving.

To remove a link added by a curator, open **Documents → Library → View Details → Source** (or the paper’s review session header) and select **Unlink**. At **Unlink this paper?**, check the reference and select **Unlink this paper** to confirm. This removes only the link; curated records stay as they are, and the change is recorded in the audit log and any review session action logs for that paper. If supplemental files from ABC are attached to the paper, the confirmation dialog shows a warning and those supplements stay on the paper unless you remove them manually in **Files**.

**Messages you may see**

- “Unsupported identifier. Use PMID, PubMed ID, AGRKB, ABC, or an ABC Literature cross-reference such as FBrf.” Enter the identifier in one of the formats shown below **Identifier**.
- “We could not find this paper in the literature source. Check the identifier. If it is right, the paper may need to be added there first.”
- “The literature source is unavailable. Try again later.”
- “Could not check the literature source.” Select **Try again** beside this message.

## Keep drafts and get help

Workshop and Flow Builder keep unsaved recovery drafts in this browser for your account. If you return to unfinished work, choose **Resume draft** or **Discard draft**. Use **Save** for account storage; browser recovery is not a substitute.

For an unexpected answer, use its inline footer buttons (**Feedback**, **Agent Studio**, or **Debug ID** to copy the trace ID). Describe the specific result and what you expected. For general configuration help, ask Studio AI Chat; **New chat** starts a fresh discussion without clearing your editor draft.

Continue with [Agent Studio](AGENT_STUDIO.md), [curation flows](CURATION_FLOWS.md), or [best practices](BEST_PRACTICES.md).
