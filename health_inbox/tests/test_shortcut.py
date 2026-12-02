"""The shortcut file in the repository's `shortcut` folder."""

from __future__ import annotations

import importlib.util
import plistlib
import unittest
from pathlib import Path

FOLDER = Path(__file__).resolve().parents[2] / "shortcut"
PREFIX = "is.workflow.actions."


def walk(value):
    """Every dictionary inside a nested structure."""
    if isinstance(value, dict):
        yield value
        for inner in value.values():
            yield from walk(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from walk(inner)


@unittest.skipUnless((FOLDER / "build.py").exists(), "the shortcut folder is not part of this checkout")
class ShortcutFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("shortcut_build", FOLDER / "build.py")
        cls.build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.build)
        cls.workflow = plistlib.loads(cls.build.build())
        cls.actions = cls.workflow["WFWorkflowActions"]

    def names(self):
        return [action["WFWorkflowActionIdentifier"].removeprefix(PREFIX) for action in self.actions]

    def test_the_file_in_the_repository_is_what_the_script_builds(self):
        self.assertEqual((FOLDER / "Health Inbox.unsigned.shortcut").read_bytes(), self.build.build())
        self.assertEqual(self.build.build(), self.build.build())  # nothing random in it

    def test_the_steps_follow_the_recipe(self):
        loop = ["getvalueforkey", "repeat.each", "health.quantity.log", "downloadurl", "repeat.each"]
        self.assertEqual(
            self.names(),
            ["conditional", "setstoredcontent", "conditional",
             "getstoredcontent", "conditional", "scanbarcode", "setstoredcontent", "conditional",
             "getstoredcontent", "downloadurl",
             "getvalueforkey", "conditional", "deletestoredcontent", "exit", "conditional"] + loop * 3,
        )
        parameters = [action["WFWorkflowActionParameters"] for action in self.actions]
        self.assertEqual([p["WFCondition"] for p in parameters if "WFCondition" in p], [100, 101, 4])
        self.assertEqual(
            [p["WFDictionaryKey"] for p in parameters if "WFDictionaryKey" in p],
            ["error", "weight", "blood_pressure", "heart_rate"],
        )
        self.assertEqual(
            [p["WFQuantitySampleType"] for p in parameters if "WFQuantitySampleType" in p],
            ["Weight", "Blood Pressure", "Heart Rate"],
        )
        # What the app answers for an unknown key is what makes the phone ask again.
        self.assertEqual(parameters[11]["WFConditionalActionString"], "not found")

    def test_every_if_and_repeat_is_closed_in_order(self):
        open_groups = []
        for action in self.actions:
            parameters = action["WFWorkflowActionParameters"]
            if "GroupingIdentifier" not in parameters:
                continue
            if parameters["WFControlFlowMode"] == 0:
                open_groups.append(parameters["GroupingIdentifier"])
            else:
                self.assertEqual(parameters["WFControlFlowMode"], 2)
                self.assertEqual(open_groups.pop(), parameters["GroupingIdentifier"])
        self.assertEqual(open_groups, [])

    def test_a_step_only_uses_the_result_of_an_earlier_step(self):
        made = set()
        used = 0
        for action in self.actions:
            parameters = action["WFWorkflowActionParameters"]
            for inner in walk(parameters):
                if "OutputUUID" in inner:
                    self.assertIn(inner["OutputUUID"], made, action["WFWorkflowActionIdentifier"])
                    used += 1
            if "UUID" in parameters:
                self.assertNotIn(parameters["UUID"], made)
                made.add(parameters["UUID"])
        self.assertGreaterEqual(used, 8)
        for identifier in made:
            self.assertEqual(identifier, identifier.upper())

    def test_each_loop_reads_its_entry_and_acknowledges_it(self):
        keys = [
            sorted(
                inner["DictionaryKey"]
                for inner in walk(action["WFWorkflowActionParameters"])
                if inner.get("Type") == "WFDictionaryValueVariableAggrandizement"
            )
            for action in self.actions
        ]
        self.assertEqual(keys[17:19], [["date", "value"], ["ack"]])
        self.assertEqual(keys[22:24], [["date", "diastolic", "systolic"], ["ack"]])
        self.assertEqual(keys[27:29], [["date", "value"], ["ack"]])

    def test_the_file_holds_nothing_of_one_household(self):
        text = self.build.build().decode("utf-8")
        for telltale in ("http", "://", "192.168", ".local", "/s/"):
            self.assertNotIn(telltale, text.replace("http://www.apple.com/DTDs", "").replace('"-//Apple//DTD', ""))
        self.assertEqual(self.workflow["WFWorkflowImportQuestions"], [])
        self.assertTrue(self.workflow["WFWorkflowHasShortcutInputVariables"])


if __name__ == "__main__":
    unittest.main()
