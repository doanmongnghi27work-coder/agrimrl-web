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
        self.assertEqual(eu.ingredient_name("Thiophanate-methyl  (R)"), "Thiophanate-methyl (R)")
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
        self.assertEqual(len(rows), 27)
        self.assertEqual({row["code"] for row in rows},
                         {"0163030", "0163020", "0163080", "0110040", "0162030", "0162040",
                          "0110010", "0110020", "0162010"})
        self.assertTrue(all(str(row["valid_from"]) == "2027-01-29" for row in rows))
        exceptions = [row for row in rows if row["notes"]]
        self.assertEqual({(row["name"], row["code"]) for row in exceptions},
                         {("Carbendazim", code) for code in ("0163030", "0110010", "0110020", "0162010")})

    def test_annex_i_dragon_fruit_and_ethephon(self):
        self.assertEqual(eu.normalize_code("0162040"), "0162040")
        self.assertIn("dragon fruit", eu.EU_NAME_MAP["0162040"])
        self.assertNotIn("guava", eu.EU_NAME_MAP["0162040"])
        paths = eu.input_paths(["data/eu_mrl*.xml"])
        matches = []
        for path in paths:
            for _, stream in eu.xml_streams(path):
                matches.extend(row for row in eu.iter_records(stream)
                               if row["name"].startswith("Ethephon")
                               and row["code"] in {"0163080", "0163030", "0163020", "0110040", "0162030", "0162040"}
                               and row["document"] == "Reg. (EU) 2026/215")
        by_code = {row["code"]: row["mrl"] for row in matches}
        self.assertEqual(by_code["0163080"], (Decimal("1.5"), False))
        for code in ("0163030", "0163020", "0110040", "0162030", "0162040"):
            self.assertEqual(by_code[code], (Decimal("0.01"), True))

    def test_sub_cent_lod_precision(self):
        for value in ("0.001*", "0.002", "0,005*", "<0.001"):
            parsed = eu.parse_mrl(value)
            self.assertIsNotNone(parsed)
            self.assertLess(parsed[0], Decimal("0.01"))

    def test_group_inheritance_only_when_leaf_is_blank(self):
        group = {"name": "Ethephon (R)", "code": "0162000", "product_name": "Small inedible peel",
                 "mrl": (Decimal("0.01"), True), "document": "Reg. (EU) 2026/215",
                 "valid_from": __import__("datetime").date(2026, 8, 19), "residue": "Ethephon (R)", "notes": None}
        explicit = dict(group, code="0162030", product_name="Passionfruits/maracujas",
                        mrl=(Decimal("0.2"), False))
        inherited = eu.inherit_missing_leaf_rows([group, explicit], {"0162030", "0162040"},
                                                 {"0162030": {"Passionfruits/maracujas"},
                                                  "0162040": {"Prickly pears/cactus fruits"}})
        copied = [r for r in inherited[2:] if r["code"] == "0162040"]
        self.assertEqual(len(copied), 1)
        self.assertEqual(copied[0]["mrl"], (Decimal("0.01"), True))
        self.assertEqual(copied[0]["notes"].splitlines()[-1],
                         "Inherited from EU Annex I group 0162000 because the leaf has no specific MRL.")
        self.assertFalse(any((r.get("notes") or "").startswith("Inherited") and r["code"] == "0162030"
                             for r in inherited))


if __name__ == "__main__":
    unittest.main()
