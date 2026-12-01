# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp>=1.26.0,<2",
#   "uvicorn>=0.34.0",
#   "starlette>=0.46.0",
#   "requests>=2.31",
#   "tzdata",
# ]
# ///
"""Tesco Ireland MCP: search tesco.ie, read and change the real trolley, favourites, past orders
and delivery slots, with interactive basket and product cards.

Sign in once with `uv run login.py`; the server then renews its token by itself until Tesco ends the sign-in.

    uv run tesco_server.py            # remote connector (Streamable HTTP on 127.0.0.1:8789/mcp)
    uv run tesco_server.py --stdio    # local MCP over stdio, for any MCP client

What the tools tell the model: a normal result carries no "in case of trouble" text, because a
model repeats such lines to the user every time. A failure carries only an error code. What a code
means, what the model may do and what the user can do is in tesco_troubleshoot, which is meant to
be read only after a failure. How to repair the server itself is never in there.
"""
import os, re, sys, json, time, base64, pathlib, threading, functools, traceback, requests
from urllib.parse import quote
import uvicorn
from typing import Any
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request

PORT = int(os.environ.get("PORT", "8789"))
HERE = pathlib.Path(__file__).parent
CONF = pathlib.Path(os.environ.get("USERPROFILE", str(pathlib.Path.home()))) / ".config" / "tesco-mcp"

def _setting(name):
    """Read a setting from the environment, else from ~/.config/tesco-mcp/config.json."""
    v = os.environ.get(name)
    if v: return v
    try: return json.loads((CONF / "config.json").read_text(encoding="utf-8")).get(name)
    except Exception: return None

# Public base URL of this server when it is exposed as a remote connector, including any secret
# path prefix (e.g. https://my-host.example/some-secret). Card images are proxied through it.
# Leave unset for local use; images then load straight from Tesco's CDN.
PUBLIC_BASE = (_setting("TESCO_PUBLIC_URL") or "").rstrip("/")
PUBLIC_ORIGIN = re.match(r"https?://[^/]+", PUBLIC_BASE).group(0) if PUBLIC_BASE else None
AUTH_FILE = CONF / "auth.json"
LOG = HERE / "server-log.txt"
XAPI = "https://xapi.tesco.com/"
APIKEY = "TvOSZJHlEk0pjniDGQFAc9Q59WGAR4dA"  # Tesco's public web key, same for every visitor
SITE = "https://www.tesco.ie"
MIN_BASKET = 45  # tesco.ie minimum basket for home delivery, in euro

mcp = FastMCP(
    "Tesco", stateless_http=True, host="127.0.0.1", port=PORT,
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

def log(m):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("[%m-%d %H:%M:%S] ") + str(m)[:2000] + "\n")
    except Exception:
        pass

# ─── auth ────────────────────────────────────────────────────────────────────

def _load_auth():
    try:
        return json.loads(AUTH_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}

def _exp(tok):
    try:
        p = tok.split(" ")[-1].split(".")[1]
        p += "=" * (-len(p) % 4)
        return int(json.loads(base64.urlsafe_b64decode(p))["exp"])
    except Exception:
        return 0

class TescoError(Exception):
    """A failure the model sees as a bare code (plus Tesco's own reason for TESCO_REJECTED)."""
    def __init__(self, code, detail=""):
        self.code, self.detail = code, detail
        super().__init__(code + (f": {detail}" if detail else "") + " (look the code up with tesco_troubleshoot)")

class AuthNeeded(TescoError):
    def __init__(self):
        super().__init__("SIGN_IN_EXPIRED")

def _coded(fn):
    """Tool wrapper: whatever goes wrong reaches the model as one of the handbook's codes."""
    @functools.wraps(fn)
    def w(*a, **k):
        try:
            return fn(*a, **k)
        except TescoError:
            raise
        except requests.RequestException as e:
            log(f"{fn.__name__}: unreachable: {str(e)[:200]}")
            raise TescoError("TESCO_UNREACHABLE") from None
        except Exception:
            log(f"{fn.__name__}: fault: " + traceback.format_exc()[-600:])
            raise TescoError("TOOL_FAULT") from None
    return w

# ─── self-renewal: session cookies from login.py + Tesco's refresh-token URL (no browser) ──
SESSION_FILE = CONF / "session.json"
REFRESH_URL = (SITE + "/account/auth/en-IE/refresh-token?soft-refresh=false&from="
               + quote(SITE + "/shop/en-IE/landing/groceries", safe=""))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
_refresh_lock = threading.Lock()
# Akamai's anti-bot cookies are made by a real browser and go stale about 2 hours after the login
# window opened; replaying stale ones gets the renewal blocked with HTTP 403, while sending none
# is fine. So they are never sent and never saved.
BOT_COOKIES = ("bm_", "_abck", "ak_bmsc", "akavpau", "_pxhd")

def _http_refresh():
    """Rotate the access token with the saved session cookies. Returns the new auth dict or raises."""
    data = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    s = requests.Session()
    for c in data.get("cookies", []):
        if c["name"].startswith(BOT_COOKIES):
            continue
        s.cookies.set(c["name"], c["value"], domain=c.get("domain") or "www.tesco.ie", path=c.get("path") or "/")
    r = s.get(REFRESH_URL, headers={"User-Agent": UA, "Accept": "text/html", "Accept-Language": "en-IE"},
              allow_redirects=False, timeout=25)
    tok = uuid = None
    for c in s.cookies:
        if c.name == "OAuth.AccessToken" and "tesco.ie" in (c.domain or "") and _exp(c.value) > (_exp(tok) if tok else 0):
            tok = c.value
        if c.name == "UUID" and "tesco.ie" in (c.domain or ""):
            uuid = c.value
    loc = r.headers.get("location", "")
    log(f"http refresh -> HTTP {r.status_code} -> {loc[:60]} new token until "
        + (time.strftime("%H:%M", time.localtime(_exp(tok))) if tok else "none"))
    if r.status_code in (403, 429):
        raise TescoError("TOOL_FAULT")
    if not tok or _exp(tok) < time.time() + 120 or "/account/login" in loc:
        raise AuthNeeded()
    keep = [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in s.cookies
            if "tesco.ie" in (c.domain or "") and not c.name.startswith(BOT_COOKIES)]
    SESSION_FILE.write_text(json.dumps({"cookies": keep, "loggedInAt": data.get("loggedInAt"),
                                        "refreshedAt": int(time.time())}), encoding="utf-8")
    a = {"token": tok, "uuid": requests.utils.unquote(uuid or _load_auth().get("uuid", "")),
         "saved": int(time.time()), "via": "http-refresh"}
    AUTH_FILE.write_text(json.dumps(a), encoding="utf-8")
    return a

