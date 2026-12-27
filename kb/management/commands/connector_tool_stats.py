"""Local, value-free summaries of connector tool outcomes."""

from collections import Counter, defaultdict
from datetime import timedelta
import json

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from kb.connector_diagnostics import VERSION
from kb.models import ConnectorEvent


# Do not print arbitrary event strings. Even a tool name can be model-generated.
TOOLS = frozenset(
    """
    ask_user_questions configure_report_delivery get_current_time inspect_task_history get_report_site_address
    inspect_report_data preview_report_calculation preview_scheduled_report preview_triggered_report
    preview_engenie_digest search_api_docs read_api_documentation probe_api inspect_api_sample set_source_access
    inspect_connector_environment test_mapping show_data_preview preview_calculation browser_open browser_snapshot
    browser_action browser_network browser_read_response browser_extract test_browser_connector
    list_delivery_documents read_delivery_document list_mcp_tools probe_mcp preview_feed_timestamp
""".split()
)
CODES = frozenset(
    """
    UNKNOWN_TOOL API_AUTH_REQUIRED API_TEMPORARY API_RETRY_LIMIT API_UNAVAILABLE INVALID_QUERY
    INVALID_API_REQUEST INVALID_SOURCE_ACCESS MCP_STEP_FAILED INVALID_SAMPLE_PATH DETAIL_LINK_REQUIRED
    INVALID_PAGINATION INVALID_SCHEDULE UNAPPROVED_HEADER SAMPLE_REQUIRED UNMAPPED_FIELD RESOURCE_LIMIT
    INVALID_BROWSER_CAPTURE INVALID_RECORD_ID INVALID_MAPPING BROWSER_STEP_FAILED MISSING_CONDITION
    INVALID_REPORT INVALID_TOOL_INPUT
""".split()
)
PATHS = frozenset(
    """
    tool url query authentication.type steps[].arguments path spec.browser.output.detail.url_field
    spec.browser.output.next_selector spec.timezone spec.cron spec.header_env spec spec.body_fields
    spec.browser spec.browser.output spec.id_paths selector condition report.trigger.condition report arguments
""".split()
)


def _known(value, allowed):
    return value if isinstance(value, str) and value in allowed else "unknown"


def summarize(events):
    totals, errors = defaultdict(Counter), defaultdict(Counter)
    previous_job = None
    pending = {}
    legacy = 0
    for job, event in events:
        # Ordered by job, then event. No identifiers leave this function.
        if previous_job != job:
            pending.clear()
            previous_job = job
        details = event.get("details") if isinstance(event, dict) else None
        if (
            not isinstance(details, dict)
            or details.get("version") != VERSION
            or type(event.get("ok")) is not bool
        ):
            legacy += 1
            continue
        name = _known(event.get("tool"), TOOLS)
        counts = totals[name]
        ok = event["ok"]
        retry = details.get("retried") is True
        counts["calls"] += 1
        counts["retries"] += retry
        counts["first_calls"] += not retry
        counts["first_successes"] += ok and not retry
        counts["incomplete"] += ok and details.get("incomplete") is True
        counts["auto_corrected"] += details.get("auto_corrected") is True
        counts["blocked"] += details.get("repeat_blocked") is True
        counts["failures"] += not ok
        if not retry:
            pending.pop(name, None)
        if retry and name in pending:
            errors[pending[name]]["retries"] += 1
        if not ok:
            code = _known(details.get("error_code"), CODES)
            path = _known(details.get("path"), PATHS)
            errors[name, code, path]["failures"] += 1
            if name not in pending:
                counts["failure_sequences"] += 1
                pending[name] = name, code, path
        elif name in pending:
            errors[pending.pop(name)]["recovered"] += 1
            counts["recovered"] += 1
    tools = []
    for name, counts in sorted(totals.items()):

        def rate(n, d):
            return round(counts[n] / counts[d], 4) if counts[d] else None

        tools.append(
            dict(
                tool=name,
                **counts,
                first_success_rate=rate("first_successes", "first_calls"),
                recovery_rate=rate("recovered", "failure_sequences"),
            )
        )
    return {
        "version": VERSION,
        "unclassified_events": legacy,
        "tools": tools,
        "errors": [
            dict(tool=name, error_code=code, path=path, **counts)
            for (name, code, path), counts in sorted(errors.items())
        ],
    }


class Command(BaseCommand):
    help = "汇总自主任务工具的成功率、错误位置和恢复率。只统计本机事件，不导出调用参数或业务数据。"

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=7)
        parser.add_argument("--json", action="store_true")

    def handle(self, *args, **options):
        days = options["days"]
        if not 1 <= days <= 3660:
            raise CommandError("--days 必须在 1 到 3660 之间。")
        events = ConnectorEvent.objects.filter(
            kind="tool_end", created_at__gte=timezone.now() - timedelta(days=days)
        )
        result = summarize(
            events.order_by("job_id", "pk").values_list("job_id", "payload").iterator(chunk_size=500)
        )
        result["days"] = days
        if options["json"]:
            self.stdout.write(json.dumps(result, ensure_ascii=False))
            return
        self.stdout.write(
            f"最近 {days} 天 · 工具统计 v{VERSION} · 无可比记录 {result['unclassified_events']} 条"
        )
        for tool in result["tools"]:
            self.stdout.write(
                f"{tool['tool']}  调用 {tool['calls']}  首次成功 {tool['first_successes']}/{tool['first_calls']}  "
                f"重试 {tool['retries']}  恢复 {tool.get('recovered', 0)}/{tool.get('failure_sequences', 0)}  "
                f"自动规范 {tool['auto_corrected']}  重复拦截 {tool['blocked']}  覆盖不全 {tool['incomplete']}"
            )
        for error in result["errors"]:
            self.stdout.write(
                f"  {error['tool']}  {error['error_code']}  {error['path']}  失败 {error['failures']} 次"
            )
