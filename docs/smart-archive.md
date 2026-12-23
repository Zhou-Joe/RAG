# Smart archive for reference libraries

Open a **Manuals and documents** library and select **Smart archive**. A manager can enable automatic classification, project suggestions and type-specific extraction. Existing libraries start with automatic processing off. Save the settings before uploading new files. Existing records, source documents and their permissions remain in place. While analysis runs, the page updates the counts and document statuses in place. It keeps the current filters, scroll position, selections and unfinished edits.

The configured inference services receive sampled text and, when vision is enabled, images from relevant pages. Field extraction can send the full text of a section. Large collections can require many calls. Select a few files and choose **Analyze selection** to test the settings. **Analyze existing documents** queues either unfinished and failed files or all completed files the manager can manage. This runs separately from normal indexing. Turning off classification pauses queued work and prevents running results from being published. Published results remain accessible.

## Filing without a project register

- **Suggest projects** looks for explicit project names and IDs. The filing key preserves punctuation and leading zeros. An unambiguous printed ID with a matching model reading can be filed automatically if the manager enables that option. A warning prevents automatic filing.
- Work orders, purchase orders, equipment IDs, drawing numbers and relative upload folders can suggest a unique project already associated with similar files visible to the viewer. These matches require confirmation. Ambiguous matches stay unfiled. A file containing several projects can be linked to several projects manually.
- Filter by **Suggested project**, select the documents and choose **Accept suggestions**. To split or merge groups, select the relevant documents and move them to an existing or new project. **Add link** preserves existing links. Projects count each linked document once. A document can appear in several projects.
- Manual project choices survive reanalysis. **Unlink and resume suggestions** releases that choice. Document type overrides also persist. Change the type back to automatic detection and clear any drawing page list to release a type override. The list uses physical PDF pages, for example `3,5-8`.
- The project view is independent of tracker rows. A file already in a multi-document tracker record stays there. Disabling or deleting a source removes it from the visible archive.

## Project register

Enable **Keep a project register** to file documents automatically. The remaining controls let managers adjust links or correct information at any time. Filing, search and citations work without a manual approval step.

- **Find projects across the whole register.** The worker ranks accessible rows using printed IDs, names, aliases and field values. It sends up to 12 candidates with example filenames to the site's model. Only the comparison and its follow-up use this routing rule. The initial reading of a single file can still use its uploader's configured service.
- **Separate phases and packages.** The guidance specifies how to split projects and which fields to collect. Use explicit field labels such as phase, package and contract number. A conflicting phase or package prevents a name-only merge. A unique printed code can link to an existing project even if the model selected another row. In that case the model's proposed corrections and notes are discarded.
- **Resolve uncertainty automatically.** For a tentative match the worker can request a second reading with an exact quote from a source page. A file explicitly listing multiple project IDs links to all of them once each ID resolves uniquely. The comparison does not copy one project's details into the other rows. When evidence is insufficient, the file stays searchable on its own. Relevant changes to a project trigger another comparison. No one needs to clear a review queue.
- **One project, several names.** The pages of a file may name its project differently from one batch to the next: another language, an abbreviation, a building code. With the register this is not an ambiguity. The comparison settles such names and files the document under the row it chose. Only several printed project IDs hold a document back from the comparison.
- **Reuse earlier work.** Under **Analyze existing documents**, incremental filing skips successful, unchanged comparisons. It reuses saved readings for project matching and runs full analysis on new or changed files. Use the register-only option to force fresh comparisons of previously analysed files. Seeding from tracker records groups files by record and preserves existing manual assignments. In register-only mode, unread files can be grouped but stay paused until selected for analysis.
- **Keep corrections.** The first project name remains stable and other names become aliases. New list values are added without removing existing entries. A manager can lock a field by saving it or unlock the row to allow automatic changes. A failed comparison leaves the last successful filing intact. Rerunning a successful comparison clears its earlier error.
- **Values stay short.** A value of a register row is the first clause of what the document states, at most 80 characters. A name printed in Chinese and in another language keeps the Chinese alone, and a bracket that glosses in another language is left out; what is printed in one language stays. A text that names several things one after another becomes a list. A field that repeats the name or the ID of the project is dropped, since the register keeps them in their own columns. Migration `0118_register_concise` applies the same rules once to the rows already filed and leaves what a manager typed as typed.
- **Start over.** A manager can empty the register with **Empty the project register**: every row goes with every filing and every decision a comparison made about it, and a comparison in flight or queued is spent. The documents, what was read from them and the recognition notes stay. Compare again under **Analyze existing documents** to build the register from new guidance.
- **Use the source record.** The register retains the identities of contributing files even after a move. A project appears only when the viewer can read every contributing source. Disabling or deleting one of those sources hides the combined project details. The other documents remain independently accessible. Library-wide recognition notes are withheld when the register is only partially visible.
- **Learn from prior filings.** The comparison retains up to 60 recognition notes. A note is a rule for the documents that follow, not a record of the document at hand: where a project is printed and which fields to weigh, names, codes or abbreviations that are the same project, or a pitfall. A specific value is kept only as the value of a project field that lets a later document recognise its project, and the project is named by name; a note that points at a row by number is dropped. Managers with full register access can edit these under the archive settings. A tentative match teaches nothing.

EnGenie uses `archive_lookup` to search the name, ID and fields of each accessible linked project. For multi-project documents, results associate each field with its project.

## Pre-reading and evidence

| Type | Processing |
| --- | --- |
| Manuals | Reads maintenance intervals, equipment, operating steps, lubrication, torque conditions and referenced identifiers. Long lists may be excerpts. |
| Drawings | Reads individual PDF sheets or images with the engineering drawing reader. Drawing decks can use embedded images. Use **Drawing register** for versions, sheet coverage, BOM and source review. |
| Inspection reports and material certificates | Uses the report reader and, where a collection is detected, report boundary extraction. Check report IDs, measurements and the reported conclusion against the original. |
| Photos | Requests a description from the vision model. Image retrieval uses the existing multimodal index. |
| Spreadsheets | Keeps the selected import mode. Vector workbooks have a sampled sheet and column overview. Row-mode data remains in the tracker. |
| Other files | Reads a summary, topic, keywords and references. |

PDF pages are classified in batches. A manual can contain a drawing appendix or a report. Original pages remain available in the document viewer. **Correct document type** can identify a missed drawing by physical page number. Drawings reuse previously read sheets and preserve human corrections. Reanalysis leaves the original OCR, search vectors and whole-page embedding preference unchanged.

EnGenie uses `archive_lookup` to search the filed project, document name and pre-read fields in a selected library. The existing drawing tools also include active drawing sheets from mixed libraries. Derived readings have their own source references. A changed reading, altered project link or unavailable source invalidates the corresponding evidence. Verify the original before engineering use.

## Deployment

Run `python manage.py migrate`, deploy the static assets and restart the application and ingestion worker. Migration `0117_archive_project_sources` records the existing links and any previous filing still present in a saved comparison. Historical contributions removed before that evidence was recorded cannot be reconstructed automatically. Migration `0116` can restore its original fields on rollback and refuses to discard custom fields or recognition notes that the earlier schema cannot store.

The ingestion worker resumes interrupted analysis and comparison jobs in their respective queues. Migrations do not start historical analysis.