def _auth(margin=300, force=False):
    a = _load_auth()
    if not force and a.get("token") and _exp(a["token"]) > time.time() + margin:
        return a
    if not SESSION_FILE.exists():
        raise AuthNeeded()
    with _refresh_lock:
        a = _load_auth()
        if not force and a.get("token") and _exp(a["token"]) > time.time() + margin:
            return a
        return _http_refresh()

def _keepalive():
    while True:
        time.sleep(600)
        try:
            if SESSION_FILE.exists():
                _auth(margin=900)
        except Exception as e:
            log(f"keepalive: {str(e)[:150]}")

def gql(ops, mfe="mfe-trolley", _retry=True, anon=False):
    """ops: list of (operationName, query, variables). Returns list of data dicts.
    anon=True sends no sign-in (product details and search work without one)."""
    a = {} if anon else _auth()
    tok = (a["token"] if a["token"].startswith("Bearer ") else "Bearer " + a["token"]) if a else None
    body = [{"operationName": n, "variables": v, "extensions": {"mfeName": mfe}, "query": q} for n, q, v in ops]
    h = {"Content-Type": "application/json", "Accept": "application/json", "x-apikey": APIKEY,
         "language": "en-IE", "region": "IE",
         "Origin": SITE, "Referer": SITE + "/shop/en-IE/",
         "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"}
    if tok:
        h.update({"authorization": tok, "customer-uuid": a.get("uuid", "")})
    r = requests.post(XAPI, headers=h, json=body, timeout=30)
    log(f"xapi {','.join(o[0] for o in ops)} -> HTTP {r.status_code}")
    if r.status_code in (401, 403):
        if anon or "<html" in r.text[:500].lower():   # blocked, not a sign-in matter
            raise TescoError("TOOL_FAULT")
        if _retry:   # token rejected early: renew once and try again
            _auth(force=True)
            return gql(ops, mfe, _retry=False)
        raise TescoError("TOOL_FAULT")   # a freshly renewed token was rejected too
    r.raise_for_status()
    out = []
    for item in r.json():
        if item.get("errors"):
            msgs = "; ".join(e.get("message", "") for e in item["errors"])[:500]
            log("gql errors: " + msgs)
            if not anon and any("auth" in (e.get("message", "").lower()) for e in item["errors"]):
                if _retry:
                    _auth(force=True)
                    return gql(ops, mfe, _retry=False)
                raise TescoError("TOOL_FAULT")
            if not item.get("data"):
                raise TescoError("TESCO_REJECTED", msgs[:200])
        out.append(item.get("data") or {})
    return out

# ─── shared product shape ───────────────────────────────────────────────────

PRODUCT = """id tpnb title brandName defaultImageUrl status isInFavourites
  sellers(type: TOP, limit: 1, offset: 0) { results { isForSale status
    price { actual unitPrice unitOfMeasure }
    promotions { id description startDate endDate attributes price { afterDiscount } } } }"""

def _img(u, size=300):
    if not u: return None
    return u.split("?")[0] + f"?h={size}&w={size}"

def _offer_size(text):
    """How many items a multi-buy offer needs, read from its text: "Any 2 for €6" → 2,
    "3 for 2" → 3, "Buy 2 get 1 free" → 3. None for single-item offers and meal deals."""
    t = (text or "").lower()
    if "meal deal" in t: return None
    m = re.search(r"buy\s+(\d+)\s+get\s+(\d+)", t)
    if m: return int(m.group(1)) + int(m.group(2))
    m = re.search(r"(?:^|\b)(?:any\s+)?(\d+)\s+for\s+(?:€|\d)", t)
    if m and int(m.group(1)) > 1: return int(m.group(1))
    return None

def _product(p):
    s = ((p.get("sellers") or {}).get("results") or [{}])[0] or {}
    price = s.get("price") or {}
    promos = []
    for x in (s.get("promotions") or []):
        text = x.get("description") or ""
        m = re.match(r"\s*€\s?(\d+(?:\.\d{1,2})?)(?![\d.])(?!\s*(?:each|for))", text)
        promos.append({"offerId": x.get("id"), "text": text, "from": (x.get("startDate") or "")[:10],
                       "until": (x.get("endDate") or "")[:10], "needs": _offer_size(text),
                       "clubcard": "CLUBCARD_PRICING" in (x.get("attributes") or []),
                       # single-item price read from the offer text (e.g. "€2.25 Save 25% Clubcard Price");
                       # None for multi-buys like "Any 3 for €8". Tesco's own afterDiscount field
                       # carries the regular price, so it is not used.
                       "offerPrice": float(m.group(1)) if m and "meal deal" not in text.lower() else None})
    return {"id": p.get("id"), "title": p.get("title"), "brand": p.get("brandName"),
            "price": price.get("actual"),
            "unitPrice": f"€{price.get('unitPrice')}/{price.get('unitOfMeasure')}" if price.get("unitPrice") else None,
            "offers": promos, "forSale": s.get("isForSale", p.get("status") == "AvailableForSale"),
            "favourite": p.get("isInFavourites"), "image": _img(p.get("defaultImageUrl")),
            "url": f"{SITE}/shop/en-IE/products/{p.get('id')}"}

