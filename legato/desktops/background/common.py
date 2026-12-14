"""What the parts of background mode share: role names, and small helpers for Accessibility values."""
from __future__ import annotations

import re
from typing import Any

TEXT_ROLES = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField", "AXSecureTextField"}


ROLE_NAMES = {"AXStaticText": "text", "AXTextField": "textbox", "AXTextArea": "textbox",
              "AXSecureTextField": "password", "AXWebArea": "page", "AXPopUpButton": "popup", "AXCheckBox": "checkbox",
              "AXRadioButton": "radio", "AXMenuButton": "menubutton", "AXComboBox": "combobox"}


CHROMIUM = re.compile(r"chrom|brave|edge|vivaldi|opera|arc\b", re.I)    # their pages ignore background presses
FIREFOX = re.compile(r"^(firefox|org\.mozilla\.firefox)$", re.I)     # Legato runs a Firefox of its own (MacApp)
CHROME = re.compile(r"^(google chrome|com\.google\.chrome)$", re.I)   # and a Chrome of its own


def own_browser(app: str) -> str | None:
    """"firefox" or "chrome" for a browser background mode runs a copy of its own of, else None."""
    a = app.strip()
    return "firefox" if FIREFOX.match(a) else "chrome" if CHROME.match(a) else None


def _same(f: tuple | None, w: dict) -> bool:
    """Is Accessibility frame `f` the window `w` (screen points, within 2)?"""
    return f is not None and all(abs(a - b) <= 2 for a, b in zip(f, (w["x"], w["y"], w["w"], w["h"])))


def _url(v: Any) -> str:
    """An AXURL (an NSURL, or text) as text."""
    if v is None:
        return ""
    return str(v.absoluteString() if hasattr(v, "absoluteString") else v)


def _str(v: Any) -> str:
    """A text attribute, trimmed ("" for anything that is not text)."""
    return str(v).strip() if isinstance(v, str) else ""


def _quote(s: str, cap: int = 2000) -> str:
    import json
    return json.dumps(s if len(s) <= cap else s[:cap] + "…", ensure_ascii=False)
