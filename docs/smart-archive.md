# Smart archive for reference libraries

Open a **Manuals and documents** library and select **Smart archive**. A manager can enable automatic classification, project suggestions and type-specific extraction. Existing libraries start with automatic processing off. Save the settings before uploading new files. Existing records, source documents and their permissions remain in place. While analysis runs, the page updates the counts and document statuses in place. It keeps the current filters, scroll position, selections and unfinished edits.

Select a few files and choose **Analyze selection** to test the settings. **Analyze existing documents** queues files the manager can manage. Analysis runs separately from normal indexing. Turning off classification pauses queued work and prevents running results from being published. Published results remain accessible.

## Filing without a project register

- **Suggest projects** looks for explicit project names and IDs. The filing key preserves punctuation and leading zeros. An unambiguous printed ID with a matching model reading can be filed automatically if the manager enables that option. A warning prevents automatic filing.
- Work orders, purchase orders, equipment IDs, drawing numbers and relative upload folders can suggest a unique project already associated with similar files visible to the viewer. These matches require confirmation. Ambiguous matches stay unfiled. A file containing several projects can be linked to several projects manually.
- Filter by **Suggested project**, select the documents and choose **Accept suggestions**. To split or merge groups, select the relevant documents and move them to an existing or new project. **Add link** preserves existing links. Projects count each linked document once. A document can appear in several projects.
- Manual project choices survive reanalysis. **Unlink and resume suggestions** releases that choice. Document type overrides also persist. Change the type back to automatic detection and clear any drawing page list to release a type override. The list uses physical PDF pages, for example `3,5-8`.
- The project view is independent of tracker rows. A file already in a multi-document tracker record stays there. Disabling or deleting a source removes it from the visible archive.

## Project register

Enable **Keep a project register** to file documents automatically. The remaining controls let managers adjust links or correct information at any time. Filing, search and citations work without a manual approval step.

- **File a document in one request when possible.** The worker scans all available OCR locally for project names, IDs and scope clues. The site's model gets a bounded outline with physical page ranges, excerpts from the first five pages and selected later clues. It can skip generic supplier brochures and test reports. For sparse scans, a vision model can also receive cover images and numbered thumbnails of pages missing from the outline. Search and citations still use the whole indexed document.
- **Choose a project and update its fields together.** The worker ranks accessible projects by printed ID, name, alias and field values. It includes up to 12 candidates, their locks and example filenames in the same request as the classification and optional preview. It uses the site's model for any request containing register data.
- **Spend at most one follow-up per filing attempt.** The model can ask for up to three specific pages, or the worker can verify an uncertain identity. Both operations share that second request. A later retry after new information arrives starts a new attempt. The limit applies only to automatic register filing. OCR, embedding, chat, tools and detailed pre-reading run independently. The ingestion timing log reports input character counts, image counts, elapsed time and service token counts when provided.
- **Separate phases and packages.** The guidance specifies how to split projects and which fields to collect. Use explicit field labels such as phase, package and contract number. A conflicting phase or package prevents a name-only merge. A unique printed code can link to an existing project even if the model selected another row. In that case the model's proposed corrections and notes are discarded.
- **Resolve uncertainty automatically.** A tentative identity may require a second reading with a quote. Files with several printed project IDs, or several explicit project names without a common ID, are linked only when all resolve uniquely. These links contribute no shared field updates. Unresolved files remain searchable and relevant changes to a project can trigger another comparison.
- **Update fields without approval.** On a matched project, AI can add fields, replace values or lists, remove individual list entries, delete a field and correct the display name. These updates need no excerpts or page references. Omitted fields are retained. A conflicting printed project number still prevents a merge. A failed comparison preserves the last successful filing. Select a project to see up to 30 recent AI updates with the triggering files and previous and new values.
- **Reuse earlier work.** Under **Analyze existing documents**, incremental filing skips successful, unchanged comparisons. It reuses saved readings for project matching and runs full analysis on new or changed files. Use the register-only option to force fresh comparisons of previously analysed files. Seeding from tracker records groups files by record and preserves existing manual assignments. In register-only mode, unread files can be grouped but stay paused until selected for analysis.
- **Choose what to lock.** Open **Edit** on a project. Check the project name, code or individual fields you want AI to leave alone, then save. New fields start unlocked and earlier locks are retained. Uncheck a field or choose **Unlock all** and save to allow future updates. The code lock can protect a blank code from automatic completion. These choices are independent of manually assigning a document to a project.
- **Keep the original values.** The table displays compact versions. Editing and matching use stored values, including bilingual text, engineering standards, phases and revisions.
- **Start over.** **Empty the project register** removes project rows, field history and filing decisions, including those on disabled documents. It requires management access to affected documents and contributors. An earlier job cannot repopulate the cleared register. Documents, pre-read content and recognition notes remain. Compare again under **Analyze existing documents** to rebuild it.
- **Respect source permissions.** A project appears only when the viewer can read every contributing source. Disabling or deleting a contributor hides the combined details. The other documents remain independently accessible. The register retains source IDs across moves. Recognition notes retain their source restrictions through a reset.
- **Learn from prior filings.** The comparison retains up to 60 recognition notes. A note is a rule for the documents that follow, not a record of the document at hand: where a project is printed and which fields to weigh, names, codes or abbreviations that are the same project, or a pitfall. A specific value is kept only as the value of a project field that lets a later document recognise its project, and the project is named by name; a note that points at a row by number is dropped. Managers with full register access can edit these under the archive settings. A tentative match teaches nothing.