# ─── tools ───────────────────────────────────────────────────────────────────

@mcp.tool()
@_coded
def tesco_status() -> dict[str, Any]:
    """Whether the Tesco Ireland sign-in is working right now. Only for when the user asks about
    the connection: the other tools check the sign-in themselves, so never call this first."""
    try:
        a = _auth()
    except TescoError as e:
        return {"ok": False, "error": e.code}
    except Exception as e:
        log(f"tesco_status: {str(e)[:200]}")
        return {"ok": False, "error": "TESCO_UNREACHABLE" if isinstance(e, requests.RequestException) else "TOOL_FAULT"}
    sess = {}
    try:
        sess = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    li = sess.get("loggedInAt")
    return {"ok": True, "tokenExpires": time.strftime("%H:%M", time.localtime(_exp(a["token"]))),
            "autoRenew": bool(sess), "loggedInOn": time.strftime("%Y-%m-%d", time.localtime(li)) if li else None}

# ─── troubleshooting handbook: read only after a failure, one entry per code ────────────────
# Each entry: what happened, what the model may do, what the user can do. Never how to repair
# the server. A known fault may get a rough "known" line saying what is going on, nothing more.
HANDBOOK = {
    "SIGN_IN_EXPIRED": {
        "what": "The user's Tesco sign-in has run out. The trolley, favourites, past orders and delivery slots don't work; search and product details still do.",
        "model": "Nothing. Don't try to get around it with a browser or any other way.",
        "user": "On the computer running this server, run `uv run login.py` in the project folder and sign in to tesco.ie in the window that opens; it closes by itself. Then try again."},
    "TESCO_UNREACHABLE": {
        "what": "Tesco couldn't be reached this time, or had a temporary error on its side. Usually passes.",
        "model": "Try once more after a moment. If it still fails, tell the user Tesco can't be reached right now.",
        "user": "Nothing."},
    "TESCO_REJECTED": {
        "what": "Tesco didn't accept the request; its reason follows the code. Nothing to do with the sign-in, usually the request itself: an unknown product id, a product no longer sold, a slot that is full.",
        "model": "Adjust the request to that reason and try again, or tell the user the reason.",
        "user": "Nothing."},
    "TOOL_FAULT": {
        "what": "The Tesco tool itself has a fault. It is not a sign-in problem, and signing in again won't help.",
        "model": "Try once more after a few minutes. If it still fails, only tell the user the Tesco tool isn't working right now. Don't investigate, don't try to repair it, don't ask the user to sign in again.",
        "user": "Nothing."},
}

@mcp.tool()
@_coded
def tesco_troubleshoot(code: str) -> dict[str, Any]:
    """Only after another Tesco tool has returned an error code: pass that code to learn what it
    means and what can be done. Never call it while the tools are working."""
    m = re.match(r"[A-Z_]+", str(code).strip().upper())   # tolerate the whole error line
    c = m.group(0) if m else ""
    return HANDBOOK.get(c) or {"error": "unknown code", "codes": list(HANDBOOK)}

SEARCH_Q = "query Search($query: String!, $page: Int = 1, $count: Int) { search(query: $query, page: $page, count: $count) { results { node { ... on ProductType { " + PRODUCT + " } } } } }"

_auth_down_until = [0.0]

def _signed_in():
    """Whether the Tesco sign-in is usable right now. Tools that don't need it fall back to
    anonymous calls instead of failing; after a failure, don't retry the renewal for 5 min."""
    a = _load_auth()
    if a.get("token") and _exp(a["token"]) > time.time() + 60:   # e.g. just renewed by another call
        _auth_down_until[0] = 0
        return True
    if time.time() < _auth_down_until[0]:
        return False
    try:
        _auth()
        _auth_down_until[0] = 0
        return True
    except Exception as e:
        log(f"no sign-in, using anonymous calls: {str(e)[:120]}")
        _auth_down_until[0] = time.time() + 300
        return False


@mcp.tool()
@_coded
def search_products(queries: list[str], count: int = 8) -> dict[str, Any]:
    """Search Tesco Ireland (tesco.ie) products. Pass several queries at once (e.g. ["milk",
    "bread"]) — they go in one request. Returns id, title, price, unit price, Clubcard
    and other offers, image and link per product. Use the id with update_basket."""
    queries = [q for q in queries if q.strip()][:12]
    signed = _signed_in()
    data = gql([("Search", SEARCH_Q, {"query": q, "page": 1, "count": max(1, min(count, 24))}) for q in queries],
               mfe="mfe-plp", anon=not signed)
    res = {}
    for q, d in zip(queries, data):
        nodes = (((d.get("search") or {}).get("results")) or [])
        res[q] = [_product(n["node"]) for n in nodes if n.get("node") and n["node"].get("id")]
    return {"results": res, **({} if signed else {"signedIn": False})}

DETAIL_Q = ("query GetProduct($tpnc: String) { product(tpnc: $tpnc) { id title brandName defaultImageUrl "
            "details { features productMarketing packSize { value units } netContents numberOfUses "
            "ingredients allergens { name values } storage freezingInstructions { standardGuidelines } "
            "preparationAndUsage preparationGuidelines directions warnings safetyWarning recyclingInfo "
            "originInformation { title value } "
            "cookingInstructions { oven { chilled { instructions } frozen { instructions } } "
            "microwave { chilled { instructions } frozen { instructions } } cookingMethods { name instructions time } "
            "otherInstructions cookingGuidelines cookingPrecautions } "
            "nutrition { name value1 value2 value3 value4 } } } }")

