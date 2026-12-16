"""
Dedicated tests for Stage 6 Commercial Landing Page, Streamlined Flow & Microinteractions:
- Verifies all landing sections, CTAs, and honest non-misleading claims (no invented certifications/guarantees).
- Verifies zero license/AGPL/CLA/copyright notices introduced prematurely.
- Verifies strict CSP safety, zero external URLs, prefers-reduced-motion support, and non-overlapping toast placement.
- Verifies state-preserving navigation between landing and app workspace (including recovery auto-entry).
"""
import re
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent.parent / "anondoc" / "presentation" / "web"
HTML_PATH = WEB_DIR / "templates" / "index.html"
CSS_PATH = WEB_DIR / "static" / "app.css"
JS_PATH = WEB_DIR / "static" / "app.js"


def test_landing_page_structure_and_honest_claims():
    html = HTML_PATH.read_text(encoding="utf-8")
    low = html.lower()

    # Required landing structure & CTAs
    for marker in (
        'id="landingSection"',
        'id="appWorkspace"',
        'id="como-funciona"',
        'id="capacidades"',
        'id="privacidad-limites"',
        'id="btnHeroStart"',
        'id="btnFooterStart"',
        'id="btnOpenApp"',
        'id="btnHeaderGoLanding"',
    ):
        assert marker in html, f"Missing {marker}"

    # Honest real capabilities & limitations present
    assert "PDF" in html and "DOCX" in html
    assert "OCR" in html and "falsos positivos" in html and "parcial" in html

    # No fabricated certifications, absolute guarantees, or premature licensing
    for forbidden in (
        "iso 27001",
        "soc 2",
        "hipaa",
        "100% seguro",
        "seguridad absoluta",
        "agpl",
        "mit license",
        "apache license",
        "copyright",
    ):
        assert forbidden not in low, f"Forbidden unverified/premature claim found: {forbidden}"

    # Zero external URLs or inline handlers
    assert not re.search(r"https?://(?!localhost)", html)
    assert "onclick=" not in html
    assert not re.search(r"<script(?![^>]*src=)[^>]*>", html)


def test_microinteractions_reduced_motion_and_toast_placement():
    css = CSS_PATH.read_text(encoding="utf-8")
    assert "@media (prefers-reduced-motion: reduce)" in css
    # Toast region positioned at top-right so it never covers bottom primary action buttons
    toast_block = css.split(".toast-region {")[1].split("}")[0]
    assert "top:" in toast_block and "bottom:" not in toast_block


def test_landing_navigation_and_recovery_wiring():
    js = JS_PATH.read_text(encoding="utf-8")
    assert "function enterApp(" in js
    assert "function showLanding(" in js
    assert "function updateHeaderAppCtaLabel(" in js
    assert "Volver a tu revisión" in js
    # Recovery auto-enters the app workspace before querying GET /analysis
    assert "enterApp(false);" in js
