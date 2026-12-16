"""Portfolio screenshots of the running dashboard (brief §11), with Playwright (Chromium, headless).

Runs inside the official Playwright image on the compose network (`./crm screenshots`):
  BASE_URL      default http://app:8000
  ADMIN_PASSWORD  the dashboard password (default change-me, as in app/config.py)
  LEAD          the lead-detail frame (default M-001)

Writes:
  docs/screenshots/portfolio/0N-*.png   the 5 portfolio frames, exactly 1600x1200
  reports/runs/screens/*.png|.html      a review set (full page, cut at 6000 px) of every page + its HTML, for the
                                        layout pass and the secrets scan (gitignored)
Signs in through the real /login form. Read-only: no button is clicked except Sign in.
"""

from __future__ import annotations

import os
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
BASE = os.environ.get("BASE_URL", "http://app:8000").rstrip("/")
PASSWORD = os.environ.get("ADMIN_PASSWORD") or "change-me"
LEAD = os.environ.get("LEAD", "M-001")
OUT = ROOT / "docs" / "screenshots" / "portfolio"
REVIEW = ROOT / "reports" / "runs" / "screens"
W, H = 1600, 1200
MAX_REVIEW_H = 6000   # very long pages (approvals with hundreds of cards) are cut here

PORTFOLIO = [
    ("01-pipeline", "/pipeline"),
    ("02-lead-detail", f"/leads/{LEAD}"),
    ("03-approvals", "/approvals"),
    ("04-decision-log-injections", "/decisions?kind=injection_attempt"),
    ("05-metrics", "/metrics"),
]
REVIEW_PAGES = [
    ("inbox", "/"), ("pipeline", "/pipeline"), ("lead", f"/leads/{LEAD}"), ("lead-injection", "/leads/M-120"),
    ("approvals", "/approvals"), ("followups", "/followups"), ("decisions", "/decisions"),
    ("decisions-injection", "/decisions?kind=injection_attempt"), ("decisions-blocked", "/decisions?kind=blocked"),
    ("metrics", "/metrics"),
]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    REVIEW.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=1)
        page.goto(f"{BASE}/login")
        page.screenshot(path=str(REVIEW / "login.png"))
        page.fill("#username", "admin")
        page.fill("#password", PASSWORD)
        page.click("button.login-submit")
        page.wait_for_load_state("networkidle")
        if "/login" in page.url:
            raise SystemExit("login failed: set ADMIN_PASSWORD to the dashboard password")

        for name, path in PORTFOLIO:
            page.goto(BASE + path)
            page.wait_for_load_state("networkidle")
            if name == "02-lead-detail":   # start at the extracted fields: fields, match and the score reasons
                y = page.locator("h2", has_text="Extracted fields").first.bounding_box()["y"]
                page.evaluate(f"window.scrollTo(0, {int(y) - 40})")
            page.screenshot(path=str(OUT / f"{name}.png"))   # viewport only: exactly 1600x1200
            print(f"  {name}.png  {W}x{H}  {path}")
        for name, path in REVIEW_PAGES:
            page.goto(BASE + path)
            page.wait_for_load_state("networkidle")
            height = min(MAX_REVIEW_H, page.evaluate("document.documentElement.scrollHeight"))
            page.set_viewport_size({"width": W, "height": max(H, height)})
            page.screenshot(path=str(REVIEW / f"{name}.png"))   # top of the page, up to MAX_REVIEW_H
            page.set_viewport_size({"width": W, "height": H})
            (REVIEW / f"{name}.html").write_text(page.content())
        print(f"  review set: {len(REVIEW_PAGES)} full-page shots + HTML in {REVIEW.relative_to(ROOT)}")
        browser.close()


if __name__ == "__main__":
    main()
