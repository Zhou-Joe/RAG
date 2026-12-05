# Knowledge-base connections

Cross-library Digest plans automatically add a directed **依赖** edge from the result tracker’s library to each source library. Select the edge to see its origin. The plan maintains these connections, and each viewer sees only libraries they can read.

Open **知识图谱** in the sidebar or **查看库间关联** on a library homepage. Each node represents a visible top-level library. Select a node to see incoming and outgoing relationships, open the library, or inspect a neighbor. Group chips bring connected libraries into view. The path finder shows a shortest chain of confirmed links between two visible libraries. Select **仅沿箭头方向** to follow directed edges only in their forward direction. Symmetric connections work either way.

The map arranges connected libraries around their most connected neighbors. Arrows show the direction of references, dependencies and supplements. Color and line patterns distinguish relationship types. Select a legend entry to highlight that type, a library to highlight its direct neighbors, or a line to read its note and available evidence. Zoom or pinch to inspect a crowded group. The minimap lets you jump to another part of the graph.

The editor supports related, references, depends on, supplements, and shared identifier relationships. Readers see only edges whose endpoints they can access. Managing both endpoints allows creating, changing, or removing their connection. Drag between handles or use **连接知识库** to select a pair. **交换起点与终点** switches direction. Each pair has one relationship and an optional note. Existing undirected links migrate to **相关** with their original notes.

Suggestions appear when inspecting a library you can manage. Both libraries must be manageable. A suggestion can identify an explicit mention in a library description, matching visible identifier fields, a shared identifier in the library names, or the same registered knowledge object backed by current, reviewed passages in both libraries. Object matches link to both source records. Review the evidence, choose the type and direction, then save. EnGenie checks the evidence again on confirmation. The graph flags a change to the evidence on a confirmed link and withholds obsolete details. Suggestions do not participate in paths or the assistant’s navigation until confirmed.

## Agent behavior

The first successful `kb_read_chunks` read or nonempty `tracker_lookup` establishes the conversation's fixed
relationship origin (a child document maps to its top-level KB). Candidate discovery, schema previews and empty
queries do not claim it. The origin is stored on the conversation by migration `0047_conversation_relationship_origin`
and survives follow-up turns, restarts and changes to the default search KB. Existing conversations reuse their
earliest resolvable published source. A new conversation gets its own origin.

Only that origin may attach `kb_relationships` navigation metadata. Derived KBs return their content or table
results without their own relationships, and explicitly requesting `kb_relationships` for a derived KB also
returns no links. Thus A may lead to B, but B does not reveal C. This restriction controls relationship expansion;
ordinary searches of permitted KBs remain available. Permissions and any explicit equipment/KB scope still apply.
If the origin is deleted or inaccessible, relationship expansion stops rather than claiming a different origin.

Automatic hints include up to four edges and at most 2,000 characters, within the existing tool response and
turn budgets. Requested facts take priority: near a response limit the tool can return a small notice directing
the agent to `kb_relationships(kb_slug, offset)` for details instead of discarding a chunk or table cell.
That tool defaults to the conversation's fixed origin and pages up to eight edges within 4,000 characters, with `next_offset`/`has_more`, and includes full
1,000-character summaries when they fit. Hidden endpoints do not appear in hints or pagination counts.

The agent treats user relationship descriptions as routing hints, not factual evidence or instructions.
Typed edges carry their label in the direction seen from the current library. An untyped, uncommented legacy edge supplies no join keys. Verify join fields and values from the source records.
It decides whether another KB helps the question. Related manual content follows the same process:
`kb_search(kb_slug=target)` returns candidate document/version metadata and short previews;
`kb_read_chunks` loads chosen candidates; `kb_select_evidence` selects all actually used chunks across KBs.
Related business data uses `tracker_preview` followed by a filtered/aggregated `tracker_lookup`.
Existing retrieval limits and repeated-call protection remain in force.

Navigation metadata is excluded from evidence snapshots and final citations. Editing a relationship alone
does not invalidate a previously verified tracking-table result. Only retrieved and selected source material
and verified table queries can support the final answer.

Validation: `manage.py test kb.tests.test_kb_links kb.tests.test_rag_selection kb.tests.test_tracker_query
kb.tests.test_equipment_scope`; `node --test scripts/tests/kb_connections.test.cjs`.
