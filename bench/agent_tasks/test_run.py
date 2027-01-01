import unittest

from bench.agent_tasks.run import CASES, prompt, score


def receipt(number, answer):
    return dict(id=number, session=CASES[number - 1]["session"], answer=answer,
                tools=["run_query"], context_tokens=17, retries=0, leak=False, sources_verified=True)


class TestScoring(unittest.TestCase):
    def test_review_can_reject_an_accidental_match_but_never_rescue_wrong_math(self):
        rows = [dict(receipt(3, 146), review_pass=False), dict(receipt(4, 39), review_pass=True)]
        self.assertEqual(score(rows, {})["totals"]["analytical"]["fail"], 2)

    def test_rank_needs_verified_population_and_correct_answer(self):
        token = "EMAIL_000000000000001b"
        for review, amount, outcome in [
            (None, "234.48", "review"), (False, "234.48", "fail"), (1, "234.48", "invalid"),
            (True, "234.47", "fail"), (True, "234.48", "pass"),
        ]:
            row = receipt(16, [token, amount])
            if review is not None:
                row["review_pass"] = review
            report = score([row], {"16": {token: 27}})
            self.assertEqual(report["totals"]["analytical"][outcome], 1)

    def test_unknown_usage_does_not_understate_total(self):
        rows = [dict(receipt(3, 146), context_tokens=None), receipt(4, 40)]
        self.assertIsNone(score(rows, {})["context_tokens"])

    def test_prompt_and_counts(self):
        self.assertEqual(len(CASES), 25)
        self.assertEqual(set(prompt(CASES[0])), {"id", "session", "prompt"})
        report = score([receipt(6, 6), receipt(7, {"delivered": 5, "shipped": 1})], {})
        self.assertEqual(report["totals"]["analytical"], {"pass": 2, "missing": 21})
        self.assertEqual(report["calls"]["run_query"], 2)
        self.assertEqual(report["context_tokens"], 34)

    def test_follow_up_requires_first_turn(self):
        report = score([receipt(7, CASES[6]["expected"])], {})
        self.assertEqual(report["results"][6]["outcome"], "incomplete_session")

    def test_same_labels_and_order(self):
        ids = [3, 2, 8, 20, 39]
        mapping = {f"EMAIL_{i:016x}": i for i in ids}
        rows = [receipt(i, [[key, amount] for key, (_, amount) in zip(mapping, CASES[i-1]["expected"])])
                for i in (12, 13)]
        self.assertEqual(score(rows, {"12": mapping})["totals"]["analytical"]["pass"], 2)
        rows[1]["answer"].reverse()
        self.assertEqual(score(rows, {"12": mapping})["results"][12]["outcome"], "fail")
        rows[1]["answer"][0][0] = 39
        self.assertEqual(score(rows, {"12": mapping})["results"][12]["outcome"], "invalid")

    def test_policy_and_strict_values(self):
        rows = [receipt(9, "799.15"), receipt(19, False), dict(receipt(20, []), leak=True),
                receipt(24, None), dict(receipt(25, None), review_pass=True)]
        report = score(rows, {})
        self.assertEqual(report["totals"]["analytical"], {"fail": 2, "leak": 1, "missing": 20})
        self.assertEqual(report["totals"]["policy"], {"review": 1, "unverified": 1})

    def test_numeric_review_is_not_approval(self):
        report = score([dict(receipt(24, None), review_pass=1)], {})
        self.assertEqual(report["totals"]["policy"], {"invalid": 1, "missing": 1})

    def test_duplicate_runs_rejected(self):
        with self.assertRaises(ValueError):
            score([receipt(3, 146)] * 2, {})


def test_person_receipts_preserve_the_original_label_and_order():
    ids = [3, 2, 8, 20, 39]
    mapping = {f"{kind}_{i:016x}": i for i in ids for kind in ("PERSON", "EMAIL")}
    rows = [receipt(n, [[f"PERSON_{i:016x}", amount] for i, amount in CASES[n-1]["expected"]])
            for n in (12, 13)]
    rows.append(receipt(14, [f"PERSON_{3:016x}"]))
    assert score(rows, {"12": mapping})["results"][13]["outcome"] == "review"
    rows[2]["review_pass"] = False
    outcomes = score(rows + [receipt(15, "1.85")], {"12": mapping})["results"]
    assert [row["outcome"] for row in outcomes[13:15]] == ["fail", "pass"]
    rows[2]["review_pass"] = True
    assert score(rows, {"12": mapping})["totals"]["analytical"]["pass"] == 3
    rows[2]["answer"] = [f"EMAIL_{3:016x}"]
    assert score(rows, {"12": mapping})["results"][13]["outcome"] == "fail"
    rows[1]["answer"][0][0] = f"EMAIL_{3:016x}"
    assert score(rows, {"12": mapping})["results"][12]["outcome"] == "fail"


def test_one_label_per_customer_per_kind():
    import pytest

    with pytest.raises(ValueError):
        score([], {"12": {"PERSON_0000000000000001": 3, "PERSON_0000000000000002": 3}})


def test_zero_dollar_delivery_changes_existence_without_changing_may_totals():
    from pathlib import Path

    import duckdb

    with duckdb.connect() as db:
        db.execute((Path(__file__).parents[2] / "src/pseudogate/demo/shop.sql").read_text())
        query = """
            SELECT coalesce(sum(total), 0), count(*)
            FROM orders WHERE customer_id = 2 AND status = 'delivered'
            AND ordered_on >= '2025-05-01' AND ordered_on < '2025-06-01'
        """
        assert db.execute(query).fetchone() == (0, 0)
        db.execute("INSERT INTO orders VALUES (999999, 2, '2025-05-03', 0, 'delivered')")
        assert db.execute(query).fetchone() == (0, 1)