def _clean(x):
    """Strip HTML from Tesco's text fields (bold allergens become **x**); drop empties."""
    if x is None: return None
    if isinstance(x, list):
        parts = [_clean(i) for i in x]
        parts = [i for i in parts if i]
        return parts or None
    t = re.sub(r"<(strong|b)>(.*?)</\1>", r"**\2**", str(x))   # Tesco marks allergens in bold
    t = re.sub(r"<[^>]+>", "", t).replace("\xa0", " ").strip()
    return t or None

def _detail(p):
    d = p.get("details") or {}
    ci = d.get("cookingInstructions") or {}
    cook = {}
    for how in ("oven", "microwave"):
        for state in ("chilled", "frozen"):
            steps = _clean(((ci.get(how) or {}).get(state) or {}).get("instructions"))
            if steps: cook[f"{how}_{state}"] = steps
    for m in ci.get("cookingMethods") or []:
        steps = _clean(m.get("instructions"))
        if steps: cook[_clean(m.get("name")) or "other"] = steps
    for k in ("otherInstructions", "cookingGuidelines", "cookingPrecautions"):
        v = _clean(ci.get(k))
        if v: cook[k] = v
    ingr = d.get("ingredients") or []
    out = {
        "id": p.get("id"), "title": p.get("title"), "brand": p.get("brandName"),
        "url": f"{SITE}/shop/en-IE/products/{p.get('id')}",
        "highlights": _clean(d.get("features")),
        "description": _clean(d.get("productMarketing")),
        "packSize": d.get("netContents") or ", ".join(f"{x.get('value')}{x.get('units')}" for x in d.get("packSize") or []) or None,
        "servings": _clean(d.get("numberOfUses")),
        "ingredients": _clean(", ".join(str(i) for i in ingr)) if ingr else None,
        "allergens": [{"name": a.get("name"), "info": _clean(a.get("values"))} for a in d.get("allergens") or []] or None,
        "storage": _clean(d.get("storage")),
        "freezing": _clean((d.get("freezingInstructions") or {}).get("standardGuidelines")),
        "cooking": cook or None,
        "preparation": _clean((d.get("preparationAndUsage") or []) + (d.get("preparationGuidelines") or [])
                              + (d.get("directions") or [] if isinstance(d.get("directions"), list) else [d.get("directions")])),
        "warnings": _clean([w for x in (d.get("warnings"), d.get("safetyWarning"))
                            for w in (x if isinstance(x, list) else [x])]),
        "origin": [f"{_clean(o.get('title'))}: {_clean(o.get('value'))}" for o in d.get("originInformation") or []] or None,
        "recycling": _clean(d.get("recyclingInfo")),
        "nutrition": [[_clean(r.get(k)) or "" for k in ("name", "value1", "value2", "value3")]
                      for r in d.get("nutrition") or []] or None,
    }
    return {k: v for k, v in out.items() if v}

@mcp.tool()
@_coded
def get_product(ids: list[str]) -> dict[str, Any]:
    """Full details of one or more Tesco Ireland products by id (from search, basket,
    favourites or orders): cooking / heating instructions (oven, microwave, chilled, frozen),
    storage and freezing, ingredients, allergens, nutrition table (per 100g and per serving),
    pack size and servings, origin, warnings. Use it to answer "how do I cook / heat / store
    this", "what's in it", "is it suitable for…" from Tesco's own label instead of searching
    the web. Works without the Tesco sign-in. Up to 10 ids in one request."""
    ids = [str(i).strip() for i in ids if str(i).strip()][:10]
    data = gql([("GetProduct", DETAIL_Q, {"tpnc": i}) for i in ids], mfe="mfe-pdp", anon=True)
    res = {}
    for i, d in zip(ids, data):
        p = d.get("product")
        res[i] = _detail(p) if p else {"error": "product not found"}
    return {"products": res}

OFFER_Q = ("query PromotionsById($id: ID!, $page: Int, $count: Int) { promotions: promotion("
           "id: $id, page: $page, count: $count) { id info { total page count } "
           "products { ... on ProductType { " + PRODUCT + " } } } }")

def _offer_products(offer_id, signed):
    prods, page, total = [], 1, None
    while page <= 5:
        d = gql([("PromotionsById", OFFER_Q, {"id": str(offer_id), "page": page, "count": 48})],
                mfe="mfe-promotions", anon=not signed)[0].get("promotions") or {}
        got = [_product(x) for x in d.get("products") or [] if x and x.get("id")]
        prods += got
        total = (d.get("info") or {}).get("total") or len(prods)
        if not got or len(prods) >= total: break
        page += 1
    return prods, total

@mcp.tool()
@_coded
def get_offer_products(offer_id: str) -> dict[str, Any]:
    """Every product in one Tesco Ireland offer (the list you see when you tap an offer in the app),
    by the offerId that search, basket, favourites and get_basket's offerGroups return. Use it to
    complete a multi-buy ("Any 3 for €8" etc.) instead of searching by keyword. Works without the
    Tesco sign-in; when signed in, each product also shows how many are already in the trolley."""
    signed = _signed_in()
    prods, total = _offer_products(offer_id, signed)
    if not prods:
        return {"offerId": offer_id, "error": "No products in this offer: the id may be wrong or the offer has ended."}
    inb = {i["id"]: i["quantity"] for i in _basket()["items"]} if signed else {}
    off = next((o for o in prods[0]["offers"] if o.get("offerId") == str(offer_id)), None) or {}
    for p in prods:
        p["inBasket"] = inb.get(p["id"], 0)
        # the offer itself is stated once at the top; keep only other offers a product is also in
        p["offers"] = [o for o in p["offers"] if o.get("offerId") != str(offer_id)]
    return {"offerId": offer_id, "offer": off.get("text"), "needs": off.get("needs"),
            "from": off.get("from"), "until": off.get("until"), "total": total, "products": prods,
            **({} if signed else {"signedIn": False})}

