"""Builds the "Health Inbox" shortcut as an unsigned .shortcut file.

A shortcut is a property list of actions. Building it from this script
spares putting it together by hand in the Shortcuts app, and keeps the
recipe in one reviewable place. The result must be signed on a Mac before
an iPhone accepts it; see README.md next to this file.

    python3 shortcut/build.py            # writes "Health Inbox.unsigned.shortcut" here
    python3 shortcut/build.py out.plist  # or to a path of your choice

What the shortcut does is described in health_inbox/DOCS.md, "Make the
shortcut, once". The steps here follow that recipe one to one.

How certain each part of the file format is:

- Confirmed from a shortcut made on iOS 27: the three Storage identifiers,
  and the keys around the list of actions (versions, icon, input classes).
- Long established in exported shortcuts: If, Repeat with Each, Get Contents
  of URL, Get Dictionary Value, Scan QR or Barcode, Stop This Shortcut, and
  the way one action refers to the output of another.
- Not confirmed, see UNCONFIRMED below: how a Storage action holds its name
  and content, and how Log Health Sample holds its values and date.
"""

from __future__ import annotations

import plistlib
import sys
import uuid
from pathlib import Path

OUTPUT = Path(__file__).with_name("Health Inbox.unsigned.shortcut")
# The name under which the shortcut keeps the phone's address and key.
STORED_NAME = "address"

# Parts of the file whose form was written from knowledge of older shortcuts
# or from the action's visible fields, not copied from a real one. If one is
# wrong, the action arrives with that field empty and is filled in by hand.
UNCONFIRMED = (
    "Store Content, Get Stored Content, Delete Stored Content: the keys for the name and the content",
    "Log Health Sample: the keys and units for the value, the second value of a blood pressure, and the date",
)

_NAMESPACE = uuid.UUID("6f0b6a0e-6f1c-4b56-9d0a-2b1f6f4d9a10")


def _uid(label: str) -> str:
    """A stable identifier for a step, so that the file does not change
    between builds."""
    return str(uuid.uuid5(_NAMESPACE, label)).upper()


# --- variables ----------------------------------------------------------------

SHORTCUT_INPUT = {"Type": "ExtensionInput"}


def output_of(step: str, name: str) -> dict:
    """The result of an earlier step."""
    return {"OutputUUID": _uid(step), "OutputName": name, "Type": "ActionOutput"}


def item_key(key: str) -> dict:
    """One key of the dictionary a Repeat with Each is going through."""
    return {
        "Type": "Variable",
        "VariableName": "Repeat Item",
        "Aggrandizements": [
            {"Type": "WFCoercionVariableAggrandizement", "CoercionItemClass": "WFDictionaryContentItem"},
            {"Type": "WFDictionaryValueVariableAggrandizement", "DictionaryKey": key},
        ],
    }


def as_variable(variable: dict) -> dict:
    """A field that holds a variable and nothing else."""
    return {"Value": variable, "WFSerializationType": "WFTextTokenAttachment"}


def as_text(variable: dict) -> dict:
    """A text field that consists of one variable."""
    return {
        "Value": {"string": "￼", "attachmentsByRange": {"{0, 1}": variable}},
        "WFSerializationType": "WFTextTokenString",
    }


# --- actions ------------------------------------------------------------------


def action(identifier: str, step: str | None = None, **parameters) -> dict:
    if step:
        parameters["UUID"] = _uid(step)
    return {
        "WFWorkflowActionIdentifier": f"is.workflow.actions.{identifier}",
        "WFWorkflowActionParameters": parameters,
    }


# Conditions of If, as the Shortcuts app numbers them.
IS, HAS_ANY_VALUE, HAS_NO_VALUE = 4, 100, 101


def if_(group: str, variable: dict, condition: int, text: str | None = None) -> dict:
    parameters = {
        "GroupingIdentifier": _uid(group),
        "WFControlFlowMode": 0,
        "WFCondition": condition,
        "WFInput": {"Type": "Variable", "Variable": as_variable(variable)},
    }
    if text is not None:
        parameters["WFConditionalActionString"] = text
    return action("conditional", **parameters)


def end_if(group: str) -> dict:
    return action("conditional", f"{group}:end", GroupingIdentifier=_uid(group), WFControlFlowMode=2)


def repeat_each(group: str, variable: dict) -> dict:
    return action("repeat.each", GroupingIdentifier=_uid(group), WFControlFlowMode=0, WFInput=as_variable(variable))


def end_repeat(group: str) -> dict:
    return action("repeat.each", f"{group}:end", GroupingIdentifier=_uid(group), WFControlFlowMode=2)


