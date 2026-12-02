"""Runs a shortcut file the way the Shortcuts app would, as far as the
"Health Inbox" shortcut needs.

The real shortcut only runs on an iPhone. This follows its list of actions
step by step instead: it keeps the shortcut's Storage, makes the HTTP
requests for real, and remembers what would have been logged to Apple
Health. The tests use it to run the shortcut in the repository against the
app. An action it does not know fails the run, so a changed shortcut cannot
pass unnoticed.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

PREFIX = "is.workflow.actions."
# The app is reached directly, as from a phone on the home network.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _Stop(Exception):
    """"Stop This Shortcut"."""


def _as_dictionary(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _has_value(value) -> bool:
    return value is not None and value != "" and value != []


class ShortcutRunner:
    def __init__(self, workflow: dict, scan=None) -> None:
        self.actions = workflow["WFWorkflowActions"]
        self.storage: dict[str, str] = {}  # the shortcut's Storage, kept between runs
        self.scan = scan  # what the camera would read; None means nobody is there to scan
        self.scans = 0
        self.health: list[dict] = []
        self.requests: list[str] = []

    # --- values -----------------------------------------------------------

    def _variable(self, token: dict):
        kind = token["Type"]
        if kind == "ExtensionInput":
            value = self._input
        elif kind == "ActionOutput":
            value = self._outputs[token["OutputUUID"]]  # KeyError: used before it was made
        elif kind == "Variable":
            value = self._variables[token["VariableName"]]
        else:
            raise AssertionError(f"unknown variable type {kind}")
        for step in token.get("Aggrandizements", []):
            if step["Type"] == "WFDictionaryValueVariableAggrandizement":
                value = (_as_dictionary(value) or {}).get(step["DictionaryKey"])
            elif step["Type"] == "WFCoercionVariableAggrandizement":
                if step["CoercionItemClass"] == "WFDictionaryContentItem":
                    value = _as_dictionary(value)
                elif value is not None:
                    value = value if isinstance(value, str) else json.dumps(value)
            else:
                raise AssertionError(f"unknown aggrandizement {step['Type']}")
        return value

    def _value(self, field):
        """What a parameter holds once its variables are filled in."""
        if not isinstance(field, dict):
            return field
        if "WFSerializationType" not in field:
            return self._variable(field)
        kind, inner = field["WFSerializationType"], field["Value"]
        if kind == "WFTextTokenAttachment":
            return self._variable(inner)
        if kind == "WFTextTokenString":
            text, attachments = inner["string"], inner.get("attachmentsByRange", {})
            if text == "￼" and len(attachments) == 1:
                return self._variable(next(iter(attachments.values())))
            for spot in sorted(attachments, key=lambda s: -int(s.strip("{}").split(",")[0])):
                start = int(spot.strip("{}").split(",")[0])
                text = text[:start] + str(self._variable(attachments[spot]) or "") + text[start + 1:]
            return text
        if kind == "WFQuantityFieldValue":
            return {"value": self._value(inner["Magnitude"]), "unit": inner["Unit"]}
        raise AssertionError(f"unknown serialization {kind}")

    # --- running ----------------------------------------------------------

    def run(self, shortcut_input: str | None = None) -> int:
        """Run once. Returns how many samples were logged to Health."""
        self._input = shortcut_input
        self._outputs: dict[str, object] = {}
        self._variables: dict[str, object] = {}
        before = len(self.health)
        try:
            self._block(0, len(self.actions))
        except _Stop:
            pass
        return len(self.health) - before

    def _end_of(self, start: int) -> int:
        group = self.actions[start]["WFWorkflowActionParameters"]["GroupingIdentifier"]
        for index in range(start + 1, len(self.actions)):
            parameters = self.actions[index]["WFWorkflowActionParameters"]
            if parameters.get("GroupingIdentifier") == group and parameters["WFControlFlowMode"] == 2:
                return index
        raise AssertionError("a block is never closed")

    def _block(self, start: int, end: int) -> None:
        index = start
        while index < end:
            action = self.actions[index]
            name = action["WFWorkflowActionIdentifier"].removeprefix(PREFIX)
            parameters = action["WFWorkflowActionParameters"]
            if name == "conditional":
                assert parameters["WFControlFlowMode"] == 0, "an Otherwise or End If without its If"
                close = self._end_of(index)
                if self._condition(parameters):
                    self._block(index + 1, close)
                index = close + 1
                continue
            if name == "repeat.each":
                assert parameters["WFControlFlowMode"] == 0
                close = self._end_of(index)
                for item in self._value(parameters["WFInput"]) or []:
                    self._variables["Repeat Item"] = item
                    self._block(index + 1, close)
                index = close + 1
                continue
            result = self._act(name, parameters)
            if "UUID" in parameters:
                self._outputs[parameters["UUID"]] = result
            index += 1

    def _condition(self, parameters: dict) -> bool:
        value = self._value(parameters["WFInput"]["Variable"])
        condition = parameters["WFCondition"]
        if condition == 100:
            return _has_value(value)
        if condition == 101:
            return not _has_value(value)
        if condition == 4:
            return _has_value(value) and str(value) == parameters["WFConditionalActionString"]
        raise AssertionError(f"unknown condition {condition}")

    def _act(self, name: str, parameters: dict):
        if name == "setstoredcontent":
            assert parameters.get("WFStoredContentGlobalValue") is not True, "the value must stay within the shortcut"
            self.storage[parameters["WFStoredContentKey"]] = str(self._value(parameters["WFInput"]))
            return None
        if name == "getstoredcontent":
            return self.storage.get(parameters["WFStoredContentKey"])
        if name == "deletestoredcontent":
            self.storage.pop(parameters["WFStoredContentKey"], None)
            return None
        if name == "setvariable":
            self._variables[parameters["WFVariableName"]] = self._value(parameters["WFInput"])
            return None
        if name == "scanbarcode":
            assert self.scan is not None, "the shortcut opened the camera with nobody there to scan"
            self.scans += 1
            return self.scan()
        if name == "downloadurl":
            return self._fetch(self._value(parameters["WFURL"]))
        if name == "detect.text":
            value = self._value(parameters["WFInput"])
            return None if value is None else str(value)
        if name == "getvalueforkey":
            return (_as_dictionary(self._value(parameters["WFInput"])) or {}).get(parameters["WFDictionaryKey"])
        if name == "health.quantity.log":
            sample = {"type": parameters["WFQuantitySampleType"], "date": self._value(parameters["WFQuantitySampleDate"])}
            sample["quantity"] = self._value(parameters["WFQuantitySampleQuantity"])
            if "WFQuantitySampleAdditionalQuantity" in parameters:
                sample["second"] = self._value(parameters["WFQuantitySampleAdditionalQuantity"])
            self.health.append(sample)
            return sample
        if name == "exit":
            raise _Stop
        raise AssertionError(f"the runner does not know the action {name}")

    def _fetch(self, url):
        assert isinstance(url, str) and url, f"a request without an address: {url!r}"
        self.requests.append(url)
        try:
            with _OPENER.open(url, timeout=10) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            # Like the Shortcuts app, hand on what the server said.
            with error:
                body = error.read().decode("utf-8")
        try:
            return json.loads(body)
        except ValueError:
            return body
