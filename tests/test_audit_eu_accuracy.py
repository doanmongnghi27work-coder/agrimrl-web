import unittest
from datetime import date
from decimal import Decimal

import audit_eu_accuracy as audit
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


if __name__ == "__main__":
    unittest.main()
