"""Stage «screen»: the screen opens on a phone and a desktop without errors.

Uses a Chrome or Chromium of this machine when there is one, and Node 22+. Neither is a
dependency of the project: without them the stage says «not checked».
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
import urllib.request
from pathlib import Path

from expected import DEMO_ON_LIST, DEMO_PEOPLE, DEMO_WAITING
from harness import ROOT, Crm, Report, Stand


def _browser() -> str:
    """A Chromium-family browser, empty when there is none."""
    chosen = os.environ.get("CRM_VERIFY_BROWSER")
    if chosen is not None:
        return chosen if Path(chosen).is_file() else ""
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        if found := shutil.which(name):
            return found
    for app in ("Google Chrome", "Chromium"):
        path = Path(f"/Applications/{app}.app/Contents/MacOS/{app}")
        if path.is_file():
            return str(path)
    return ""


def _node(stand: Stand) -> str:
    """Node.js with a built-in WebSocket (22+), empty when there is none."""
    node = shutil.which("node")
    if not node:
        return ""
    version = re.match(r"v(\d+)\.", stand.processes.run([node, "--version"], env=stand.env).stdout)
    return node if version and int(version[1]) >= 22 else ""


def _page_socket(stand: Stand, browser: str) -> tuple[subprocess.Popen[str], str]:
    """Start the browser with no way to the internet; the DevTools address of its page."""
    profile = stand.tmp / "browser"
    with (stand.results / "browser.log").open("w", encoding="utf-8") as log:
        process = stand.processes.spawn(
            [browser, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
             "--no-first-run", "--no-default-browser-check", "--disable-background-networking",
             "--disable-component-update", "--disable-sync", "--disable-extensions", "--disable-gpu",
             "--use-mock-keychain", "--password-store=basic",
             "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "about:blank"],
            env=stand.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    port_file = profile / "DevToolsActivePort"
    for _ in range(200):
        if process.poll() is not None:
            break
        try:
            port = port_file.read_text(encoding="utf-8").split()[0]
            with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=5) as answer:
                pages = [t for t in json.load(answer) if t.get("type") == "page"]
            if pages:
                return process, str(pages[0]["webSocketDebuggerUrl"])
        except (OSError, ValueError, IndexError):
            pass
        time.sleep(0.1)
    stand.processes.stop(process, signal.SIGKILL)
    return process, ""


def run(stand: Stand, report: Report, full: bool) -> None:
    """The files and the bridge always; the pages when a browser is there."""
    crm = Crm(stand, "screen", demo=True, screen=True)
    if full:  # the demo data has no agents: the screen shows them from the registry
        owner = crm.key("owner", "crm:founder")
        crm.call("POST", "/crm/v1/agents", owner, {"name": "demo-agent"})
    page = crm.call("GET", "/ui/")
    report.true("страница экрана отдаётся", page.status == 200 and 'src="js/main.js"' in str(page.body),
                page.status)
    report.check("на демо-данных все люди", DEMO_PEOPLE,
                 crm.count("crm_people where merged_into is null"))
    browser, node = _browser(), _node(stand)
    if not browser or not node:
        report.skip("вид и ошибки экрана: нет " + ("Chrome или Chromium" if not browser else "Node.js 22+"))
        crm.close()
        return
    process, socket_url = _page_socket(stand, browser)
    if not socket_url:
        report.skip("вид и ошибки экрана: браузер не запустился, см. browser.log в папке с итогом")
        crm.close()
        return
    config = {"url": crm.url, "out": str(stand.results), "full": full,
              "people": list(DEMO_ON_LIST), "waiting": list(DEMO_WAITING)}
    try:
        out = stand.must([node, ROOT / "scripts" / "verify" / "screen.mjs", socket_url, json.dumps(config)],
                         env={**stand.env, "VERIFY_PASSWORD": crm.password}, timeout=240)
    finally:
        stand.processes.stop(process, signal.SIGKILL)
    for rule, ok, detail in json.loads(out.strip().splitlines()[-1]):
        report.true(rule, ok, detail)
    crm.close()
