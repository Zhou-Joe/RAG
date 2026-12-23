# Smart archive for reference libraries

Open a **Manuals and documents** library and select **Smart archive**. A manager can enable automatic classification, project suggestions and type-specific extraction. Existing libraries start with automatic processing off. Save the settings before uploading new files. Existing records, source documents and their permissions remain in place.

The configured inference services receive sampled text and, when vision is enabled, images from relevant pages. Field extraction can send the full text of a section. Large collections can require many calls. Select a few files and choose **Analyze selection** to test the settings. **Analyze existing documents** queues either unfinished and failed files or all completed files the manager can manage. This runs separately from normal indexing. Turning off classification pauses queued work and prevents running results from being published. Published results remain accessible.

## Project review

- **Suggest projects** looks for explicit project names and IDs. The filing key preserves punctuation and leading zeros. An unambiguous printed ID with a matching model reading can be filed automatically if the manager enables that option. A warning prevents automatic filing.
- Work orders, purchase orders, equipment IDs, drawing numbers and relative upload folders can suggest a unique project already associated with similar files visible to the viewer. These matches require confirmation. Ambiguous matches stay unfiled. A file containing several projects can be linked to several projects manually.
- Filter by **Suggested project**, select the documents and choose **Accept suggestions**. To split or merge groups, select the relevant documents and move them to an existing or new project. **Add link** preserves existing links. Projects count each linked document once. A document can appear in several projects.
- Manual project choices survive reanalysis. **Unlink and resume suggestions** releases that choice. Document type overrides also persist. Change the type back to automatic detection and clear any drawing page list to release a type override. The list uses physical PDF pages, for example `3,5-8`.
- The project view is independent of tracker rows. A file already in a multi-document tracker record stays there. Disabling or deleting a source removes it from the visible archive.

## Project register

Turn on **Keep a project register** in the archive settings to file by the project itself rather than by a printed ID alone. Each analysed document is compared once with the register of its library in one text request: the cover and the pages that mention a project, supplier, date or location, the manager's guidance, the recognition notes, the title blocks of recognised drawings and, for every row of the register, up to three files already filed under it. The comparison returns what the document states about its project and where the document belongs.

- **The guidance names the fields.** The archive instructions say how to split projects (by phase, period, location or package) and which project fields to collect. Only the name and the ID of a project are fixed. The comparison fills the fields the guidance names, in their own language, and may add a field for something the documents of a library share that describes the project as a whole. The register table shows a column for each field in use, and a manager may edit any field of a row or add one.
- **Recognition notes are learned.** After filing a document, the comparison may leave up to three short notes on what identified its project: a labelled value on a cover sheet, a contract or package number, a title block name, a folder or filename pattern, and the project it points to. Every later comparison reads these notes, and a note that a document proves wrong is dropped. The notes are listed under the archive settings, where a manager can edit or delete them; the latest 60 are kept. A document the comparison could only place tentatively teaches nothing.
- A match files the document under that project and completes or corrects the project row. Values in a list are only ever added, and every other name a document uses is kept as an alias. The name a row was first given stays: changing it is a manager's decision. A project the register does not hold starts a new row, keyed by the ID the document carries.
- An unambiguous printed project ID outranks the comparison. When it differs from the ID of the matched row, the document is not filed and waits for confirmation.
- A document the comparison cannot place with confidence waits under **Suggested project** with the closest row named, in preference to starting a row that may duplicate one.
- Fields a manager types into the register are locked: the comparison fills what is missing and leaves them alone until **Unlock**. A project chosen for a document by hand is never changed by the comparison, though the document still adds what it states to that project.
- The first rows can come from the tracker. **Analyze existing documents** with **File against the project register only** and **Start from the existing tracker records** turns each tracker record into a project named after the record and treats its files as filed by hand. That scope compares documents that were already analysed without classifying or pre-reading them again: one request per document, in upload order. Up to the first 100 projects of a library are compared.
- A comparison that fails leaves the filing as it was and adds a warning to the document.

EnGenie reads the ID and the fields of a filed project through `archive_lookup`.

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

Apply migrations `kb.0112_smart_archive`, `kb.0114_archive_registry`, `kb.0115_archiveproject_contractors` and `kb.0116_archiveproject_fields`, deploy the static assets and restart the application. `kb.0116_archiveproject_fields` turns the fixed columns of the first register into labelled fields without losing a value. The existing ingestion worker also drains the archive queue. Interrupted work resumes on worker startup: an interrupted analysis returns to the analyses and an interrupted comparison to the comparisons. No historical analysis is scheduled by the migrations.
