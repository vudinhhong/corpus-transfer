"""Screenshots for Figs. 3 and 4 (needs Playwright + Chromium and a running `corpus-transfer serve`).

Fig. 3: mapping review in the web UI (signed in as the demo account of web_demo_account.py).
Fig. 4: HTML report of the post-import verification of run A.
"""
import os
import sys

from playwright.sync_api import sync_playwright

demo, base, out = sys.argv[1], sys.argv[2], sys.argv[3]
chrome = os.environ.get("CHROME_EXECUTABLE")
with sync_playwright() as p:
    b = p.chromium.launch(**({"executable_path": chrome} if chrome else {}))
    pg = b.new_page(viewport={"width": 1400, "height": 1060}, device_scale_factor=2)
    pg.goto(f"file://{demo}/runs/A-verified/report.html")
    pg.select_option("#fsev", "error")
    # compact layout for print: issue table directly under the summary tiles
    pg.add_style_tag(content="h2{margin:12px 0 6px} td.j{max-width:300px;font-size:10px;line-height:1.25}")
    pg.screenshot(path=f"{out}/fig4_report.png")

    pg.set_viewport_size({"width": 1320, "height": 760})
    pg.goto(f"{base}/login")
    pg.fill("#u", "demo")
    pg.fill("#p", "demo-password-only-for-screenshots")
    pg.click("button[type=submit]")
    pg.wait_for_url(f"{base}/")
    pg.goto(f"{base}/runs/B-review")
    pg.wait_for_load_state("networkidle")
    # print layout: the mapping card fills the figure, the sticky action bar at its bottom
    pg.add_style_tag(content=".sidebar{display:none}.app{grid-template-columns:1fr;background:none}"
                             ".content{max-width:none;padding:16px 20px}")
    pg.evaluate("window.scrollTo(0, document.getElementById('mapping').getBoundingClientRect().top + window.scrollY - 12)")
    pg.screenshot(path=f"{out}/fig3_mapping.png")
    b.close()
