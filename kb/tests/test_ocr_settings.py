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
        self.assertEqual(ocr_settings(), {"api_base": "http://localhost:8888/v1", "api_key": "", "model": "ATH-MaaS/OvisOCR3"})
        config = SiteConfig.get()
        config.ocr_api_base = "localhost:9000/v1/"
        config.ocr_api_key = "saved-test-key"
        config.ocr_model = "my-served-alias"
        config.save()
        self.assertEqual(ocr_settings(), {"api_base": "http://localhost:9000/v1", "api_key": "saved-test-key", "model": "my-served-alias"})

    def test_save_and_reload_preset_keeps_endpoint_key_and_model_together(self):
        config = SiteConfig.get()
        config.llm_model = "answer-model"
        config.save()
        result = self.post(site_settings, {
            "action": "preset_save", "category": "ocr", "preset_name": "Company OCR",
            "ocr_api_base": "http://localhost:9000/v1", "ocr_api_key": "preset-test-key", "ocr_model": "company-ovis",
        })
        self.assertTrue(result["ok"], result)
        preset = ConfigPreset.objects.get(category="ocr", name="Company OCR")
        self.assertEqual(preset.data, {"ocr_api_base": "http://localhost:9000/v1", "ocr_api_key": "preset-test-key", "ocr_model": "company-ovis"})
        config.refresh_from_db()
        self.assertEqual(config.llm_model, "answer-model")
        self.assertEqual(config.active_preset_ocr, "Company OCR")
        self.post(site_settings, {"action": "save", "category": "ocr", "ocr_model": "another-model"})
        result = self.post(site_settings, {"action": "preset_load", "preset_id": preset.id})
        self.assertTrue(result["ok"])
        self.assertEqual(ocr_settings()["model"], "company-ovis")

    @patch("kb.ocr_client.probe", return_value={"ok": True, "status": 200, "model": "company-ovis", "detail": "ready"})
    def test_connection_test_uses_the_saved_api_configuration(self, probe):
        config = SiteConfig.get()
        config.ocr_api_base, config.ocr_api_key, config.ocr_model = "http://localhost:9000/v1", "test-key", "company-ovis"
        config.save()
        result = self.post(settings_test, {"target": "ocr"})
        self.assertTrue(result["results"]["ocr"]["ok"])
        probe.assert_called_once_with("http://localhost:9000/v1", "test-key", "company-ovis")