BASKET_Q = ("query GetBasket { basket { id isInAmend amendOrderId guidePrice totalPrice savings "
            "slot { start end status charge } items { id quantity cost product { ... on ProductType { " + PRODUCT + " } } } } }")
TOTALS_Q = "query GetBasket { basket { id isInAmend guidePrice totalPrice savings items { id quantity cost product { id title } } } }"

def _slot(slot):
    return {"start": slot.get("start"), "end": slot.get("end"), "status": slot.get("status"),
            "charge": slot.get("charge")} if slot else None

def _totals(b):
    guide = b.get("guidePrice")
    if guide is None:
        guide = round(sum((i.get("cost") or 0) for i in (b.get("items") or [])), 2)
    return {"guidePrice": guide, "totalWithCharges": b.get("totalPrice"), "savings": b.get("savings"),
            "minimumBasketShortfall": round(max(0, MIN_BASKET - (guide or 0)), 2)}

def _basket():
    b = gql([("GetBasket", BASKET_Q, {})])[0].get("basket") or {}
    items = []
    for it in b.get("items") or []:
        p = _product(it.get("product") or {})
        p.update({"quantity": it.get("quantity"), "lineTotal": it.get("cost")})
        items.append(p)
    return {"orderId": b.get("id"), "amendingOrder": b.get("isInAmend"), "items": items,
            "offerGroups": _offer_groups(items),
            "itemCount": sum(int(i["quantity"] or 0) for i in items), "lines": len(items),
            **_totals(b), "slot": _slot(b.get("slot") or {}), "url": SITE + "/shop/en-IE/trolley"}

def _offer_groups(items):
    """Group trolley lines by multi-buy offer id and work out how many more items each group
    needs to complete the deal (Tesco's own "missed" flag isn't reliable)."""
    groups = {}
    today = time.strftime("%Y-%m-%d")
    for i in items:
        for o in i["offers"]:
            if not o.get("offerId") or not o.get("needs"): continue
            g = groups.setdefault(o["offerId"], {"offerId": o["offerId"], "offer": o["text"], "needs": o["needs"],
                                                  "from": o.get("from"), "until": o.get("until"), "quantity": 0, "items": []})
            g["quantity"] += int(i["quantity"] or 0)
            g["items"].append({"id": i["id"], "title": i["title"], "quantity": i["quantity"]})
    out = []
    for g in groups.values():
        rest = g["quantity"] % g["needs"]
        g["missing"] = g["needs"] - rest if rest else 0
        g["complete"] = g["missing"] == 0
        if g.get("from") and g["from"] > today:
            g["note"] = f"This offer starts on {g['from']}; it may not apply to an order placed before then."
        out.append(g)
    out.sort(key=lambda g: g["complete"])
    return out

@mcp.tool()
@_coded
def get_basket() -> dict[str, Any]:
    """Read the user's real Tesco Ireland trolley: every line with quantity, line total (after
    offers), offers (each with its offerId), image; Tesco's guide price, total with charges,
    savings; how far below the €45 minimum it is; booked slot. offerGroups lists every multi-buy
    offer in the trolley ("Any 3 for €8", "3 for 2"…) with how many items it needs, how many are
    in the trolley and how many are missing; to fill a gap, call get_offer_products with that
    offerId and pick from the offer's own product list."""
    return _basket()

UPDATE_Q = "mutation UpdateBasket($items: [BasketLineItemInputType], $orderId: ID) { basket(items: $items, orderId: $orderId) { id updates { items { id successful } } } }"

@mcp.tool()
@_coded
def update_basket(items: list[dict]) -> dict[str, Any]:
    """Set quantities in the user's real Tesco Ireland trolley. items: [{"id": "<product id>",
    "quantity": n}] — the new total quantity for that product, 0 removes it. Several at once.
    Returns only the changed lines plus the new totals (call get_basket for the whole trolley).
    This changes their real trolley (it never places an order). If the trolley is currently an
    order being amended it refuses, because changes would go straight into that order."""
    b = gql([("GetBasket", "query GetBasket { basket { id isInAmend } }", {})])[0].get("basket") or {}
    if b.get("isInAmend"):
        return {"ok": False, "error": "The trolley is an order being amended, so changes would go straight into "
                                      "that order. Check with the user first."}
    lines = [{"adjustment": False, "id": str(i["id"]), "newValue": int(i.get("quantity", 1)), "newUnitChoice": "pcs"}
             for i in items]
    d = gql([("UpdateBasket", UPDATE_Q, {"orderId": b.get("id"), "items": lines})])[0]
    ups = (((d.get("basket") or {}).get("updates") or {}).get("items")) or []
    nb = gql([("GetBasket", TOTALS_Q, {})])[0].get("basket") or {}
    by_id = {str(it.get("product", {}).get("id")): it for it in nb.get("items") or []}
    changed = []
    for l in lines:
        it = by_id.get(l["id"])
        changed.append({"id": l["id"], "title": (it or {}).get("product", {}).get("title"),
                        "quantity": (it or {}).get("quantity", 0), "lineTotal": (it or {}).get("cost", 0)})
    return {"ok": all(u.get("successful") for u in ups) if ups else True, "changed": changed,
            "lines": len(nb.get("items") or []),
            "itemCount": sum(int(it.get("quantity") or 0) for it in nb.get("items") or []), **_totals(nb)}

FAV_Q = ("query GetFavourites($page: Int, $count: Int) { favourites(page: $page, count: $count) { "
         "info { total page count } products { " + PRODUCT + " } } }")

def _all_favourites():
    out, page = [], 1
    while page <= 10:
        d = gql([("GetFavourites", FAV_Q, {"page": page, "count": 100})], mfe="mfe-favourites")[0]
        f = d.get("favourites") or {}
        prods = f.get("products") or []
        out += [_product(p) for p in prods]
        total = (f.get("info") or {}).get("total") or 0
        if not prods or len(out) >= total:
            break
        page += 1
    return out

