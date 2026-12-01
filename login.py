# /// script
# requires-python = ">=3.10"
# dependencies = ["playwright>=1.48"]
# ///
"""Sign in to tesco.ie once in a separate Chrome profile (not the everyday Chrome) and save the
session cookies for the Tesco MCP, which then renews tokens by itself."""
import json, os, time, pathlib
from playwright.sync_api import sync_playwright

CONF = pathlib.Path(os.environ.get("USERPROFILE", str(pathlib.Path.home()))) / ".config" / "tesco-mcp"
PROFILE = CONF / "browser-profile"
OUT = CONF / "session.json"
LOG = pathlib.Path(__file__).with_name("login-log.txt")
KEEP = ("OAuth.", "UUID", "atrc", "deviceId")  # sign-in cookies only; Akamai anti-bot cookies go stale in ~2 h and then get renewals blocked

def log(m):
    print(m, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(time.strftime("[%H:%M:%S] ") + m + "\n")

LOG.write_text("", encoding="utf-8")
CONF.mkdir(parents=True, exist_ok=True)
with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(
        str(PROFILE), channel="chrome", headless=False, locale="en-IE", timezone_id="Europe/Dublin",
        args=["--disable-blink-features=AutomationControlled"], ignore_default_args=["--enable-automation"],
        viewport=None)
    ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto("https://www.tesco.ie/account/login/en-IE?from=https%3A%2F%2Fwww.tesco.ie%2Fshop%2Fen-IE%2Ftrolley",
              wait_until="domcontentloaded")
    time.sleep(3)
    try:
        log(f"login page opened: {page.title()!r} {page.url[:80]}; waiting for sign-in (up to 15 min)")
    except Exception as e:
        log(f"login page opened (title unreadable: {e})")
    ok = False
    end = time.time() + 900
    while time.time() < end:
        try:
            names = {c["name"] for c in ctx.cookies("https://www.tesco.ie")}
            if ("OAuth.AccessToken" in names and "UUID" in names
                    and "/account/login" not in page.url and "/account/auth" not in page.url):
                ok = True
                break
        except Exception:
            pass
        time.sleep(2)
    if ok:
        time.sleep(3)
        cookies = [{"name": c["name"], "value": c["value"], "domain": c["domain"], "path": c["path"]}
                   for c in ctx.cookies("https://www.tesco.ie") if c["name"].startswith(KEEP)]
        OUT.write_text(json.dumps({"cookies": cookies, "loggedInAt": int(time.time())}), encoding="utf-8")
        log(f"signed in; saved {len(cookies)} cookies")
        try:
            page.set_content("<body style='font:20px sans-serif;padding:40px'>Signed in to Tesco. You can close this window.</body>")
            time.sleep(4)
        except Exception:
            pass
    else:
        log("timed out without sign-in")
    ctx.close()
