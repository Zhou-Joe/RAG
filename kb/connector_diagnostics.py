"""Actionable model feedback, with a separate value-free activity summary."""

VERSION = 1

_MAPPING = {"test_browser_connector", "test_mapping", "show_data_preview"}


def _failure(name, args, result, tools):
    """All paths and codes here are constants, never user data or remote field names."""
    message = str(result.get("error", ""))
    status = result.get("status")
    if name not in tools:
        return "UNKNOWN_TOOL", "tool", False, "只使用当前工具列表中的工具。"
    if name == "probe_api":
        if status in (401, 403):
            return "API_AUTH_REQUIRED", "url", False, "检查本轮已保存的授权与来源，凭据更新后再探测。"
        if status in (408, 425, 429) or isinstance(status, int) and status >= 500 or "retry_after" in result:
            return "API_TEMPORARY", "url", True, "遵守 retry_after，限次重试同一只读请求，无需改动字段映射。"
        if "连续三次" in message:
            return "API_RETRY_LIMIT", "url", False, "本轮已达到重试次数，请保留参数并稍后重试。"
        if "超时" in message or "连接" in message or "解析失败" in message or "中断" in message:
            return "API_UNAVAILABLE", "url", True, "网络异常，稍后限次重试同一只读请求。"
        if "query" in message:
            return "INVALID_QUERY", "query", False, "仅传实际非认证查询参数，认证由来源设置提供。"
        return "INVALID_API_REQUEST", "url", False, "按已确认的接口文档核对地址、请求方式及请求体。"
    if name == "set_source_access":
        return (
            "INVALID_SOURCE_ACCESS",
            "authentication.type",
            False,
            "检查来源授权及 authentication.type，不要把密钥写入映射。",
        )
    if name == "probe_mcp":
        return (
            "MCP_STEP_FAILED",
            "steps[].arguments",
            False,
            "用 list_mcp_tools 核对已授权工具、inputSchema 和前一步的结果路径。",
        )
    if name == "inspect_api_sample":
        return "INVALID_SAMPLE_PATH", "path", False, "核对试采记录的实际 JSON Pointer，缺样本时重新试采。"
    if name in _MAPPING:
        if "url_field" in message or "详情链接" in message:
            return (
                "DETAIL_LINK_REQUIRED",
                "spec.browser.output.detail.url_field",
                False,
                "从列表的实际链接字段中选择 url_field。仅 DOM 允许改用 click_selector。",
            )
        if any(s in message for s in ("翻页", "分页", "next_selector", "max_pages")):
            return (
                "INVALID_PAGINATION",
                "spec.browser.output.next_selector",
                False,
                "核对下一页按钮、页数上限和每页唯一的新响应，无法区分时改用 DOM 翻页。",
            )
        if "cron" in message.lower() or "时区" in message:
            return (
                "INVALID_SCHEDULE",
                "spec.timezone" if "时区" in message else "spec.cron",
                False,
                "按用户指定的采集时间填写五字段 cron 和 IANA 时区。",
            )
        if "请求头" in message:
            return (
                "UNAPPROVED_HEADER",
                "spec.header_env",
                False,
                "省略 header_env，沿用已授权来源的绑定。新认证需要用户提供。",
            )
        if any(
            s in message
            for s in ("尚无响应样例", "重新试采", "已读取样例不一致", "先调用 test_browser_connector")
        ):
            probe = (
                "probe_mcp"
                if "probe_mcp" in tools
                else ("test_browser_connector" if "test_browser_connector" in message else "probe_api")
            )
            return "SAMPLE_REQUIRED", "spec", False, "使用 " + probe + " 对当前配置重新试采后再验证。"
        if "字段路径" in message or "API 响应缺少字段" in message:
            return (
                "UNMAPPED_FIELD",
                "spec.body_fields",
                False,
                "通过 inspect_api_sample 查看真实路径。正文路径相对每一条记录。",
            )
        if "采集上限" in message:
            return (
                "RESOURCE_LIMIT",
                "spec.browser",
                False,
                "使用 render:auto 或 html，仅在必要时加载动态脚本。",
            )
        if name == "test_browser_connector":
            return "INVALID_BROWSER_CAPTURE", "spec.browser.output", False, "核对实际页面、选择器和取数模式。"
        if "id_paths" in message or "稳定 ID" in message:
            return "INVALID_RECORD_ID", "spec.id_paths", False, "核对每条记录的真实稳定 ID 字段。"
        return "INVALID_MAPPING", "spec", False, "根据样本修正映射，保留已验证的字段和来源。"
    if name.startswith("browser_"):
        return "BROWSER_STEP_FAILED", "selector", False, "刷新页面观察结果，根据实际结构选择元素。"
    if name.startswith("preview_") and "report" in args:
        if "触发条件" in message or result.get("missing_fields") == ["condition"]:
            path = "condition" if name == "preview_triggered_report" else "report.trigger.condition"
            return (
                "MISSING_CONDITION",
                path,
                False,
                (
                    "filters 只筛选行。定时发送请省略 trigger，保留 filters。仅明确命中才发时使用 "
                    'preview_triggered_report，按用户要求传 condition，例如 {"metric":"row_count","op":"gte","value":1}。'
                ),
            )
        return "INVALID_REPORT", "report", False, "核对报告的实际字段、范围、计算及发送计划。"
    return "INVALID_TOOL_INPUT", "arguments", False, "按本工具的参数说明和错误提示修正后再试。"


def diagnose(name, args, result, tools):
    code, path, retryable, correction = _failure(name, args, result, tools)
    feedback = {**result, "error_code": code, "path": path, "retryable": retryable}
    if not feedback.get("correction") or feedback.get("error_type") == "configuration_or_capture":
        feedback["correction"] = correction
    if code == "UNKNOWN_TOOL":
        feedback["available_tools"] = sorted(tools)
    return feedback


def activity(result, *, failed, retried, corrected):
    """Keep response excerpts, selectors, user content and URLs out of tool_end."""
    details = {
        "version": VERSION,
        "retried": retried,
        "auto_corrected": corrected,
        "repeat_blocked": bool(result.get("repeat_blocked")),
    }
    coverage = result.get("coverage") or result.get("field_coverage")
    if isinstance(coverage, list):
        details["incomplete"] = any(
            isinstance(row, dict)
            and type(row.get("present")) is int
            and type(row.get("total")) is int
            and row["present"] < row["total"]
            for row in coverage
        )
    if failed:
        details.update({key: result[key] for key in ("error_code", "path", "retryable")})
    return details
