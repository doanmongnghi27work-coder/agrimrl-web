import io
import tempfile
import unittest
import zipfile
from decimal import Decimal
from pathlib import Path

import import_eu_xml as eu


class EuXmlTests(unittest.TestCase):
    def test_values(self):
        for text in ("0.01*", "0,01 LOD", "0.01 LOQ", "<0.01", "0.01 (*)"):
            self.assertEqual(eu.parse_mrl(text), (Decimal("0.01"), True))
        self.assertEqual(eu.parse_mrl("2"), (Decimal("2"), False))
        self.assertIsNone(eu.parse_mrl("No MRL Required"))
        self.assertEqual(eu.ingredient_name("Thiophanate-methyl  (R)"), "Thiophanate-methyl")
        self.assertEqual(eu.document_info("Reg. (EU) 2026/1546")[0], "Reg. (EU) 2026/1546")
        self.assertEqual(eu.document_info("Reg. (EC) No 149/2008")[0], "Reg. (EC) No 149/2008")
        self.assertEqual(eu.document_info("Reg.(EU) 2021/1864")[0], "Reg. (EU) 2021/1864")

    def test_zip_and_dated_change(self):
        xml = b"""<Pesticides><Substances><Name>Example</Name>
        <entry_force>01/01/2025</entry_force><directive>Reg. (EU) 2024/1234</directive>
        <Product><Product_code>0163030</Product_code><MRL>0.1*</MRL>
        <ApplicationDate>01/01/2025</ApplicationDate>
        <MRL_ft><Footnotes_MRL>note</Footnotes_MRL><NewMRL>0.02</NewMRL>
        <ApplicationDate>2027-01-29 00:00:00</ApplicationDate></MRL_ft></Product>
        </Substances></Pesticides>"""
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.zip"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("sample.xml", xml)
            rows = []
            for _, stream in eu.xml_streams(path):
                rows.extend(eu.iter_records(stream))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["mrl"], (Decimal("0.02"), False))
            self.assertEqual(str(rows[1]["valid_from"]), "2027-01-29")
            self.assertEqual(rows[0]["notes"], "note")

    def test_real_export(self):
        with open("data/eu_mrl1.xml", "rb") as stream:
            rows = eu.iter_records(stream)
            first = next(rows)
            self.assertTrue(first["name"])
            self.assertEqual(first["code"], "0100000")
            self.assertIsNotNone(first["mrl"])
            self.assertIsNotNone(first["document"])
            rows.close()

    def test_mango_supplement(self):
        rows = [row for _, records in eu.iter_sources([]) for row in records]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["code"] == "0163030" for row in rows))
        self.assertTrue(all(str(row["valid_from"]) == "2027-01-29" for row in rows))


if __name__ == "__main__":
    unittest.main()
