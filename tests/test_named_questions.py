"""Tests for the shared named-question transport used by Laya and Decider."""

from __future__ import annotations

import unittest

from z0int.backends.base import (
    DecisionOption,
    DecisionQuestion,
)
from z0int.backends.named_questions import (
    answer_from_named,
    normalize_probs,
    question_to_named,
)


class NamedQuestionTransportTests(unittest.TestCase):
    """The one mapping shared by laya and decider."""

    def test_choice_criteria_are_keyed_by_caller_ids(self):
        q = DecisionQuestion(id="decision", type="choice", instructions="pick",
                             options=(DecisionOption("a", "A"), DecisionOption("b", "B")))
        out = question_to_named(q)
        self.assertEqual(out["type"], "choice")
        self.assertEqual(out["criteria"], {"a": "A", "b": "B"})
        self.assertEqual(out["instructions"], "pick")

    def test_boolean_maps_onto_noul_with_both_criteria(self):
        q = DecisionQuestion(id="d", type="boolean", instructions="verify?",
                             false_criterion="no verify", true_criterion="verify")
        out = question_to_named(q)
        self.assertEqual(out["type"], "noul")
        self.assertEqual(out["criteria"], {"false": "no verify", "true": "verify"})

    def test_boolean_defaults_when_criteria_absent(self):
        q = DecisionQuestion(id="d", type="boolean", instructions="verify?")
        out = question_to_named(q)
        self.assertEqual(sorted(out["criteria"]), ["false", "true"])
        self.assertTrue(out["criteria"]["false"])
        self.assertTrue(out["criteria"]["true"])

    def test_score_criteria_is_the_ordered_level_list(self):
        q = DecisionQuestion(id="d", type="score", instructions="how urgent?",
                             levels=("low", "medium", "high"))
        out = question_to_named(q)
        self.assertEqual(out["type"], "score")
        self.assertEqual(out["criteria"], ["low", "medium", "high"])

    def test_answer_choice_roundtrip(self):
        q = DecisionQuestion(id="d", type="choice", instructions="pick",
                             options=(DecisionOption("a", "A"), DecisionOption("b", "B")))
        ans = answer_from_named(q, {"type": "choice", "choice": "a",
                                    "probabilities": {"a": 0.7, "b": 0.3},
                                    "max_probability": 0.7}, source="test")
        self.assertEqual(ans.type, "choice")
        self.assertEqual(ans.value, "a")
        self.assertAlmostEqual(sum(ans.probabilities.values()), 1.0, places=6)

    def test_answer_boolean_uses_noul_and_returns_real_bool(self):
        q = DecisionQuestion(id="d", type="boolean", instructions="verify?")
        ans = answer_from_named(q, {"type": "noul", "noul": 0.8}, source="test")
        self.assertIsInstance(ans.value, bool)
        self.assertTrue(ans.value)
        self.assertAlmostEqual(ans.probabilities["true"], 0.8)
        self.assertAlmostEqual(ans.probabilities["false"], 0.2)

    def test_answer_boolean_below_half_is_false(self):
        q = DecisionQuestion(id="d", type="boolean", instructions="verify?")
        ans = answer_from_named(q, {"type": "noul", "noul": 0.4513}, source="test")
        self.assertFalse(ans.value)

    def test_answer_score_uses_expected_index_not_argmax(self):
        q = DecisionQuestion(id="d", type="score", instructions="how urgent?",
                             levels=("a", "b", "c", "d", "e"))
        ans = answer_from_named(q, {"type": "score", "score": 2.3619,
                                    "probabilities": {"0": 0.0051, "1": 0.1247,
                                                      "2": 0.5713, "3": 0.1011,
                                                      "4": 0.1978}}, source="test")
        self.assertEqual(ans.type, "score")
        self.assertAlmostEqual(ans.value, 2.3619, places=4)
        self.assertNotEqual(ans.value, round(ans.value))

    def test_empty_probability_mass_is_rejected(self):
        with self.assertRaises(ValueError):
            normalize_probs({"a": 0.0, "b": 0.0}, source="test")

    def test_non_finite_probability_is_rejected(self):
        with self.assertRaises(ValueError):
            normalize_probs({"a": float("nan"), "b": 0.5}, source="test")


if __name__ == "__main__":
    unittest.main()