EnGenie uses `archive_lookup` to search the name, ID and fields of each accessible linked project. For multi-project documents, results associate each field with its project.

## Pre-reading and evidence

With the register enabled, automatic filing can return a short preview from the same request. Select files and choose **Read every page in detail** for the specialist workflows below. This can send entire sections and images to the configured services and make many requests. Detailed reading keeps the existing filing, and refiling unchanged content preserves detailed results. Without the register, automatic pre-reading continues to use the specialist workflows.

| Type | Processing |
| --- | --- |
| Manuals | Reads maintenance intervals, equipment, operating steps, lubrication, torque conditions and referenced identifiers. Long lists may be excerpts. |
| Drawings | Reads individual PDF sheets or images with the engineering drawing reader. Drawing decks can use embedded images. Use **Drawing register** for versions, sheet coverage, BOM and source review. |
| Inspection reports and material certificates | Uses the report reader and, where a collection is detected, report boundary extraction. Check report IDs, measurements and the reported conclusion against the original. |
| Photos | Requests a description from the vision model. Image retrieval uses the existing multimodal index. |
| Spreadsheets | Keeps the selected import mode. Vector workbooks have a sampled sheet and column overview. Row-mode data remains in the tracker. |
| Other files | Reads a summary, topic, keywords and references. |

During detailed pre-reading, PDF pages are classified in batches. A manual can contain a drawing appendix or a report. Original pages remain available in the document viewer. **Correct document type** can identify a missed drawing by physical page number. Drawings reuse previously read sheets and preserve human corrections. Reanalysis leaves the original OCR, search vectors and whole-page embedding preference unchanged.

EnGenie uses `archive_lookup` to search the filed project, document name and pre-read fields in a selected library. The existing drawing tools also include active drawing sheets from mixed libraries. Derived readings have their own source references. A changed reading, altered project link or unavailable source invalidates the corresponding evidence. Verify the original before engineering use.

## Deployment

Run `python manage.py migrate`, deploy the static assets and restart the application and ingestion worker. Migration `0117_archive_project_sources` records the existing links and any previous filing still present in a saved comparison. Historical contributions removed before that evidence was recorded cannot be reconstructed automatically. Migration `0116` can restore its original fields on rollback and refuses to discard custom fields or recognition notes that the earlier schema cannot store.

Migration `0118_register_concise` now leaves stored fields intact. If an older deployment already shortened values, recover missing text from a backup or original document. Migration `0119_archive_note_sources` records potential sources for existing recognition notes. Migration `0120_archive_project_changes` stores future field changes. Existing locks are left intact.

The ingestion worker resumes interrupted analysis and comparison jobs in their respective queues. Migrations do not start historical analysis.