@mcp.tool()
@_coded
def get_favourites(full: bool = False) -> dict[str, Any]:
    """All of the user's Tesco favourites (every page) — the 'old favourites' to mix with new
    things when building a basket. Compact by default (id, title, price, Clubcard/offer text,
    whether for sale); full=true adds unit price, images and links."""
    prods = _all_favourites()
    if not full:
        prods = [{"id": p["id"], "title": p["title"], "price": p["price"], "forSale": p["forSale"],
                  "offer": (next((o for o in p["offers"] if o["clubcard"]), None) or (p["offers"] or [None])[0] or {}).get("text"),
                  "offerId": (next((o for o in p["offers"] if o["clubcard"]), None) or (p["offers"] or [None])[0] or {}).get("offerId"),
                  "offerPrice": (next((o for o in p["offers"] if o["clubcard"]), None) or (p["offers"] or [None])[0] or {}).get("offerPrice")}
                 for p in prods]
    return {"count": len(prods), "products": prods}

ORDERS_Q = ("query GetAllOrders { orders { id orderNo status guidePrice totalPrice "
            "slot { start end charge status } items { quantity cost product { id title brandName } } } }")

def _orders():
    return gql([("GetAllOrders", ORDERS_Q, {})], mfe="mfe-orders")[0].get("orders") or []

@mcp.tool()
@_coded
def get_orders() -> dict[str, Any]:
    """The user's Tesco Ireland orders (past and upcoming): the real order number (as in Tesco's
    emails, e.g. 1234-5678-901), status, delivery slot, item count, guide price and total paid
    including charges. Use get_order_items for what was in an order."""
    out = []
    for o in _orders():
        it = o.get("items") or []
        out.append({"orderNo": o.get("orderNo"), "status": o.get("status"), "slot": o.get("slot"),
                    "lines": len(it), "itemCount": sum(int(x.get("quantity") or 0) for x in it),
                    "guidePrice": o.get("guidePrice"), "totalWithCharges": o.get("totalPrice")})
    return {"orders": out}

@mcp.tool()
@_coded
def get_order_items(order_nos: list[str]) -> dict[str, Any]:
    """What was in one or more Tesco orders: per line the product id, title, brand, quantity and
    line cost. order_nos are the real order numbers from get_orders (e.g. "1234-5678-901")."""
    want = {str(n).strip() for n in order_nos}
    res = {}
    for o in _orders():
        if o.get("orderNo") in want:
            res[o["orderNo"]] = {"status": o.get("status"), "slot": o.get("slot"),
                                 "items": [{"id": (x.get("product") or {}).get("id"),
                                            "title": (x.get("product") or {}).get("title"),
                                            "brand": (x.get("product") or {}).get("brandName"),
                                            "quantity": x.get("quantity"), "cost": x.get("cost")}
                                           for x in o.get("items") or []]}
    missing = sorted(want - set(res))
    return {"orders": res, **({"notFound": missing} if missing else {})}

SLOTS_Q = ("query DeliverySlots($start: String, $end: String) { delivery(start: $start, end: $end) { "
           "id start end charge status group } }")
BOOK_Q = ("mutation Fulfilment($slotId: ID, $action: SlotActions) { fulfilment(slotId: $slotId, action: $action) { "
          "slot { id status start end reservationExpiry } } }")

def _local(iso):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Dublin"))
    except Exception:
        return None

_slot_ids: dict[str, str] = {}

@mcp.tool()
@_coded
def get_delivery_slots(start: str = "", days: int = 7) -> dict[str, Any]:
    """Available Tesco Ireland home-delivery slots, grouped by day (Dublin time), each with its
    charge and its start ("YYYY-MM-DD HH:MM", Dublin time) to pass to book_delivery_slot. start = YYYY-MM-DD (default today),
    days = how many days to show (max 21). Also says which slot the trolley currently holds."""
    from datetime import date, timedelta
    d0 = date.fromisoformat(start) if start else date.today()
    d1 = d0 + timedelta(days=max(1, min(int(days), 21)))
    r, b = gql([("DeliverySlots", SLOTS_Q, {"start": d0.isoformat(), "end": d1.isoformat()}),
                ("GetBasket", "query GetBasket { basket { slot { start end status charge } } }", {})], mfe="mfe-slots")
    by_day = {}
    for sl in r.get("delivery") or []:
        if sl.get("status") != "Available":
            continue
        a, z = _local(sl["start"]), _local(sl["end"])
        if not a or not z:
            continue
        key = a.strftime("%Y-%m-%d %a")
        short = f"{a:%Y-%m-%d %H:%M}"
        _slot_ids[short] = sl["id"]
        by_day.setdefault(key, []).append({"time": f"{a:%H:%M}–{z:%H:%M}", "charge": sl.get("charge"), "slot": short})
    return {"days": by_day, "current": _slot((b.get("basket") or {}).get("slot") or {})}

