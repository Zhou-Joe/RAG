"""An existing installation keeps parser credentials and named presets on upgrade."""
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class OcrSettingsUpgradeTests(TransactionTestCase):
    def test_existing_parser_settings_and_presets_survive_upgrade(self):
        before = [("kb", "0062_knowledgebase_shared_departments")]
        after = [("kb", "0063_ovisocr3")]
        executor = MigrationExecutor(connection)
        executor.migrate(before)
        old = executor.loader.project_state(before).apps
        old.get_model("kb", "SiteConfig").objects.create(
            mineru_api_base="http://gpu.internal:8888", mineru_api_key="saved-test-key",
            active_preset_mineru="Company parser", llm_model="unchanged-answer-model",
        )
        old.get_model("kb", "ConfigPreset").objects.create(
            name="Company parser", category="mineru",
            data={"mineru_api_base": "http://gpu.internal:8888", "mineru_api_key": "preset-test-key"},
        )
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(after)
            new = executor.loader.project_state(after).apps
            config = new.get_model("kb", "SiteConfig").objects.get()
            self.assertEqual(config.ocr_api_base, "http://gpu.internal:8888")
            self.assertEqual(config.ocr_api_key, "saved-test-key")
            self.assertEqual(config.active_preset_ocr, "Company parser")
            self.assertEqual(config.ocr_model, "")
            self.assertEqual(config.llm_model, "unchanged-answer-model")
            preset = new.get_model("kb", "ConfigPreset").objects.get(name="Company parser")
            self.assertEqual(preset.category, "ocr")
            self.assertEqual(preset.data, {"ocr_api_base": "http://gpu.internal:8888", "ocr_api_key": "preset-test-key"})
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())
