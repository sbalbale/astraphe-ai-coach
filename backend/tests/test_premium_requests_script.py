"""scripts/premium_requests.py prints user text to the admin's terminal: no escapes get through."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "premium_requests.py"
_spec = importlib.util.spec_from_file_location("premium_requests_script", _SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


def test_clean_drops_ansi_and_control_characters():
    note = "please\x1b[2J\x1b[1;1Hupgrade\x07\x00 me\x9b31m"
    assert script._clean(note) == "please[2J[1;1Hupgrade me31m"


def test_clean_keeps_rows_on_one_line():
    assert script._clean("line one\r\nfake-id  approved\nx y") == "line one / fake-id  approved / x / y"


def test_clean_drops_bidi_overrides():
    assert script._clean("abc‮dcba⁦x⁩") == "abcdcbax"


def test_clean_handles_none_and_non_strings():
    assert script._clean(None) == ""
    assert script._clean(42) == "42"


def test_print_rows_never_emits_escape_characters(capsys):
    script._print_rows(
        [
            {
                "id": "r1",
                "status": "pending",
                "created_at": "2026-12-08T10:00:00",
                "email": "a\x1b]8;;https://evil\x07@example.test",
                "note": "hi\x1b[8m hidden\nr2  approved  2026-12-08  boss@example.test",
            }
        ]
    )
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    lines = out.strip().split("\n")
    assert len(lines) == 2  # the row and its note; the note can't fake a second row
    assert lines[1].startswith("    note: hi[8m hidden / r2  approved")