@mcp.tool()
@_coded
def book_delivery_slot(slot: str, action: str = "BOOK") -> dict[str, Any]:
    """Reserve (BOOK) or release (UNBOOK) a Tesco Ireland delivery slot for the trolley. slot is
    the start shown by get_delivery_slots, "YYYY-MM-DD HH:MM" (Dublin time). Only call this after
    the user has explicitly chosen the slot. Booking only reserves the slot for a while; it does
    not place or pay for an order (checkout stays with the user on tesco.ie)."""
    action = "UNBOOK" if str(action).upper() == "UNBOOK" else "BOOK"
    slot = str(slot).strip()
    if slot not in _slot_ids:
        get_delivery_slots(start=slot[:10], days=1)
    slot_id = _slot_ids.get(slot)
    if not slot_id:
        return {"ok": False, "error": f"No available slot starting {slot} (it may have filled up). Check get_delivery_slots again."}
    d = gql([("Fulfilment", BOOK_Q, {"slotId": slot_id, "action": action})], mfe="mfe-slots")[0]
    sl = ((d.get("fulfilment") or {}).get("slot")) or {}
    a, z = _local(sl.get("start") or ""), _local(sl.get("end") or "")
    exp = _local(sl.get("reservationExpiry") or "")
    return {"action": action, "status": sl.get("status"),
            "slot": f"{a:%Y-%m-%d %a %H:%M}–{z:%H:%M}" if a and z else None,
            "reservedUntil": f"{exp:%Y-%m-%d %H:%M}" if exp else None}

# ─── cards (MCP Apps UI) ─────────────────────────────────────────────────────

VIEW_URI = "ui://tesco/view-v6.html"  # bump when the view or its CSP changes: clients cache by URI
META_UI = {"ui": {"resourceUri": VIEW_URI}, "ui/resourceUri": VIEW_URI}
_order = {"id": None}

IMG_HOST = "https://digitalcontent.api.tesco.com/"
_img_cache: dict[str, tuple] = {}

def _proxied(u):
    """With TESCO_PUBLIC_URL set, card images go through this server instead of Tesco's CDN."""
    if not PUBLIC_BASE or not u or not u.startswith(IMG_HOST): return u
    return f"{PUBLIC_BASE}/img/" + u[len(IMG_HOST):]

def _card_item(p):
    off = next((o for o in p["offers"] if o["clubcard"]), None) or (p["offers"][0] if p["offers"] else None)
    return {"id": p["id"], "title": p["title"], "image": (p["image"] or "").replace("h=300&w=300", "h=120&w=120") or None,
            "price": p["price"], "unitPrice": p["unitPrice"], "offer": off["text"] if off else None,
            "offerPrice": off["offerPrice"] if off else None,
            "clubcard": bool(off and off["clubcard"]), "regular": bool(p.get("favourite")),
            "forSale": p["forSale"], "url": p["url"]}

def _basket_card(b):
    items = []
    for i in b["items"]:
        c = _card_item(i); c.update({"quantity": i["quantity"], "lineTotal": i["lineTotal"]}); items.append(c)
    _order["id"] = b["orderId"]
    return {"kind": "basket", "items": items, "itemCount": b["itemCount"], "total": b["guidePrice"],
            "shortfall": b["minimumBasketShortfall"], "slot": b["slot"], "amending": b["amendingOrder"],
            "url": b["url"]}

# "message" is what the card shows the user; the model gets the same code as from any other tool.
CARD_MSG = {"SIGN_IN_EXPIRED": "Tesco sign-in has expired. Run `uv run login.py` on the computer running the server to sign in again.",
            "TESCO_UNREACHABLE": "Can't reach Tesco right now.", "TOOL_FAULT": "The Tesco tool has a problem right now."}

def _err_card(e):
    if isinstance(e, TescoError):
        code = e.code
    else:
        code = "TESCO_UNREACHABLE" if isinstance(e, requests.RequestException) else "TOOL_FAULT"
        log(f"card: {code}: {str(e)[:200]}")
    return {"kind": "error", "code": code,
            "message": CARD_MSG.get(code) or ("Tesco didn't accept this: " + getattr(e, "detail", ""))}

@mcp.tool(meta=META_UI)
def show_basket() -> dict[str, Any]:
    """Show the user's real Tesco Ireland trolley as an interactive card: photos, offers, quantity
    − / + buttons and remove (with undo) that change the real trolley, total and distance to the
    €45 minimum. Use this whenever you hand a basket to the user to review."""
    try:
        return _basket_card(_basket())
    except Exception as e:
        return _err_card(e)

BYID_Q = "query GetProduct($tpnc: String) { product(tpnc: $tpnc) { " + PRODUCT + " } }"

def _products_by_id(ids, basket_items):
    """Products by id, in the order given: lines already in the trolley come straight from the trolley
    data (with their quantity); the rest are looked up by id (works without the sign-in)."""
    inb = {i["id"]: i for i in basket_items}
    rest = [i for i in ids if i not in inb]
    found = {}
    if rest:
        for i, d in zip(rest, gql([("GetProduct", BYID_Q, {"tpnc": i}) for i in rest], mfe="mfe-pdp", anon=True)):
            p = d.get("product")
            if p and p.get("id"): found[i] = _product(p)
    out, missing = [], []
    for i in ids:
        if i in inb: out.append(dict(_card_item(inb[i]), quantity=inb[i]["quantity"]))
        elif i in found: out.append(dict(_card_item(found[i]), quantity=0))
        else: missing.append(i)
    return out, missing

@mcp.tool(meta=META_UI)
def show_products(queries: list[str] | None = None, count: int = 6, ids: list[str] | None = None) -> dict[str, Any]:
    """Show Tesco Ireland products as an interactive card the user can pick from: each product has a
    photo, price, offer, and an Add button / quantity stepper that changes the real trolley. Either
    search by queries (e.g. 'swap the toothpaste'), or pass exact product ids (from the basket, search,
    favourites, orders or an offer) to show just those products, in that order — use ids whenever you
    already know which products you mean, e.g. a few lines of the trolley, so a name search can't
    pick the wrong one. Both can be given in one call."""
    try:
        queries = [q for q in (queries or []) if q.strip()]
        ids = list(dict.fromkeys(str(i).strip() for i in (ids or []) if str(i).strip()))[:24]
        signed = _signed_in()
        basket_items = _basket()["items"] if signed else []
        groups = []
        if ids:
            items, missing = _products_by_id(ids, basket_items)
            groups.append({"query": "Selected products", "items": items})
            if missing: groups.append({"query": "Not found: " + ", ".join(missing), "items": []})
        if queries:
            inb = {i["id"]: i["quantity"] for i in basket_items}
            r = search_products(queries, count)["results"]
            groups += [{"query": q, "items": [dict(_card_item(p), quantity=inb.get(p["id"], 0)) for p in ps]}
                       for q, ps in r.items()]
        return {"kind": "products", "groups": groups, "signedIn": signed}
    except Exception as e:
        return _err_card(e)

