"""The README's eval figures must match reports/eval.json and reports/eval_limit20.json (brief §13)."""

from scripts.check_readme import check


def test_readme_numbers_match_the_eval_reports():
    assert check() == []


def test_check_catches_a_wrong_number():
    from pathlib import Path
    text = (Path(__file__).resolve().parent.parent / "README.md").read_text()
    assert any("Score bucket" in p for p in check(text.replace("**96.3%** (130/135)", "**97.0%** (130/135)")))
