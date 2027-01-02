import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import MagicMock, patch

import audit_eu_accuracy as audit
import import_mrl_excel
from db_helper import make_slug


class EuAuditAccuracyTests(unittest.TestCase):
    def test_json_false_is_not_truthy_lod(self):
        self.assertFalse(audit.parse_bool(False))
        self.assertFalse(audit.parse_bool("false"))
        self.assertFalse(audit.parse_bool("0"))
        self.assertTrue(audit.parse_bool("true"))

    def test_pair_compares_value_lod_document_and_date(self):
        valid_from = date(2025, 6, 1)
        render = {
            "current_mrl": 0.1,
            "is_lod": "false",
            "valid_from": "2025-06-01",
            "document": {"number": "Reg. (EU) 2025/1234"},
        }
        neon = (Decimal("0.10000"), False, "Reg. (EU) 2025/1234", valid_from)
        self.assertTrue(audit.pair_matches(
            neon, render, Decimal("0.1"), False, "Reg. (EU) 2025/1234", valid_from))
        self.assertFalse(audit.pair_matches(
            neon, render, Decimal("0.1"), False, "Reg. (EU) 2025/9999", valid_from))

    def test_long_residue_name_uses_importer_slug(self):
        name = "Abamectin (sum of avermectin B1a, avermectin B1b and delta-8,9 isomer of avermectin B1a, expressed as avermectin B1a)"
        slug = make_slug(name)
        self.assertLessEqual(len(slug), 90)
        self.assertRegex(slug, r"-[0-9a-f]{8}$")

    def test_neon_lookup_accepts_lime_alias_and_sum_name_variants(self):
        cur = MagicMock()
        cur.fetchone.return_value = (Decimal("0.9"), False, "Reg. (EU) 2025/1234", date(2025, 1, 1))
        row = audit.neon_value(cur, "Lime", "Azinphos-ethyl (sum of residues)",
                               "Reg. (EU) 2025/1234", date(2025, 1, 1))
        self.assertEqual(row[0], Decimal("0.9"))
        query, params = cur.execute.call_args.args
        self.assertIn("regexp_replace(trim(c.name_en)", query)
        self.assertIn("ai.aliases::text", query)
        self.assertEqual(params[0], "Lime")
        self.assertIn(make_slug("Azinphos-ethyl"), params[1])

    def test_render_json_retries_timeout_with_sixty_second_timeout(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true}'
        with patch("import_mrl_excel.urlopen", side_effect=[TimeoutError(), response]) as request, \
             patch("import_mrl_excel.time.sleep") as sleep:
            self.assertEqual(import_mrl_excel.render_json("https://example.test/health"), {"ok": True})
        self.assertEqual([call.kwargs["timeout"] for call in request.call_args_list], [60, 60])
        sleep.assert_called_once_with(1)

    def test_audit_json_retries_timeout_with_sixty_second_timeout(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true}'
        with patch("urllib.request.urlopen", side_effect=[TimeoutError(), response]) as request, \
             patch.object(audit.time, "sleep") as sleep:
            self.assertEqual(audit.get_json("https://example.test/stats"), {"ok": True})
        self.assertEqual([call.kwargs["timeout"] for call in request.call_args_list], [60, 60])
        sleep.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
