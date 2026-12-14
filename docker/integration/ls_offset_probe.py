"""Probe: which offset unit does the Label Studio front end use for <Text> regions?

Imports the same region twice into a throw-away project -- once with code point
offsets, once with UTF-16 offsets -- for a text that starts with an emoji
(1 code point, 2 UTF-16 units), opens each task in headless Chromium and prints
the highlighted text.  The unit whose task highlights "Lan" is the one Label
Studio uses.

    pip install playwright && playwright install chromium
    LS_URL=http://127.0.0.1:8080 LS_TOKEN=... LS_USER=... LS_PASSWORD=... python ls_offset_probe.py

Result on Label Studio 1.23.0 (2026-12-10): {"codepoint": ["Lan"], "utf16": ["an "]}
"""

import json
import os
import time

from playwright.sync_api import sync_playwright

from corpus_transfer.integration.labelstudio import LabelStudioClient

URL = os.environ.get("LS_URL", "http://127.0.0.1:8080")
TOKEN = os.environ["LS_TOKEN"]
USER, PASSWORD = os.environ["LS_USER"], os.environ["LS_PASSWORD"]
CHROME = os.environ.get("CHROME_EXECUTABLE")  # optional: use an existing Chromium build

CONFIG = """<View><Text name="text" value="$text"/>
<Labels name="entities" toName="text"><Label value="PERSON"/></Labels></View>"""
TEXT = "😀 Lan ở FPT"


def task(start: int, end: int, tag: str) -> dict:
    return {"data": {"text": TEXT, "source_document_id": tag},
            "annotations": [{"result": [{"id": "a1", "from_name": "entities", "to_name": "text", "type": "labels",
                                         "value": {"start": start, "end": end, "labels": ["PERSON"]}}]}]}


def main() -> None:
    cl = LabelStudioClient(URL, TOKEN)
    cl.wait()
    pid = cl.create_project("offset-probe", CONFIG)
    try:
        cl.import_tasks(pid, [task(2, 5, "codepoint"), task(3, 6, "utf16")])
        tasks = cl._req("GET", f"/api/tasks?project={pid}")
        tasks = tasks["tasks"] if isinstance(tasks, dict) else tasks
        out = {}
        with sync_playwright() as p:
            browser = p.chromium.launch(**({"executable_path": CHROME} if CHROME else {}))
            page = browser.new_page()
            page.goto(URL + "/user/login")
            page.fill("input[name=email]", USER)
            page.fill("input[name=password]", PASSWORD)
            page.click("button[type=submit]")
            page.wait_for_load_state("networkidle")
            for t in tasks:
                page.goto(f"{URL}/projects/{pid}/data?task={t['id']}")
                page.wait_for_selector(".htx-highlight", timeout=30000)
                time.sleep(1)
                out[t["data"]["source_document_id"]] = page.eval_on_selector_all(
                    ".htx-highlight", "els => els.map(e => e.textContent)")
            browser.close()
        print(json.dumps({"label_studio": cl.version(), "highlighted": out}, ensure_ascii=False))
    finally:
        cl.delete_project(pid)


if __name__ == "__main__":
    main()
