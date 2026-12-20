# Engineering Drawings

Choose **Engineering Drawings** when creating a knowledge base. Set access before uploading. A private library limits access to its owner. Processing uses the AI, OCR and embedding services configured for the site or user.

## Upload and find a sheet

Upload a PDF, PNG, JPEG, WebP or a PPTX containing drawing images. Use the highest resolution original, including the border and title block. A PDF produces a record for each recognized drawing page. A presentation uses the embedded pictures on each slide. Export slides to PDF first when geometry, labels or markup are separate objects. Keep full-page visual indexing enabled on PDF uploads for image search.

Open **Drawing register** after processing. Copies, revisions and sheets remain separate. Search for drawing, WDC, vendor or article numbers. **Material and finish** includes matching BOM rows, so check whether the match applies to a component or to the whole drawing. The register also searches revisions, notes, views, dimensions, tolerances and inspection requirements.

- **Where used** looks for exact identifiers in BOMs and next-assembly references. Punctuation and case are ignored. Keep leading zeros.
- **Trace assemblies** follows those references through the available drawings. A numbered result indicates the shortest path found. A final assembly named on a title block can appear without a known level.
- **Compare fields** compares two sheets sharing an identifier. Check revision and sheet numbers before interpreting a difference. The comparison uses extracted values and does not detect geometry changes.

Missing references, partial sets, unreadable text and alternate configurations can all affect results. Search results by themselves cannot establish applicability or which revision is released.

## Quick answers in EnGenie

Ask for a full drawing number, article number, WDC number or vendor number. The agent can use two direct tools on completed sheets. Both read stored values and select source passages without a new OCR, vision or embedding request.

- `drawing_info` returns the title block, material, finish, assembly references, review status and source sheet. Try “What are the material and next assembly for drawing A-104?”
- `drawing_bom` returns the bill of materials including item numbers, quantities and recorded identifiers. Try “How many of part 0012 are used in drawing A-104?” Item and part number filters retain leading zeros.

Use the revision or sheet ID to distinguish copies. The tools return up to four sheets at a time and up to 30 BOM rows per sheet. Follow `next_sheet_offset` for more sheets and `next_offset` for more rows on the specified sheet. A sheet with no recognized rows does not rule out a BOM elsewhere in the set.

## Review the evidence

Open a row and select a field to see a source crop where available. Use **Open full image** if the location is missing or approximate. Check item and quantity columns, units, decimal points, note references, dimensions, GD&T symbols and the revision block against the controlled source. A view balloon can link to a recognized BOM item.

On sheets with a recognized two-column application grid, the reader separately magnifies the Next Assembly and Final Assembly cells, including multiple lines above each label. Select either field to see the original. Blank cells and uncertain values have distinct labels. An uncertain or conflicting reference is excluded from assembly tracing until corrected.

Managers can correct values and fill in missing title block or material fields. Saving a correction reindexes the file and reopens review for that sheet. The entry returns to the register when indexing finishes. Use **Mark reviewed** to record who checked the transcription and when. This status covers transcription only. Engineering release and inspection decisions still require the controlled drawings and the applicable review process.

## Operation

Apply Django migrations and deploy static files with the application. Configure a vision-capable answer model and multimodal embeddings. Text-only extraction depends on OCR or readable PDF text and flags the lack of visual review. Indexing requires an image vector for each distinct recognized picture and for every PDF page when page indexing is enabled.

A failed document can resume from the saved sheets. A file containing no recognized drawings fails with a message. EnGenie can use `drawing_lookup` to find candidate sheets in readable drawing libraries and the ordinary evidence tools to read and cite their indexed text.
