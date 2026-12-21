# Smart archive for reference libraries

Open a **Manuals and documents** library and select **Smart archive**. A manager can enable automatic classification, project suggestions and type-specific extraction. Existing libraries start with automatic processing off. Save the settings before uploading new files. Existing records, source documents and their permissions remain in place.

The configured inference services receive sampled text and, when vision is enabled, images from relevant pages. Field extraction can send the full text of a section. Large collections can require many calls. Select a few files and choose **Analyze selection** to test the settings. **Analyze existing documents** queues either unfinished and failed files or all completed files the manager can manage. This runs separately from normal indexing. Turning off classification pauses queued work and prevents running results from being published. Published results remain accessible.

## Project review

- **Suggest projects** looks for explicit project names and IDs. The filing key preserves punctuation and leading zeros. An unambiguous printed ID with a matching model reading can be filed automatically if the manager enables that option. A warning prevents automatic filing.
- Work orders, purchase orders, equipment IDs, drawing numbers and relative upload folders can suggest a unique project already associated with similar files visible to the viewer. These matches require confirmation. Ambiguous matches stay unfiled. A file containing several projects can be linked to several projects manually.
- Filter by **Suggested project**, select the documents and choose **Accept suggestions**. To split or merge groups, select the relevant documents and move them to an existing or new project. **Add link** preserves existing links. Projects count each linked document once. A document can appear in several projects.
- Manual project choices survive reanalysis. **Unlink and resume suggestions** releases that choice. Document type overrides also persist. Change the type back to automatic detection and clear any drawing page list to release a type override. The list uses physical PDF pages, for example `3,5-8`.
- The project view is independent of tracker rows. A file already in a multi-document tracker record stays there. Disabling or deleting a source removes it from the visible archive.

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

Apply migration `kb.0112_smart_archive`, deploy the static assets and restart the application. The existing ingestion worker also drains the archive queue. Interrupted work resumes on worker startup. No historical analysis is scheduled by the migration.
