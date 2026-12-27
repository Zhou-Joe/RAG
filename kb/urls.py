"""kb app URL 配置。"""
from django.contrib.auth.decorators import login_required
from django.urls import path, register_converter
from django.urls.converters import SlugConverter

from . import team, restore, graph_views, hierarchy_views, feed_views, connector_views, tracker_analysis_views, feed_kb_views, kb_link_views, pin_views, views

from . import sharepoint_views, local_folders, report_views, tracker_delivery_views, analysis_exports, desktop, palette_views
from . import catalog_groups, desktop_reports, original_table_views, document_folders
from . import chat_automation, digest_design_views, digest_library_views
from . import tracker_field_design, tracker_layout, tracker_sheet_views, tracker_reference_views
from . import teams_owner_views, drawing_views, archive_views, source_focus

class LibrarySlugConverter(SlugConverter):
    """兼容已有库按模型约束保存的中文标识。"""
    regex = r"[-\w]+"


register_converter(LibrarySlugConverter, "kbslug")
app_name = "kb"

urlpatterns = [
    path("manage/<kbslug:slug>/archive/", archive_views.home, name="archive"),
    path("tracker/subtable/suggest/", tracker_sheet_views.suggest_subtable, name="subtable_suggest"),
    path("sharepoint/preview/", sharepoint_views.preview, name="sharepoint_preview"),
    path("local-folders/sync/", local_folders.sync, name="local_folder_sync"),
    path("manage/<kbslug:slug>/sharepoint/", sharepoint_views.settings, name="sharepoint_settings"),
    path("manage/<kbslug:slug>/sharepoint/preview/", sharepoint_views.preview, name="sharepoint_test"),
    path("manage/<kbslug:slug>/sharepoint/activity/", sharepoint_views.activity, name="sharepoint_activity"),
    path('desktop/libraries/', desktop.libraries, name='desktop_libraries'),
    path('desktop/reports/', desktop_reports.inbox, name='desktop_reports'),
    path('desktop/reports/updates/', desktop_reports.updates, name='desktop_report_updates'),
    path('desktop/reports/<int:notice_id>/', desktop_reports.inbox, name='desktop_report'),
    path('desktop/reports/<int:notice_id>/files/<str:file_format>/', desktop_reports.attachment, name='desktop_report_file'),
    path('desktop/progress/', desktop.progress, name='desktop_progress'),
    path('desktop/<slug:slug>/upload/<uuid:key>/', desktop.upload, name='desktop_upload'),
    path('desktop/<slug:slug>/record/<uuid:key>/', desktop.upload, {'grouped': True}, name='desktop_record'),
    path('desktop/<slug:slug>/retry/<uuid:key>/', desktop.retry, name='desktop_retry'),
    path('analysis/files/<str:token>/', analysis_exports.download_file, name='analysis_file'),
    path('feeds/<uuid:feed_id>/report/schedule/',report_views.schedule_control,name='report_schedule_control'),
    path('feeds/<uuid:feed_id>/report/settings/',report_views.configuration,name='report_configuration'),
    path('feeds/<uuid:feed_id>/report/configure/',report_views.configure,name='report_configure'),
    path('feeds/reports/<uuid:job_id>/test/',report_views.test_send,name='report_test'),
    path('feeds/reports/<uuid:job_id>/preview.xlsx',report_views.preview_download,name='report_preview_download'),
    path('reports/download/<str:token>/',report_views.public_download,name='report_public_download'),
    path('feeds/builder/',connector_views.index,name='connector_builder'),
    path('reports/digest/', tracker_delivery_views.digest_start, name='digest_start'),
    path('reports/digest/libraries/', digest_library_views.index, name='digest_libraries'),
    path('reports/digest/libraries/design/documents/', digest_design_views.documents, name='digest_design_documents'),
    path('reports/digest/libraries/design/', digest_design_views.designer, name='digest_design_new'),
    path('reports/digest/libraries/design/<uuid:draft_id>/', digest_design_views.designer, name='digest_design_draft'),
    path('reports/digest/libraries/<uuid:plan_id>/design/', digest_design_views.designer, name='digest_design_edit'),
    path('reports/digest/libraries/<uuid:plan_id>/', digest_library_views.detail, name='digest_library_plan'),
    path('feeds/builder/mcp-connections/',connector_views.mcp_connections,name='mcp_connections'),
    path('feeds/builder/create/',connector_views.create,name='connector_create'),
    path('feeds/builder/resume/',connector_views.resume,name='connector_resume'),
    path('feeds/builder/clear-context/',connector_views.clear_context,name='connector_clear_context'),
    path('feeds/builder/forget/',connector_views.forget,name='connector_forget'),
    path('feeds/builder/test-auth/',connector_views.test_auth,name='connector_test_auth'),
    path('feeds/builder/<uuid:job_id>/',connector_views.status,name='connector_status'),
    path('feeds/builder/<uuid:job_id>/thread/',connector_views.thread,name='connector_thread'),
    path('feeds/builder/<uuid:job_id>/download/',connector_views.download,name='connector_download'),
    path('feeds/builder/<uuid:job_id>/enable/',connector_views.enable,name='connector_enable'),
    path('feeds/builder/<uuid:job_id>/credentials/',connector_views.credentials,name='connector_credentials'),
    path('feeds/builder/<uuid:job_id>/cancel/',connector_views.cancel,name='connector_cancel'),
    path('feeds/builder/<uuid:job_id>/refine/',connector_views.refine,name='connector_refine'),
    path('feeds/builder/<uuid:job_id>/browser.png',connector_views.browser_preview,name='connector_browser_preview'),
    path('feeds/',feed_views.index,name='feeds'),
    path('feeds/state/',feed_views.state,name='feed_state'),
    path('feeds/action/',feed_views.action,name='feed_action'),
    path('feeds/kit.zip',feed_views.kit,name='feed_kit'),
    path('api/feeds/<uuid:feed_id>/ingest/',feed_views.ingest,name='feed_ingest'),
    path('api/feeds/<uuid:feed_id>/runs/<uuid:run_id>/',feed_views.run_status,name='feed_run_status'),
    path("graph/", kb_link_views.graph_home, name="graph"),
    path("graph/connections/", kb_link_views.connections, {"managed_only": False}, name="graph_connections"),
    path("graph/suggestions/<kbslug:slug>/", kb_link_views.suggestions, name="graph_suggestions"),
    path("graph/documents/", graph_views.graph_view, name="graph_documents"),
    path("graph/action/", graph_views.graph_action, name="graph_action"),
    path("graph/extraction/<int:job_id>/events/", graph_views.graph_events, name="graph_events"),
    path("graph/fact/<str:relation_id>/", graph_views.graph_fact, name="graph_fact"),
    path("graph/structure/", hierarchy_views.structure, name="knowledge_structure"),
    path("graph/structure/action/", hierarchy_views.action, name="knowledge_action"),
    path("graph/relation/<int:relation_id>/", graph_views.graph_relation, name="graph_relation"),
    # 知识库管理（共享库管理员或个人库创建者）
    path("manage/", views.manage_list, name="manage_list"),
    path("manage/<kbslug:slug>/team/", team.settings_view, name="team_settings"),
    path("catalog/groups/new/", catalog_groups.save_group, name="group_create"),
    path("catalog/groups/<int:pk>/", catalog_groups.save_group, name="group_edit"),
    path("manage/<kbslug:slug>/pin/", pin_views.kb_pin, name="kb_pin"),
    path("manage/connections/state/", kb_link_views.connections, name="kb_connections"),
    path("manage/<kbslug:slug>/", views.manage_detail, name="manage_detail"),
    path("manage/<kbslug:slug>/document-folders/", document_folders.manage, name="document_folders"),
    path("manage/<kbslug:slug>/drawings/", drawing_views.register, name="drawings"),
    path("manage/<kbslug:slug>/drawings/<int:pk>/", drawing_views.detail, name="drawing_detail"),
    path("manage/<kbslug:slug>/drawings/<int:pk>/source/", drawing_views.source, name="drawing_source"),
    path("manage/<kbslug:slug>/drawings/<int:pk>/review/", drawing_views.review, name="drawing_review"),
    path("manage/<kbslug:slug>/analysis/", feed_kb_views.analysis_page, name="kb_analysis"),
    path("manage/<kbslug:slug>/analysis/original/", original_table_views.original, name="kb_original_table"),
    path("manage/<kbslug:slug>/analysis/data/", feed_kb_views.analysis_data, name="kb_analysis_data"),
    path("manage/<kbslug:slug>/feed-data/", feed_kb_views.feed_data, name="feed_kb_data"),
    path("manage/<kbslug:slug>/tracker-data/", feed_kb_views.tracker_data, name="tracker_kb_data"),
    path("manage/<kbslug:slug>/tracker/", views.tracker_view, name="tracker"),
    path("manage/<kbslug:slug>/tracker/field-design/", tracker_field_design.design, name="tracker_field_design"),
    path("manage/<kbslug:slug>/tracker/trace/", views.tracker_trace, name="tracker_trace"),
    path("manage/<kbslug:slug>/tracker/history/", views.tracker_trace, {"page":True}, name="tracker_history"),
    path("tracker/reference-sources/", tracker_reference_views.reference_options, name="tracker_reference_options"),
    path("manage/<kbslug:slug>/tracker/layout/", tracker_layout.preferences, name="tracker_layout"),
    path("manage/<kbslug:slug>/tracker/sheets/", tracker_sheet_views.sheets, name="tracker_sheets"),
    path("manage/<kbslug:slug>/tracker/delivery/", tracker_delivery_views.page, name="tracker_delivery"),
    path("manage/<kbslug:slug>/tracker/delivery/<uuid:plan_id>/", tracker_delivery_views.action, name="tracker_delivery_action"),
    path("manage/<kbslug:slug>/tracker/delivery/<uuid:plan_id>/delete/", tracker_delivery_views.delete, name="tracker_delivery_delete"),
    path("manage/<kbslug:slug>/tracker/delivery/<uuid:plan_id>/activity/", tracker_delivery_views.activity, name="tracker_delivery_activity"),
    path("manage/<kbslug:slug>/tracker/analysis/", tracker_analysis_views.tracker_analysis, name="tracker_analysis"),
    path("manage/<kbslug:slug>/delete/", views.manage_delete, name="manage_delete"),
    path("manage/<kbslug:slug>/rename/", views.kb_rename, name="kb_rename"),
    path("manage/<kbslug:slug>/documents/descriptions/", views.doc_descriptions_batch, name="doc_descriptions_batch"),
    path("manage/<kbslug:slug>/description/draft/", views.kb_description_draft, name="kb_description_draft"),
    path("manage/<kbslug:slug>/doc/<uuid:doc_id>/availability/", views.doc_availability, name="doc_availability"),
    path("manage/<kbslug:slug>/doc/<uuid:doc_id>/desc/", views.doc_desc_update, name="doc_desc_update"),
    path("manage/<kbslug:slug>/doc/<uuid:doc_id>/page-embed/", views.doc_page_embed, name="doc_page_embed"),
    path("manage/<kbslug:slug>/doc/<uuid:doc_id>/spreadsheet-mode/", views.doc_spreadsheet_mode, name="doc_spreadsheet_mode"),
    path("manage/<kbslug:slug>/doc/<uuid:doc_id>/retry/", views.doc_retry, name="doc_retry"),
    path("manage/<kbslug:slug>/doc/<uuid:doc_id>/delete/", views.doc_delete, name="doc_delete"),
    path("manage/<kbslug:slug>/status/", views.doc_status_api, name="doc_status"),

    # 文档查看（所有登录用户）
    path("doc/<uuid:doc_id>/focus/", source_focus.preview, name="source_focus"),
    path("doc/<uuid:doc_id>/html/", views.document_html, name="document_html"),
    # 文档查看页右侧的原文页（0 基页码）
    path("doc/<uuid:doc_id>/page/<int:number>.jpg", views.document_page, name="document_page"),
    path("doc/<uuid:doc_id>/page/<int:number>/boxes/", views.document_page_boxes, name="document_page_boxes"),
    path("doc/<uuid:doc_id>/slices/", views.document_slices, name="document_slices"),
    path("doc/<uuid:doc_id>/img/<str:name>", views.doc_image, name="doc_image"),

    # 证据面板（chunk 级定位：预览 JSON + 原 PDF 页渲染 PNG）
    path("evidence/<str:chunk_id>/preview/", views.evidence_preview, name="evidence_preview"),
    path("evidence/<str:chunk_id>/page.png", views.evidence_page_png, name="evidence_page"),

    # 站点配置（仅 staff）
    path("settings/", views.site_settings, name="settings"),
    path("restore/", restore.restore_view, name="restore"),
    path("settings/test/", views.settings_test, name="settings_test"),
    path("settings/usage/", views.usage_report, name="settings_usage"),
    # Teams 本人账号通道（平台接法）：登录、选要监听的聊天
    path("settings/teams-owner/", teams_owner_views.page, name="teams_owner"),
    path("settings/teams-owner/api/", teams_owner_views.api, name="teams_owner_api"),
    path("eval/", views.eval_panel, name="eval_panel"),

    path("conv/<str:thread_id>/stop/", views.conversation_stop, name="conv_stop"),

    path("conv/states/", views.conversation_states, name="conv_states"),
    path("conv/<str:thread_id>/read/", views.conversation_read, name="conv_read"),

    # 会话历史
    path("conv/clear/", views.conversation_clear, name="conv_clear"),
    path("conv/<str:thread_id>/messages/", views.conversation_messages, name="conv_messages"),
    path("conv/<str:thread_id>/delete/", views.conversation_delete, name="conv_delete"),

    # 综合搜索（结构化跨表关联 + 手册全文）
    path("search/", views.search_view, name="search"),

    # 旧图纸关联地址（跳转至综合搜索）
    path("assets/", views.asset_lookup, name="asset_lookup"),

    # 命令面板候选数据（Ctrl/⌘ K）
    path("palette/", palette_views.palette, name="palette"),

    # 问答页面（所有登录用户）
    path("ask/", views.ask, name="ask"),
    path("chat/automations/", chat_automation.recent, name="chat_automations"),
    path("chat/automations/<int:answer_id>/<uuid:draft_id>/delivery/",
         chat_automation.delivery_preview, name="chat_collection_delivery"),
    path("stream/", views.chat_stream, name="stream"),
    path("chat/attachments/<uuid:attachment_id>/", views.chat_attachment, name="chat_attachment"),

    # 浏览器沙箱执行结果回报（write_analysis 自修复回路）
    path("analysis/report/", views.analysis_report, name="analysis_report"),

    # 默认入口 → 问答页
    path("", views.index, name="index"),
]
