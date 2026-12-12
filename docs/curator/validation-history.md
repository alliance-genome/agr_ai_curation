# Validation history and another review round

Open a record's existing **Details** panel and expand **Validation history**. It shows the original extraction, saved validator answers, review decisions, curator edits, and any targeted extractor follow-up. Exact saved details load on request and can be read in full through continuation pages. Opening history never runs an agent.

**Revalidate record** requests another bounded review of that record. Add optional instructions explaining what needs another look. The validator receives the relevant original extraction, earlier answers and decisions, and your instructions. The configured supervisor reviews its answer. Other records keep their saved values and reviews; required dependencies are reused when already accepted.

A deliberate request authorizes an accepted answer to replace the value that existed when you requested the round. Edits made after that request remain protected. Your manual decisions remain available even if the automatic review reaches its allowance. You can explicitly request another round; reopening, resuming, or retrying the same HTTP request does not grant another allowance. Each record gets one targeted re-check per review round, and a round you request gives each record a fresh one.

If the server rejects your instructions, the panel shows the reason and keeps the text available to edit. Correct the instructions and submit again. If the connection is interrupted and the outcome is unknown, choose **Retry this request** to resend the same instructions under the original request ID.

**Revalidate all records** explicitly selects the workspace's records. Operations are saved before execution, and reopening displays their saved progress. Stop cancels remaining work. Interrupted submissions with an unknown outcome are retained for inspection and are not automatically replayed.

If a status check temporarily fails, the workspace keeps checking the same round. You can close **Details** while it runs. When the round finishes, the workspace refreshes once your edits are saved. If saving or refreshing fails, the workspace shows the error and retries the refresh without requesting another round.

Accepting or rejecting a saved validator answer records your reason and updates the selected value through the shared history. Rejecting a replacement preserves an earlier accepted selection. These scientific decisions are separate from accepting or rejecting an annotation row for submission. Finishing one record's review does not claim that every record is ready to submit.

## Finding and editing values

Use the column heading to sort and the filter icon to search by name, ID or paper wording. Clear column filters if a record seems to be missing. These controls only change your view. A flow can also move rows into [Hidden records](CURATION_FLOWS.md#curation-window-layout).

Where a name and ID appear together, check both before saving. Depending on the field, you may see fixed choices, a controlled vocabulary list or live ontology search. For example, the disease relations offered depend on the subject type. If **Item to edit** appears, select the item first.

For live search, check the scope above the results and enter at least the displayed minimum number of characters from a name, synonym or ID. If the service is unavailable, choose **Retry**. If the scope is unsupported, check the row's provider and taxon. A failed search tells you nothing about whether the term exists.

Select a result and choose **Save** or **Save and confirm** as shown. If the record changed, wait for the latest row and select again. The server checks the selected vocabulary or ontology value when saving. Other findings may still need review.

If another field uses the same evidence, replacing it for just one field is refused. The original evidence stays in place. Add separate evidence for the field instead.

## Retired extraction records

A targeted re-check can recommend that a record does not belong in the results.
The supervisor must explicitly approve or decline that recommendation. Approval
retires the record: it leaves the current table and exports, while its original
extraction, evidence, recommendation, and review decisions remain in history.
Declining a recommendation does not change the record. Curator edits and decisions
retain authority over supervisor retirement.

Expand **Retired records** in the workspace to read the saved details. This section
is available even if you first open the workspace after retirement. **Restore for
review** restores the same record and asks for your reason. Restoration requires
review before export; it does not run an agent, repeat extraction, or reset an
attempt allowance. You can explicitly request another review round as usual.
An export with every record retired is explicitly empty, not a failed extraction.

Older completed extractions remain readable and exportable. If a targeted re-check
requires an updated extractor contract, the application asks for a fresh extraction
instead of rewriting or automatically rerunning the old one.
