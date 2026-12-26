"""Self-check the synthetic inputs prepared for the approved format-parity work.

<EMAIL> is a symbolic replacement, not a proposed gateway token or API.
"""

import json
import unittest
from pathlib import Path


CASES = json.loads((Path(__file__).parent / "fixtures/format_parity/cases.json").read_text())


class FormatParityFixtures(unittest.TestCase):
    def test_nested_case_preserves_shape_and_serialized_inner_document(self):
        case = CASES["nested"]
        source, expected = case["source"], case["expected"]
        self.assertEqual(list(source), ["records", "arguments", "note"])
        self.assertEqual(list(expected), list(source))
        self.assertEqual(source["records"][0]["message"], "Email: ada@example.test")
        self.assertEqual(expected["records"][0]["message"], "Email: <EMAIL>")
        self.assertEqual(expected["records"][0]["safe"], [0, 9007199254740993, True, None])
        self.assertEqual(source["records"][0]["safe"], expected["records"][0]["safe"])
        self.assertEqual(json.loads(source["arguments"]), {"contact": "ada@example.test", "items": [False, 42]})
        self.assertEqual(json.loads(expected["arguments"]), {"contact": "<EMAIL>", "items": [False, 42]})
        self.assertEqual(source["note"], expected["note"])
        self.assertEqual(case["sensitive"], "ada@example.test")
        self.assertEqual(case["replacement"], "<EMAIL>")

    def test_collision_retains_both_values_in_order(self):
        case = CASES["collision"]
        self.assertEqual(list(case["source"].items()), [
            ("ada@example.test", "first"), ("<EMAIL>", "second"), ("other", "third")
        ])
        self.assertEqual(case["expected_pairs"], [
            ["<EMAIL>", "first"], ["<EMAIL> (2)", "second"], ["other", "third"]
        ])
        self.assertEqual((case["sensitive"], case["replacement"]), ("ada@example.test", "<EMAIL>"))

    def test_typed_list_struct_case_keeps_metadata_and_non_string_values(self):
        case = CASES["typed"]
        self.assertEqual(case["type"], "LIST<STRUCT<message VARCHAR, count BIGINT, active BOOLEAN, extra VARCHAR>>")
        self.assertEqual(case["source"], [{"message": "ada@example.test", "count": 7, "active": False, "extra": None}])
        self.assertEqual(case["expected"], [{"message": "<EMAIL>", "count": 7, "active": False, "extra": None}])


if __name__ == "__main__":
    unittest.main()
