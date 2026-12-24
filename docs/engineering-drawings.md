# Engineering Drawings

Choose **Engineering Drawings** when creating a knowledge base. Set access before uploading. A private library limits access to its owner. Processing uses the AI, OCR and embedding services configured for the site or user.

## Upload and find a sheet

Upload a PDF, PNG, JPEG, WebP or a PPTX containing drawing images. Use the highest resolution original, including the border and title block. Each recognized page keeps its own evidence, source page number and extraction status. A presentation uses the embedded pictures on each slide. Export slides to PDF first when geometry, labels or markup are separate objects. Keep full-page visual indexing enabled on PDF uploads for image search.

Open **Drawing register** after processing. Each drawing number has one entry per library, including pages from separate uploads. A PDF containing several drawing numbers produces several entries. Vendor, WDC and article numbers are search aliases only. A missing drawing number or revision leaves a separate entry so that unrelated pages stay separate.

Select a revision and a printed sheet number. Multiple revisions appear in order of receipt, most recent first. **Missing sheets** uses the printed total and the sheets you can access. Unreadable page labels and conflicting totals require verification. The PDF page number still identifies the original. Identical copies share a sheet position and retain their source links. Differing copies appear as variants.

**Revision summary** links back to each original reading. The first available sheet supplies the display title. Repeated BOM items, notes and revision entries share their sources. Differing readings stay visible for review. Never total alternative quantities. Views, dimension locations and corrections belong to the individual source sheet.

The register is computed from completed, readable sheets whenever you open it. Existing libraries need no reimport. New uploads, corrections, disabled files and access changes affect the next view. **Manage documents** keeps each uploaded file available for maintenance.

Search for drawing, WDC, vendor or article numbers. **Material and finish** includes matching BOM rows, so check whether the match applies to a component or to the whole drawing. The register also searches revisions, notes, views, dimensions, tolerances and inspection requirements.

- **Where used** looks for exact identifiers in BOMs and next-assembly references. Punctuation and case are ignored. Keep leading zeros.
- **Trace assemblies** follows those references through the available drawings. A numbered result indicates the shortest path found. A final assembly named on a title block can appear without a known level.
- **Compare fields** compares two sources for a sheet. **Compare all sheets** pairs revisions by printed sheet number and calls out unmatched or ambiguous pages. The comparison uses extracted values and does not detect geometry changes.

Missing references, partial sets, unreadable text and alternate configurations can all affect results. Search results by themselves cannot establish applicability or which revision is released.

## Quick answers in EnGenie

Ask for a full drawing number, article number, WDC number or vendor number. The agent can use direct tools on completed sheets. They read stored values and select source passages without a new OCR, vision or embedding request.

- `drawing_info` returns the title block, material, finish, assembly references, review status and source sheet. Try “What are the material and next assembly for drawing A-104?”
- `drawing_bom` returns the bill of materials including item numbers, quantities and recorded identifiers. Try “How many of part 0012 are used in drawing A-104?” Item and part number filters retain leading zeros.
- `drawing_sheets` lists printed sheet numbers, missing pages, conflicts and source links.
- `drawing_revisions` separates available revisions from entries in the revision table.
- `drawing_compare` compares extracted fields for two revisions of one drawing. Use `sheet_number` to narrow the comparison.
- In web chat, ask “Show section A-A on drawing A-104” or “Show all views on sheet 2.” The `drawing_views` tool shows up to eight original crops per batch. Select a picture to enlarge it or **Locate on sheet** to see its position on the original. Unlabelled views can be selected by their order on the sheet. When a view has no usable box, open the sheet citation to inspect the original. The crop uses the stored view boundary and can omit nearby callouts.

Use the revision or sheet ID to distinguish copies. The tools return up to 12 sources at a time and up to 30 BOM rows per revision and batch. Follow `next_offset` for more rows and `next_sheet_offset` for more sources. When `partial_read` is true, the readings cover only the selected sources. A sheet with no recognized rows does not rule out a BOM elsewhere in the set.

## Review the evidence

Chat groups the selected fields and BOM rows under one citation per original sheet. Open the citation and use **Locate on sheet** to select an individual row or field. Choose **Full sheet** to return to the original drawing. Separate files, pages and revisions have their own citations.

Open a sheet to see color-coded boxes and labels on the original drawing. Dashed boxes indicate estimated locations. Dimensions and tolerances stay in **Field details** without an overlay. Choose **Boxes only** to hide text, **Original** to hide all annotations, or a colored category to toggle just that layer. Select a box and choose **Hide this box** to remove an individual annotation. **Restore hidden boxes** brings them back.

Select a label to see its full fields and the original crop. A plus sign shows how many other readings share the same box. Zoom in to reveal crowded labels, drag to pan, or use **Fit to window**. With the drawing focused, use the arrow keys to pan, plus and minus to zoom, and zero to fit. **Field details** includes every reading, including fields without coordinates. Use **Unmapped** to see only those fields. Open the revision and sheet selector for version comparisons and assembly tracing.

Check item and quantity columns, units, decimal points, note references, dimensions, GD&T symbols and the revision block against the controlled source. A view balloon can link to a recognized BOM item.

On sheets with a recognized two-column application grid, the reader separately magnifies the Next Assembly and Final Assembly cells, including multiple lines above each label. Select either field to see the original. Blank cells and uncertain values have distinct labels. An uncertain or conflicting reference is excluded from assembly tracing until corrected.

Title blocks, materials and BOM rows become searchable as soon as processing completes. For part and assembly drawings, the vision reader makes one additional pass over the sheet to look for missing title fields, populated BOM rows and views without printed labels. It keeps the first reading if this check fails. Gaps in item numbers and balloons alone cannot add a component. PDF row locations use multiple cells to distinguish parts with the same material. Scanned sheets can use the printed grid to locate rows.

Unknown and conflicting values remain labelled. Managers can optionally correct values. The register and chat retain any earlier human review history, and automatic extraction never creates a human sign-off. Use the controlled original for engineering release and inspection decisions.

## Operation

Apply Django migrations and deploy static files with the application. Configure a vision-capable answer model and multimodal embeddings. Text-only extraction depends on OCR or readable PDF text and flags the lack of visual review. Indexing requires an image vector for each distinct recognized picture and for every PDF page when page indexing is enabled.

A failed document can resume from the saved sheets. A file containing no recognized drawings fails with a message. EnGenie can use `drawing_lookup` to find candidate sheets in readable drawing libraries and the ordinary evidence tools to read and cite their indexed text.
