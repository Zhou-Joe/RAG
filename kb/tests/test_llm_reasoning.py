"""Verify saved settings and the JSON posted to real local test endpoints."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fos_rag.isolated_model import call_model, read_model_config
from kb.config import llm_settings
from kb.models import ConfigPreset, REASONING_EFFORTS, SiteConfig
from kb.personal_services import Route, use_routes
from kb.tests.test_personal_services import inference_server


@override_settings(LLM_REASONING_EFFORT="", LLM_EXTRA_BODY={})
class ReasoningEffortTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user("admin-effort", is_staff=True)
        self.client.force_login(self.admin)
        self.url = reverse("kb:settings")

    def post(self, **data):
        return self.client.post(self.url, data, HTTP_X_REQUESTED_WITH="XMLHttpRequest").json()

    @override_settings(LLM_REASONING_EFFORT="low")
    def test_new_old_and_invalid_presets_and_inheritance(self):
        site = SiteConfig.get()
        for effort in REASONING_EFFORTS:
            self.assertTrue(self.post(action="preset_save", category="llm", preset_name="Production",
                                      llm_reasoning_effort=effort)["ok"])
            self.assertEqual(llm_settings()["reasoning_effort"], effort)
        live = ConfigPreset.objects.get()
        self.assertEqual(live.data["llm_reasoning_effort"], "max")
        self.assertFalse(self.post(action="preset_save", preset_name="Production", category="llm",
                                   llm_reasoning_effort="unsupported")["ok"])
        self.assertTrue(self.post(action="save", category="llm", llm_temperature="0.1")["ok"])
        self.assertEqual(llm_settings()["reasoning_effort"], "max")
        legacy = ConfigPreset.objects.create(name="Legacy", category="llm", data={"llm_model": "old-model"})
        self.assertTrue(self.post(action="preset_load", preset_id=legacy.pk)["ok"])
        site.refresh_from_db()
        self.assertEqual(site.llm_reasoning_effort, "")
        self.assertEqual(llm_settings()["reasoning_effort"], "low")
        self.assertTrue(self.post(action="preset_load", preset_id=live.pk)["ok"])
        self.assertEqual(llm_settings()["reasoning_effort"], "max")
        self.assertTrue(self.post(action="save", category="llm", llm_reasoning_effort="")["ok"])
        self.assertEqual(llm_settings()["reasoning_effort"], "low")

    def test_wire_values_for_chat_followup_qa_tracker_digest_isolated_analysis_and_probes(self):
        from accounts.services import _test
        from kb.agent import _get_llm
        from kb.qa_steps import build_llm
        from kb.report_digest import infer_digest
        from kb.tracker import _llm_invoke

        messages = [{"role": "user", "content": "Reply OK"}]
        with inference_server("OK") as endpoint, inference_server("OK") as personal:
            site = SiteConfig.objects.create(llm_base_url=endpoint.base + "/v1", llm_model="gpt-5-test")
            for effort in ["high", "none", ""]:
                with self.subTest(effort=effort):
                    site.llm_reasoning_effort = effort
                    site.save(update_fields=["llm_reasoning_effort"])
                    start = len(endpoint.calls)
                    cfg = llm_settings()
                    chat = _get_llm(cfg)
                    try:
                        list(chat.stream(messages))
                        chat.invoke([*messages, {"role": "assistant", "content": "OK"}, *messages])
                    finally:
                        chat.http_client.close()
                    build_llm(cfg).invoke(messages)
                    _llm_invoke("Reply OK")
                    for rows in (False, True):
                        self.assertEqual(infer_digest(messages, structured_rows=rows)[0], "OK")
                    self.assertEqual(call_model(read_model_config(), messages), "OK")
                    checked = self.client.post(reverse("kb:settings_test"), {"target": "llm"})
                    self.assertTrue(checked.json()["results"]["llm"]["ok"])
                    requests = endpoint.calls[start:]
                    self.assertEqual(len(requests), 8)
                    route = Route("llm", personal.base + "/v1", "personal", "test-key", True)
                    personal_start = len(personal.calls)
                    with use_routes({"llm": route}):
                        _test(route)
                        _llm_invoke("Reply OK")
                        infer_digest(messages, structured_rows=True)
                        # A failed personal request falls back with the same configured effort.
                        personal.failure = "unavailable"
                        try:
                            _llm_invoke("Reply OK")
                        finally:
                            personal.failure = ""
                    self.assertEqual(len(personal.calls) - personal_start, 4)
                    self.assertEqual(len(endpoint.calls) - start, 9)
                    for _, _, payload in [*endpoint.calls[start:], *personal.calls[personal_start:]]:
                        if effort:
                            self.assertEqual(payload["reasoning_effort"], effort)
                        else:
                            self.assertNotIn("reasoning_effort", payload)

    @override_settings(LLM_EXTRA_BODY={"reasoning_effort":"high", "enable_thinking":True})
    def test_legacy_local_extra_cannot_override_explicit_setting_or_leak_to_remote(self):
        from kb.config import answer_extra_body
        from kb.report_digest import _digest_request

        site = SiteConfig.objects.create(llm_base_url="http://127.0.0.1:1234/v1", llm_model="local-test")
        self.assertEqual(llm_settings()["reasoning_effort"], "high")
        site.llm_reasoning_effort = "none"
        site.save()
        cfg = read_model_config()
        self.assertEqual(answer_extra_body(cfg), {"enable_thinking":True})
        value = _digest_request(cfg, [{"role":"user","content":"OK"}])["payload"]
        self.assertEqual(value["reasoning_effort"], "none")
        site.llm_reasoning_effort = ""
        site.llm_remote_enabled = True
        site.save()
        self.assertEqual(llm_settings()["reasoning_effort"], "")