def get_url(step: str, variable: dict) -> dict:
    return action("downloadurl", step, WFURL=as_text(variable))


def dictionary_value(step: str, key: str, variable: dict) -> dict:
    return action(
        "getvalueforkey", step, WFInput=as_variable(variable), WFDictionaryKey=key, WFGetDictionaryValueType="Value"
    )


def store_content(variable: dict) -> dict:
    # UNCONFIRMED: both keys. "Global Value" is left off: the value belongs
    # to this shortcut alone.
    return action("setstoredcontent", WFInput=as_variable(variable), WFStoredContentName=STORED_NAME)


def get_stored_content(step: str) -> dict:
    return action("getstoredcontent", step, WFStoredContentName=STORED_NAME)  # UNCONFIRMED: the key


def delete_stored_content() -> dict:
    return action("deletestoredcontent", WFStoredContentName=STORED_NAME)  # UNCONFIRMED: the key


def _quantity(key: str, unit: str) -> dict:
    return {
        "Value": {"Magnitude": as_text(item_key(key)), "Unit": unit},
        "WFSerializationType": "WFQuantityFieldValue",
    }


def log_health_sample(kind: str, **quantities: dict) -> dict:
    # UNCONFIRMED: the quantity keys and units, and the date key.
    return action(
        "health.quantity.log", WFQuantitySampleType=kind, WFQuantitySampleDate=as_text(item_key("date")), **quantities
    )


def log_and_acknowledge(listing: str, name: str, sample: dict) -> list[dict]:
    """One of the three loops: store each entry of a list in Health, then
    tell the app it is stored."""
    values, loop = f"{name}:list", f"{name}:loop"
    return [
        dictionary_value(values, name, output_of(listing, "Contents of URL")),
        repeat_each(loop, output_of(values, "Dictionary Value")),
        sample,
        get_url(f"{name}:ack", item_key("ack")),
        end_repeat(loop),
    ]


def actions() -> list[dict]:
    stored = lambda step: output_of(step, "Stored Content")  # noqa: E731
    return [
        # Keep an address that is handed in, as "Connect this phone" does.
        if_("input", SHORTCUT_INPUT, HAS_ANY_VALUE),
        store_content(SHORTCUT_INPUT),
        end_if("input"),
        # With no address kept yet, scan the code on the pairing page.
        get_stored_content("kept"),
        if_("scan", stored("kept"), HAS_NO_VALUE),
        action("scanbarcode", "code"),
        store_content(output_of("code", "QR/Barcode")),
        end_if("scan"),
        # Fetch what this phone has not stored yet.
        get_stored_content("address"),
        get_url("listing", stored("address")),
        # A phone that was disconnected drops its address and asks again next time.
        dictionary_value("error", "error", output_of("listing", "Contents of URL")),
        if_("gone", output_of("error", "Dictionary Value"), IS, "not found"),
        delete_stored_content(),
        action("exit"),
        end_if("gone"),
        *log_and_acknowledge(
            "listing", "weight", log_health_sample("Weight", WFQuantitySampleQuantity=_quantity("value", "kg"))
        ),
        *log_and_acknowledge(
            "listing",
            "blood_pressure",
            log_health_sample(
                "Blood Pressure",
                WFQuantitySampleQuantity=_quantity("systolic", "mmHg"),
                WFQuantitySampleAdditionalQuantity=_quantity("diastolic", "mmHg"),
            ),
        ),
        *log_and_acknowledge(
            "listing", "heart_rate", log_health_sample("Heart Rate", WFQuantitySampleQuantity=_quantity("value", "bpm"))
        ),
    ]


def workflow() -> dict:
    return {
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowClientVersion": "5114.0.8.3",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 4282601983, "WFWorkflowIconGlyphNumber": 61440},
        "WFWorkflowActions": actions(),
        "WFWorkflowHasOutputFallback": False,
        "WFWorkflowOutputContentItemClasses": [],
        # The address arrives as text or as a URL.
        "WFWorkflowInputContentItemClasses": ["WFStringContentItem", "WFURLContentItem"],
        "WFWorkflowImportQuestions": [],
        "WFQuickActionSurfaces": [],
        "WFWorkflowTypes": ["WFWorkflowTypeShowInSearch"],
        "WFWorkflowHasShortcutInputVariables": True,
    }


def build() -> bytes:
    return plistlib.dumps(workflow(), fmt=plistlib.FMT_XML, sort_keys=True)


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else OUTPUT
    target.write_bytes(build())
    print(f"Wrote {target} with {len(actions())} actions. It is unsigned: see {Path(__file__).with_name('README.md')}.")
