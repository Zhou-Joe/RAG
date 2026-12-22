"""The external OCR endpoint can be saved, tested, and switched through settings."""
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from kb.config import ocr_settings
from kb.models import ConfigPreset, SiteConfig
from kb.views import settings_test, site_settings


class OcrConfigurationTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user("ocr-admin", is_staff=True)

    def post(self, view, data):
        request = self.factory.post("/settings/", data, HTTP_ACCEPT="application/json")
        request.user = self.user
        return json.loads(view(request).content)

    @override_settings(OVISOCR_API_BASE="http://localhost:8888/v1", OVISOCR_API_KEY="", OVISOCR_MODEL="ATH-MaaS/OvisOCR3")
    def test_defaults_and_saved_values_use_the_same_effective_configuration(self):
        self.assertEqual(ocr_settings(), {"api_base": "http://localhost:8888/v1", "api_key": "", "model": "ATH-MaaS/OvisOCR3", "concurrency": 4})
        config = SiteConfig.get()
        config.ocr_api_base = "localhost:9000/v1/"
        config.ocr_api_key = "saved-test-key"
        config.ocr_model = "my-served-alias"
        config.save()
        self.assertEqual(ocr_settings(), {"api_base": "http://localhost:9000/v1", "api_key": "saved-test-key", "model": "my-served-alias", "concurrency": 4})

    def test_save_and_reload_preset_keeps_endpoint_key_and_model_together(self):
        config = SiteConfig.get()
        config.llm_model = "answer-model"
        config.save()
        result = self.post(site_settings, {
            "action": "preset_save", "category": "ocr", "preset_name": "Company OCR",
            "ocr_api_base": "http://localhost:9000/v1", "ocr_api_key": "preset-test-key", "ocr_model": "company-ovis", "ocr_concurrency": "2",
        })
        self.assertTrue(result["ok"], result)
        preset = ConfigPreset.objects.get(category="ocr", name="Company OCR")
        self.assertEqual(preset.data, {"ocr_api_base": "http://localhost:9000/v1", "ocr_api_key": "preset-test-key", "ocr_model": "company-ovis", "ocr_concurrency": 2})
        config.refresh_from_db()
        self.assertEqual(config.llm_model, "answer-model")
        self.assertEqual(config.active_preset_ocr, "Company OCR")
        self.post(site_settings, {"action": "save", "category": "ocr", "ocr_model": "another-model"})
        result = self.post(site_settings, {"action": "preset_load", "preset_id": preset.id})
        self.assertTrue(result["ok"])
        self.assertEqual(ocr_settings()["model"], "company-ovis")
        self.assertEqual(ocr_settings()["concurrency"], 2)

    @patch("kb.ocr_client.probe", return_value={"ok": True, "status": 200, "model": "company-ovis", "detail": "ready"})
    def test_connection_test_uses_the_saved_api_configuration(self, probe):
        config = SiteConfig.get()
        config.ocr_api_base, config.ocr_api_key, config.ocr_model = "http://localhost:9000/v1", "test-key", "company-ovis"
        config.save()
        result = self.post(settings_test, {"target": "ocr"})
        self.assertTrue(result["results"]["ocr"]["ok"])
        probe.assert_called_once_with("http://localhost:9000/v1", "test-key", "company-ovis")

    @override_settings(OVISOCR_API_KEY="ovis-env", OVISOCR_MODEL="ATH-MaaS/OvisOCR3")
    def test_save_inactive_switch_and_restore_legacy_preset_without_leaking_a_key(self):
        old = ConfigPreset.objects.create(category="ocr", name="Original", data={
            "ocr_api_base": "https://old.test/v1", "ocr_api_key": "ovis-only"})
        self.post(site_settings, {"action": "preset_load", "preset_id": old.id})
        before = ocr_settings()
        draft = {"action": "ocr_preset_create", "category": "ocr", "preset_name": "Paddle",
                 "ocr_api_base": "https://paddle.test/v1", "ocr_api_key": "", "ocr_model": "PaddleOCR-VL-1.8", "ocr_concurrency": "6"}
        saved = self.post(site_settings, draft)
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(before, ocr_settings())
        self.assertEqual(SiteConfig.get().active_preset_ocr, "Original")
        self.assertFalse(self.post(site_settings, draft)["ok"])
        self.assertFalse(self.post(site_settings, dict(draft, action="preset_save", preset_name="Original"))["ok"])
        self.assertFalse(self.post(site_settings, dict(draft, preset_name="Invalid", ocr_api_base=""))["ok"])
        self.assertTrue(self.post(site_settings, {"action": "preset_load", "preset_id": saved["preset_id"]})["ok"])
        self.assertEqual(ocr_settings(), {"api_base": "https://paddle.test/v1", "api_key": "",
                                          "model": "PaddleOCR-VL-1.8", "concurrency": 6})
        self.post(site_settings, {"action": "preset_load", "preset_id": old.id})
        self.assertEqual(before, ocr_settings())

    def test_draft_cannot_override_remote_policy_or_save_anything(self):
        config = SiteConfig.get()
        config.all_remote_apis_enabled = False
        config.save()
        before = ocr_settings()
        with patch("kb.ocr_client._probe") as backend:
            result = self.post(site_settings, {"action": "ocr_preset_test", "ocr_api_base": "https://remote.test/v1"})
            self.assertFalse(result["ok"])
            backend.assert_not_called()
        self.assertFalse(ConfigPreset.objects.filter(category="ocr").exists())
        self.assertEqual(ocr_settings(), before)

    def test_invalid_concurrency_does_not_modify_the_service_or_create_a_preset(self):
        before = ocr_settings()
        for value in ("0", "9", "2.5", "-1", "oops"):
            result = self.post(site_settings, {"action": "preset_save", "category": "ocr",
                                               "preset_name": "Bad", "ocr_concurrency": value})
            self.assertFalse(result["ok"], result)
        self.assertEqual(ocr_settings(), before)
        self.assertFalse(ConfigPreset.objects.filter(category="ocr").exists())