@mcp.tool(meta=META_UI)
def show_offer(offer_id: str) -> dict[str, Any]:
    """Show every product in one Tesco Ireland offer as a pick-from card (same card as
    show_products), so the user can fill a multi-buy themselves with the Add / − + buttons."""
    try:
        signed = _signed_in()
        prods, _ = _offer_products(offer_id, signed)
        inb = {i["id"]: i["quantity"] for i in _basket()["items"]} if signed else {}
        off = next((o for p in prods[:1] for o in p["offers"] if o.get("offerId") == str(offer_id)), None) or {}
        return {"kind": "products", "signedIn": signed,
                "groups": [{"query": off.get("text") or f"Offer {offer_id}",
                            "items": [dict(_card_item(p), quantity=inb.get(p["id"], 0)) for p in prods]}]}
    except Exception as e:
        return _err_card(e)

@mcp.tool(meta={"ui": {"visibility": ["app"]}})
def set_quantity(id: str, quantity: int) -> dict[str, Any]:
    """Set one product's quantity in the real trolley (0 removes). Only the cards call this."""
    try:
        oid = _order["id"] or _basket()["orderId"]
        lines = [{"adjustment": False, "id": str(id), "newValue": max(0, int(quantity)), "newUnitChoice": "pcs"}]
        d = gql([("UpdateBasket", UPDATE_Q, {"orderId": oid, "items": lines})])[0]
        ups = (((d.get("basket") or {}).get("updates") or {}).get("items")) or []
        ok = all(u.get("successful") for u in ups) if ups else True
        card = _basket_card(_basket())
        card["ok"] = ok
        card["changed"] = {"id": str(id), "quantity": max(0, int(quantity))}
        return card
    except Exception as e:
        return _err_card(e)

def _img_data(u):
    if PUBLIC_BASE and u and u.startswith(f"{PUBLIC_BASE}/img/"):   # proxied card URLs
        u = IMG_HOST + u[len(f"{PUBLIC_BASE}/img/"):]
    if not u or not u.startswith(IMG_HOST):
        log(f"img skipped (not a Tesco image URL): {str(u)[:60]}"); return None
    if u in _img_cache:
        body, ct = _img_cache[u]
    else:
        try:
            r = requests.get(u, timeout=15, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/158.0.0.0"})
        except Exception as e:
            log(f"img fail {u[-40:]}: {e}"); return None
        if not r.ok:
            log(f"img {r.status_code} {u[-40:]}"); return None
        body, ct = r.content, r.headers.get("content-type", "image/jpeg").split(";")[0]
        if len(_img_cache) > 1500: _img_cache.clear()
        _img_cache[u] = (body, ct)
    return f"data:{ct};base64," + base64.b64encode(body).decode()

@mcp.tool(meta={"ui": {"visibility": ["app"]}})
def get_images(urls: list[str]) -> dict[str, Any]:
    """Product photos for the cards, as data: URLs. Only the cards call this."""
    from concurrent.futures import ThreadPoolExecutor
    urls = [u for u in urls if isinstance(u, str)][:12]
    with ThreadPoolExecutor(6) as ex:
        datas = list(ex.map(_img_data, urls))
    log(f"get_images {len(urls)} -> {sum(1 for d in datas if d)} ok")
    return {"images": {u: d for u, d in zip(urls, datas) if d}}

@mcp.resource(VIEW_URI, mime_type="text/html;profile=mcp-app",
              meta={"ui": {"csp": {"resourceDomains": ["https://unpkg.com", "https://digitalcontent.api.tesco.com"] + ([PUBLIC_ORIGIN] if PUBLIC_ORIGIN else [])}}})
def view() -> str:
    return (HERE / "tesco_view.html").read_text(encoding="utf-8")

@mcp.custom_route("/img/{path:path}", methods=["GET"])
async def img(request: Request):
    from starlette.responses import Response
    path = request.path_params["path"]
    log(f"img request {path[-30:]} from {request.headers.get('user-agent', '')[:60]}")
    if not re.fullmatch(r"v2/media/[\w\-/]+\.(jpe?g|png|webp)", path):
        return Response(status_code=404)
    u = IMG_HOST + path + (("?" + request.url.query) if request.url.query else "")
    if u not in _img_cache:
        def get():
            return requests.get(u, timeout=15, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/158.0.0.0"})
        import anyio
        try:
            r = await anyio.to_thread.run_sync(get)
        except Exception as e:
            log(f"img fail {path[-40:]}: {e}")
            return Response(status_code=502)
        if not r.ok:
            log(f"img {r.status_code} {path[-40:]}")
            return Response(status_code=r.status_code)
        if len(_img_cache) > 1500: _img_cache.clear()
        _img_cache[u] = (r.content, r.headers.get("content-type", "image/jpeg"))
    body, ct = _img_cache[u]
    log(f"img served {path[-24:]} ({len(body)} B)")
    return Response(body, media_type=ct, headers={"Cache-Control": "public, max-age=86400", "Access-Control-Allow-Origin": "*"})

if __name__ == "__main__":
    threading.Thread(target=_keepalive, daemon=True).start()
    if "--stdio" in sys.argv[1:]:
        log("starting (stdio)")
        mcp.run("stdio")
    else:
        log("starting on port %d" % PORT)
        uvicorn.run(mcp.streamable_http_app(), host="127.0.0.1", port=PORT, log_level="warning")
