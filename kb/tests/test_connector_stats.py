from io import StringIO
import json

from django.core.management import call_command
from django.test import TestCase

from kb.connector_diagnostics import activity
from kb.models import ConnectorDraft, ConnectorEvent


class ConnectorStatsTests(TestCase):
    def test_only_approved_categories_are_exported(self):
        job = ConnectorDraft.objects.create(prompt="secret")

        def log(data, *, tool="test_mapping", failed=False, retry=False):
            fields = {**data, "retryable": True} if failed else data
            details = activity(fields, failed=failed, retried=retry, corrected=retry)
            ConnectorEvent.objects.create(
                job=job,
                kind="tool_end",
                payload={
                    "tool": tool,
                    "ok": not failed,
                    "details": details,
                    "message": "secret response",
                },
            )

        error = {"error_code": "UNMAPPED_FIELD", "path": "spec.body_fields"}
        log(error, failed=True)
        log({**error, "repeat_blocked": True}, failed=True, retry=True)
        log({"field_coverage": [{"label": "secret", "present": 1, "total": 2}]}, retry=True)
        log({"error_code": "secret", "path": "secret"}, tool="secret", failed=True)
        ConnectorEvent.objects.create(job=job, kind="tool_end", payload={"details": "secret"})
        out = StringIO()
        call_command("connector_tool_stats", "--json", stdout=out)
        self.assertNotIn("secret", out.getvalue())
        self.assertNotIn(str(job.pk), out.getvalue())
        summary = json.loads(out.getvalue())
        self.assertEqual(summary["unclassified_events"], 1)
        metric = next(t for t in summary["tools"] if t["tool"] == "test_mapping")
        self.assertEqual((metric["blocked"], metric["retries"], metric["incomplete"]), (1, 2, 1))
        self.assertEqual((metric["first_success_rate"], metric["recovery_rate"]), (0, 1))
        self.assertEqual(summary["errors"][0]["recovered"], 1)
