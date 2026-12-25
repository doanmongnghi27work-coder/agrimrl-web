import datetime as dt
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

from eu_required_columns import RequiredDefaults
from import_eu_xml import document_publication


def spec(data_type="date", udt_name="date", default=None):
    return {"data_type": data_type, "udt_name": udt_name, "column_default": default}


class RequiredDateTests(unittest.TestCase):
    def make_defaults(self, **columns):
        for c in columns.values():
            c.update(is_nullable="NO", is_identity="NO", is_generated="NEVER")
        schema = SimpleNamespace(
            columns={"regulatory_documents": columns, "active_ingredients": {}, "mrl_records": {}},
            primary_key=("mrl_id",), enum_value=lambda table, column, value: value)
        return RequiredDefaults(schema, MagicMock(), dt.date(2026, 12, 25))

    def test_missing_publication_uses_effective_date(self):
        defaults = self.make_defaults(published_date=spec())
        effective = dt.date(2013, 4, 26)
        row = defaults.fill("regulatory_documents", {
            "document_number": "Reg. (EU) 2012/899",
            "published_date": None, "effective_date": effective,
        })
        self.assertEqual(row["published_date"], effective)
        self.assertEqual(row["effective_date"], effective)
        self.assertEqual(defaults.publication_fallbacks, 1)

    def test_future_effective_date_is_preserved(self):
        defaults = self.make_defaults(published_date=spec(default="CURRENT_DATE"))
        effective = dt.date(2027, 1, 29)
        row = defaults.fill("regulatory_documents", {
            "published_date": None, "effective_date": effective,
        })
        self.assertEqual(row["effective_date"], effective)
        self.assertEqual(row["published_date"], effective)

    def test_both_dates_missing(self):
        defaults = self.make_defaults(published_date=spec())
        row = defaults.fill("regulatory_documents", {"published_date": None, "effective_date": None})
        self.assertEqual(row["published_date"], dt.date(2026, 12, 25))
        self.assertIsNone(row["effective_date"])

    def test_real_publication_is_preserved(self):
        defaults = self.make_defaults(published_date=spec())
        published = dt.date(2012, 9, 28)
        row = defaults.fill("regulatory_documents", {"published_date": published})
        self.assertEqual(row["published_date"], published)
        self.assertEqual(defaults.publication_fallbacks, 0)

    def test_optional_xml_dates(self):
        self.assertIsNone(document_publication(ET.fromstring(
            "<Substances><entry_force>26/04/2013</entry_force></Substances>")))
        self.assertEqual(document_publication(ET.fromstring(
            "<Substances><publication_date>28/09/2012</publication_date></Substances>")),
            dt.date(2012, 9, 28))

    def test_unknown_required_field_fails_explicitly(self):
        defaults = self.make_defaults(unrecognized_id=spec("bigint", "int8"))
        with self.assertRaisesRegex(ValueError, "No safe fallback"):
            defaults.fill("regulatory_documents", {})


if __name__ == "__main__":
    unittest.main()
