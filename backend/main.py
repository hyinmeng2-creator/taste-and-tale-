"""Taste & Tale — FastAPI backend.

Run:  uvicorn main:app --host 0.0.0.0 --port 8000  (from app/backend)
"""
import base64
import hashlib
import hmac
import html
import io
import json
import os
import pathlib
import re
import secrets
import sqlite3
import urllib.request
from string import Template
from typing import Optional, List

import qrcode
from PIL import Image
from fastapi import FastAPI, HTTPException, Request, Response, Depends, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from opencc import OpenCC

import db
import llm

CC_T2S = OpenCC("t2s")


def base_url(request: Request) -> str:
    """Resolve the public base URL the QR codes should point at.

    Hosting dashboards are easy to paste into, so the configured value is
    sanitised first: anything that is not a clean http(s) URL is ignored.
    Railway exposes RAILWAY_PUBLIC_DOMAIN, which is preferred over a malformed
    override, and the request host is the last fallback.
    """
    raw = os.environ.get("PUBLIC_BASE_URL", "") or ""
    m = re.search(r"https?://[^\s`'\"<>()\[\]]+", raw)
    if m:
        return m.group(0).rstrip("/,;")
    dom = (os.environ.get("RAILWAY_PUBLIC_DOMAIN", "") or "").strip().strip("`'\"")
    if dom:
        return "https://" + dom.rstrip("/")
    return str(request.base_url).rstrip("/")


def norm_cn(s: str) -> str:
    """Traditional -> simplified, so a traditional query matches the simplified corpus."""
    return CC_T2S.convert(s or "").strip().lower()

ROOT = db.ROOT
FRONTEND = ROOT / "frontend" / "index.html"

# Dish recommendation tags shown on the guest menu.
DISH_TAGS = {
    "signature": ("招牌", "Signature"),
    "recommended": ("推荐", "Chef's Recommendation"),
    "specialty": ("特色", "Specialty"),
    "limited": ("限定", "Limited"),
}

# Eight free templates, grouped by the kind of small shop they suit.
# Each entry carries its own palette, typeface mood, layout skeleton and header caption.
STYLES = {
    "cha": {
        "label": "茶记 Cha Chaan Teng", "shop": "茶餐厅 / 冰室",
        "paper": "#FFFDF6", "ink": "#1B1B1B", "accent": "#B3261E",
        "cap": "TEA · NOODLES · ROAST", "font": "sans", "layout": "ticket",
    },
    "roast": {
        "label": "烧腊档 Roast Meat", "shop": "烧腊店",
        "paper": "#F7EFE2", "ink": "#2A1612", "accent": "#8C2B1A",
        "cap": "SIU MEI · RICE · NOODLES", "font": "bold", "layout": "ticket",
    },
    "noodle": {
        "label": "面家 Noodle House", "shop": "粉面店",
        "paper": "#F2F1EC", "ink": "#1E211D", "accent": "#9A7B2E",
        "cap": "NOODLES · CONGEE · SOUP", "font": "hand", "layout": "bowl",
    },
    "breakfast": {
        "label": "晨光早餐 Breakfast", "shop": "早餐 / 粥品店",
        "paper": "#FDF6EA", "ink": "#3A2A1C", "accent": "#D08A3E",
        "cap": "MORNING · CONGEE · TOAST", "font": "round", "layout": "morning",
    },
    "dimsum": {
        "label": "茶楼 Dim Sum", "shop": "点心茶楼",
        "paper": "#F1ECDD", "ink": "#24301F", "accent": "#5C7A4A",
        "cap": "DIM SUM · TEA · YUM CHA", "font": "serif", "layout": "grid",
    },
    "snack": {
        "label": "小食街 Snack Stall", "shop": "街头小食 / 夜宵",
        "paper": "#171512", "ink": "#F4E9D6", "accent": "#E0A32E",
        "cap": "OPEN TILL LATE · STREET FOOD", "font": "bold", "layout": "cards",
    },
    "seafood": {
        "label": "海排 Seafood Dai Pai Dong", "shop": "海鲜排档",
        "paper": "#122027", "ink": "#E9EFEA", "accent": "#6FA89A",
        "cap": "SEAFOOD · DAI PAI DONG", "font": "bold", "layout": "seafood",
    },
    "heritage": {
        "label": "老字号 Heritage", "shop": "家常小菜",
        "paper": "#F3EBDC", "ink": "#2A1E16", "accent": "#7C2B1E",
        "cap": "SINCE 1962 · 傳 家", "font": "serif", "layout": "classic",
    },
    # Premium, preview-only.
    "artisan": {
        "label": "精品 Artisan", "shop": "手作小店",
        "paper": "#FBF6EE", "ink": "#2B2118", "accent": "#9C6B30",
        "cap": "HANDCRAFTED · 手作滋味", "font": "serif", "layout": "classic", "premium": True,
    },
    "minimal": {
        "label": "极简 Minimal", "shop": "现代轻食",
        "paper": "#F4F4F1", "ink": "#141414", "accent": "#C8A45D",
        "cap": "CLEAN · EVERYDAY", "font": "sans", "layout": "classic", "premium": True,
    },
    "bar": {
        "label": "酒牌 Bar & Bites", "shop": "酒吧小食",
        "paper": "#101820", "ink": "#E8E2D4", "accent": "#8FB8A8",
        "cap": "DRINKS & SMALL PLATES", "font": "sans", "layout": "seafood", "premium": True,
    },
}

# Legacy template ids saved by older builds map onto the nearest current free template.
LEGACY_STYLE = {"night": "snack"}

FREE_STYLES = {k for k, v in STYLES.items() if not v.get("premium")}


def clean_tag(tag: Optional[str]) -> str:
    t = (tag or "").strip().lower()
    return t if t in DISH_TAGS else ""


def free_style(s: Optional[str], fallback: str = "cha") -> str:
    """Resolve a saved style id; premium/legacy ids fall back to a free template."""
    s = LEGACY_STYLE.get(s, s)
    return s if s in FREE_STYLES else fallback


app = FastAPI(title="Taste & Tale")

UPLOAD_DIR = ROOT / "data" / "uploads"


# ---------------------------------------------------------------- dish photo / visual id
def image_hash(img: Image.Image) -> str:
    """8x8 average hash: 64 bits, robust to re-compression and printing."""
    g = img.convert("L").resize((8, 8))
    px = list(g.getdata())
    avg = sum(px) / len(px)
    return "".join("1" if p >= avg else "0" for p in px)


def hamming(a: str, b: str) -> int:
    return sum(1 for x, y in zip(a, b) if x != y)


@app.post("/api/dishes/{dish_id}/photo")
def upload_photo(dish_id: int, payload: dict, request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(401, "Please sign in first.")
    con = db.connect()
    row = con.execute(
        """SELECT d.*, m.user_id FROM dishes d JOIN menus m ON m.id = d.menu_id WHERE d.id = ?""",
        (dish_id,),
    ).fetchone()
    if not row or row["user_id"] != user["id"]:
        con.close()
        raise HTTPException(404, "Dish not found.")
    data = (payload.get("image") or "").split(",", 1)[-1]
    if not data:
        raise HTTPException(400, "No image data.")
    raw = base64.b64decode(data)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    name = f"d{dish_id}_{secrets.token_hex(6)}.jpg"
    path = UPLOAD_DIR / name
    img = Image.open(io.BytesIO(raw)).convert("RGB")
    img.thumbnail((900, 900))
    img.save(path, "JPEG", quality=82)
    h = image_hash(img)
    con.execute(
        "UPDATE dishes SET photo_url=?, photo_path=?, photo_hash=? WHERE id=?",
        (f"/media/{name}", name, h, dish_id),
    )
    con.commit()
    con.close()
    db.log_event(user["id"], row["menu_id"], "dish_photo", row["name_zh"])
    return {"photo_url": f"/media/{name}", "hash": h}


@app.get("/media/{name}")
def media(name: str):
    path = UPLOAD_DIR / pathlib.Path(name).name
    if not path.exists():
        raise HTTPException(404, "Not found.")
    return FileResponse(path)


@app.post("/api/match_photo")
def match_photo(payload: dict):
    """Guest photographs a dish on the printed menu; we match it to the nearest stored photo."""
    menu_id = payload.get("menu_id")
    probe = payload.get("hash") or ""
    if not menu_id or len(probe) != 64:
        raise HTTPException(400, "Bad probe.")
    con = db.connect()
    rows = con.execute(
        "SELECT id, name_zh, photo_hash FROM dishes WHERE menu_id = ? AND photo_hash IS NOT NULL",
        (menu_id,),
    ).fetchall()
    con.close()
    scored = sorted(((hamming(probe, r["photo_hash"]), r["id"], r["name_zh"]) for r in rows), key=lambda x: x[0])
    if not scored:
        return {"matched": False, "reason": "no_photo"}
    dist, dish_id, name = scored[0]
    if dist <= 14:
        return {"matched": True, "dish_id": dish_id, "name_zh": name, "distance": dist}
    return {"matched": False, "reason": "no_match", "distance": dist}


@app.get("/api/dishes/{dish_id}/qr.png")
def dish_qr(dish_id: int, request: Request):
    con = db.connect()
    row = con.execute("SELECT menu_id FROM dishes WHERE id = ?", (dish_id,)).fetchone()
    con.close()
    if not row:
        raise HTTPException(404, "Dish not found.")
    base = base_url(request)
    img = qrcode.make(f"{base}/d/{row['menu_id']}/{dish_id}")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


ID_CARD_CSS = """
:root{--paper:%(paper)s;--ink:%(ink)s;--accent:%(accent)s}
*{box-sizing:border-box}
body{margin:0;background:#E7E1D3;font-family:"Helvetica Neue",Arial,"PingFang SC",sans-serif;color:#1b1b1b}
.card{max-width:520px;margin:26px auto;background:var(--paper);color:var(--ink);border:1px solid rgba(0,0,0,.2);
  border-radius:10px;overflow:hidden;box-shadow:0 20px 50px rgba(0,0,0,.18)}
.hdr{display:flex;justify-content:space-between;align-items:center;padding:14px 18px;border-bottom:2px solid var(--accent);font-size:11px;letter-spacing:.18em}
.hdr b{letter-spacing:.28em}
.body{padding:20px 18px 6px}
.top{display:flex;gap:16px;align-items:flex-start}
.photo{width:150px;height:150px;flex:0 0 150px;background:#ddd center/cover no-repeat;border:1px solid rgba(0,0,0,.15);border-radius:6px}
.photo.ph{background:rgba(0,0,0,.04);display:flex;align-items:center;justify-content:center;padding:10px}
.tbadge{display:inline-block;font-size:10.5px;letter-spacing:.04em;border-radius:4px;padding:2px 7px;margin-right:6px;white-space:nowrap}
.t-signature{background:var(--accent);color:var(--paper);font-weight:700}
.t-recommended{border:1px solid var(--accent);color:var(--accent)}
.t-specialty{border:1px dashed var(--accent);color:var(--accent)}
.t-limited{border:1px dashed var(--ink);color:var(--ink);opacity:.85}
.nm{font-size:26px;font-weight:700;margin:0;line-height:1.2}
.en{font-size:14px;opacity:.8;margin:5px 0 0}
.jp{font-size:12px;opacity:.6;margin:4px 0 0;font-style:italic}
.code{display:inline-block;margin-top:10px;font-family:ui-monospace,Menlo,monospace;font-size:10.5px;
  letter-spacing:.1em;border:1px dashed var(--accent);padding:3px 8px;border-radius:4px;color:var(--accent)}
.sec{padding:14px 0 12px;border-top:1px solid rgba(0,0,0,.12)}
.sec:first-of-type{border-top:0}
.lbl{font-size:10px;letter-spacing:.2em;opacity:.6;margin:0 0 5px}
.txt{font-size:14px;line-height:1.7;margin:0}
.alg{margin-top:6px;background:rgba(176,38,28,.08);border-left:3px solid var(--accent);padding:8px 10px;font-size:13px;line-height:1.6}
.alg b{color:var(--accent)}
.ft{display:flex;justify-content:space-between;align-items:center;padding:12px 18px;border-top:1px solid rgba(0,0,0,.15);font-size:11px;opacity:.7}
.ft a{color:var(--accent);text-decoration:none}
.price{font-size:16px;font-weight:700}
.price .plab{display:block;font-size:10px;letter-spacing:.1em;color:var(--ink);opacity:.62;font-weight:400;margin-top:2px}
.price .spec{display:block;font-size:11px;color:var(--ink);opacity:.66;font-weight:400;margin-top:1px}
.qrmini{display:inline-flex;align-items:center;gap:6px;font-size:10px;opacity:.8}
.qrmini img{width:46px;height:46px;background:#fff;padding:2px;border:.5px solid rgba(0,0,0,.2)}
@media print{body{background:#fff}.card{box-shadow:none;border:none;margin:0 auto;max-width:100%}}
"""


@app.get("/d/{menu_id}/{dish_id}", response_class=HTMLResponse)
def dish_card(menu_id: int, dish_id: int, request: Request):
    con = db.connect()
    menu = con.execute("SELECT * FROM menus WHERE id = ?", (menu_id,)).fetchone()
    dish = con.execute("SELECT * FROM dishes WHERE id = ? AND menu_id = ?", (dish_id, menu_id)).fetchone()
    con.close()
    if not menu or not dish:
        raise HTTPException(404, "Dish not found.")
    style = STYLES.get(menu["style"], STYLES["cha"])
    photo = dish["photo_url"] or ""
    card_css = (ID_CARD_CSS.replace("%(paper)s", style["paper"]).replace("%(ink)s", style["ink"])
                .replace("%(accent)s", style["accent"]))
    photo_block = thumb_block(dish, style["accent"], size_cls="photo")
    badge = tag_badge(dish["tag"] or "")
    card_lab = f'<span class="plab">{esc(dish["price_label"])}</span>' if dish["price_label"] else ""
    try:
        _sp = json.loads(dish["specs"] or "[]")
    except Exception:
        _sp = []
    card_specs = "".join(
        f'<span class="spec">{esc(x.get("name", ""))}{(" HK$%g" % x["price"]) if x.get("price") is not None else ""}</span>'
        for x in _sp if isinstance(x, dict)
    )
    db.log_event(None, menu_id, "dish_card_view", dish["name_zh"])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(dish['name_zh'])} — {esc(dish['name_en'])}</title>
<style>{card_css}</style></head><body>
<div class="card">
  <div class="hdr"><span>菜 品 身 份 證</span><b>DISH ID</b></div>
  <div class="body">
    <div class="top">
      {photo_block}
      <div>
        <h1 class="nm">{badge}{esc(dish['name_zh'])}</h1>
        <p class="en">{esc(dish['name_en'])}</p>
        <p class="jp">{esc(menu['shop_name'] or menu['title'])}</p>
        <div class="code">NO. TT-{menu_id:03d}-{dish_id:03d}</div>
      </div>
    </div>
    <div class="sec"><p class="lbl">IT IS · 這是什麼</p><p class="txt">{esc(dish['what']) or '—'}</p></div>
    <div class="sec"><p class="lbl">HOW TO EAT · 怎麼吃</p><p class="txt">{esc(dish['eat']) or '—'}</p></div>
    <div class="sec"><p class="lbl">THE NAME · 名字與來歷</p><p class="txt">{esc(dish['origin']) or '—'}</p></div>
    <div class="sec"><p class="lbl">ALLERGENS · 過敏成分</p>
      {'<div class="alg"><b>Contains:</b> ' + esc(dish['allergens']).replace('|', ' · ') + '</div>' if dish['allergens'] else '<p class="txt">No declared allergens.</p>'}
    </div>
  </div>
  <div class="ft"><span class="price">{'' if dish['price'] is None else 'HK$%g' % dish['price']}{card_lab}{card_specs}</span>
    <span class="qrmini"><img src="/api/dishes/{dish_id}/qr.png" alt="">扫码看这道菜</span>
    <span><a href="/m/{menu_id}">← {esc(menu['shop_name'] or menu['title'])} menu</a></span></div>
</div></body></html>"""



def _ensure_columns():
    """Self-heal: make sure newer columns exist even if db.py on disk is an older copy."""
    con = db.connect()
    cols = {r[1] for r in con.execute("PRAGMA table_info(dishes)")}
    for c in ("price_label", "specs"):
        if c not in cols:
            con.execute(f"ALTER TABLE dishes ADD COLUMN {c} TEXT")
    con.commit()
    con.close()


@app.on_event("startup")
def _startup():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    db.init_db()
    _ensure_columns()


@app.get("/health")
def health():
    return {"ok": True, "service": "taste-and-tale"}


# ---------------------------------------------------------------- auth
def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()
    return f"pbkdf2${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt, digest = stored.split("$")
    except ValueError:
        return False
    calc = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()
    return hmac.compare_digest(calc, digest)


def current_user(request: Request) -> Optional[sqlite3.Row]:
    token = request.cookies.get("tt_session")
    if not token:
        return None
    con = db.connect()
    row = con.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token = ?", (token,)
    ).fetchone()
    con.close()
    return row


def require_user(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Please sign in first.")
    return user


def set_session(response: Response, user_id: int):
    token = secrets.token_urlsafe(24)
    con = db.connect()
    con.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?,?,?)", (token, user_id, db.now()))
    con.commit()
    con.close()
    response.set_cookie("tt_session", token, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 30)


class RegisterIn(BaseModel):
    shop_name: str
    password: str


@app.post("/api/register")
def register(payload: RegisterIn, response: Response):
    name = payload.shop_name.strip()
    if len(name) < 2 or len(payload.password) < 4:
        raise HTTPException(400, "Shop name needs 2+ characters and password 4+ characters.")
    con = db.connect()
    exists = con.execute("SELECT 1 FROM users WHERE shop_name = ?", (name,)).fetchone()
    if exists:
        con.close()
        raise HTTPException(409, "That shop name is already registered. Try signing in.")
    cur = con.execute(
        "INSERT INTO users (shop_name, password_hash, created_at) VALUES (?,?,?)",
        (name, hash_password(payload.password), db.now()),
    )
    user_id = cur.lastrowid
    con.commit()
    con.close()
    set_session(response, user_id)
    return {"shop_name": name}


@app.post("/api/login")
def login(payload: RegisterIn, response: Response):
    con = db.connect()
    user = con.execute("SELECT * FROM users WHERE shop_name = ?", (payload.shop_name.strip(),)).fetchone()
    con.close()
    if not user or not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(401, "Wrong shop name or password.")
    set_session(response, user["id"])
    return {"shop_name": user["shop_name"]}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get("tt_session")
    if token:
        con = db.connect()
        con.execute("DELETE FROM sessions WHERE token = ?", (token,))
        con.commit()
        con.close()
    response.delete_cookie("tt_session")
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(require_user)):
    return {"shop_name": user["shop_name"], "id": user["id"]}


# ---------------------------------------------------------------- menus
class MenuIn(BaseModel):
    title: Optional[str] = ""
    shop_name: Optional[str] = ""
    address: Optional[str] = ""
    phone: Optional[str] = ""
    style: Optional[str] = "cha"


class DishIn(BaseModel):
    name_zh: str
    name_en: Optional[str] = ""
    price: Optional[float] = None
    price_label: Optional[str] = ""
    specs: Optional[List[dict]] = []
    photo_url: Optional[str] = ""
    what: Optional[str] = ""
    eat: Optional[str] = ""
    origin: Optional[str] = ""
    allergens: Optional[str] = ""
    spicy: Optional[bool] = False
    tag: Optional[str] = ""
    source: Optional[str] = "owner"


@app.get("/api/menus")
def list_menus(user=Depends(require_user)):
    con = db.connect()
    rows = con.execute(
        """SELECT m.*, (SELECT COUNT(*) FROM dishes d WHERE d.menu_id = m.id) AS dish_count
           FROM menus m WHERE m.user_id = ? ORDER BY m.updated_at DESC""",
        (user["id"],),
    ).fetchall()
    con.close()
    return {"menus": db.rows_to_dicts(rows)}


@app.post("/api/menus")
def create_menu(payload: MenuIn, user=Depends(require_user)):
    con = db.connect()
    cur = con.execute(
        """INSERT INTO menus (user_id, title, shop_name, address, phone, style, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?)""",
        (user["id"], (payload.title or "Untitled").strip(), payload.shop_name, payload.address, payload.phone,
         free_style(payload.style), db.now(), db.now()),
    )
    menu_id = cur.lastrowid
    con.commit()
    con.close()
    db.log_event(user["id"], menu_id, "menu_created")
    return {"id": menu_id}


@app.patch("/api/menus/{menu_id}")
def update_menu(menu_id: int, payload: MenuIn, user=Depends(require_user)):
    con = db.connect()
    row = con.execute("SELECT * FROM menus WHERE id = ? AND user_id = ?", (menu_id, user["id"])).fetchone()
    if not row:
        con.close()
        raise HTTPException(404, "Menu not found.")
    con.execute(
        """UPDATE menus SET title=?, shop_name=?, address=?, phone=?, style=?, updated_at=? WHERE id=?""",
        ((payload.title.strip() or row["title"]),
         payload.shop_name if payload.shop_name is not None else row["shop_name"],
         payload.address if payload.address is not None else row["address"],
         payload.phone if payload.phone is not None else row["phone"],
         free_style(payload.style, row["style"]), db.now(), menu_id),
    )
    con.commit()
    con.close()
    db.log_event(user["id"], menu_id, "menu_updated")
    return {"ok": True}


@app.delete("/api/menus/{menu_id}")
def delete_menu(menu_id: int, user=Depends(require_user)):
    con = db.connect()
    row = con.execute("SELECT 1 FROM menus WHERE id = ? AND user_id = ?", (menu_id, user["id"])).fetchone()
    if not row:
        con.close()
        raise HTTPException(404, "Menu not found.")
    con.execute("DELETE FROM dishes WHERE menu_id = ?", (menu_id,))
    con.execute("DELETE FROM menus WHERE id = ?", (menu_id,))
    con.commit()
    con.close()
    return {"ok": True}


LINT_RULES = [
    ("intestine", "Literal translation of 肠 may read as offal. Consider 'rice roll' + a short explanation."),
    ("boat ", "A literal 'boat' name loses the origin story. Add one line about the sampan sellers."),
    ("century", "'Century egg' sounds spoiled to some readers. Say 'preserved egg' and explain it is cured."),
    ("shark", "Avoid 'shark fin' wording; describe the ingredients instead."),
    ("dragon", "Check that the English name is not a literal animal word that puzzles readers."),
]


def lint_dish(d: dict):
    warnings = []
    name_en = (d.get("name_en") or "").lower()
    for key, msg in LINT_RULES:
        if key in name_en:
            warnings.append(msg)
    for field, label in (("what", "what it is"), ("eat", "how to eat"), ("origin", "name origin")):
        if not (d.get(field) or "").strip():
            warnings.append(f"Missing {label} — the guest page will look empty there.")
    return warnings


def menu_payload(menu_id: int, user_id: int):
    con = db.connect()
    menu = con.execute("SELECT * FROM menus WHERE id = ? AND user_id = ?", (menu_id, user_id)).fetchone()
    if not menu:
        con.close()
        raise HTTPException(404, "Menu not found.")
    dishes = con.execute(
        "SELECT * FROM dishes WHERE menu_id = ? ORDER BY position, id", (menu_id,)
    ).fetchall()
    con.close()
    d = dict(menu)
    d["dishes"] = [dict(x, warnings=lint_dish(dict(x))) for x in dishes]
    return d


@app.get("/api/menus/{menu_id}")
def get_menu(menu_id: int, user=Depends(require_user)):
    return menu_payload(menu_id, user["id"])


@app.post("/api/menus/{menu_id}/dishes")
def add_dish(menu_id: int, payload: DishIn, user=Depends(require_user)):
    menu_payload(menu_id, user["id"])  # ownership check
    con = db.connect()
    pos = con.execute("SELECT COALESCE(MAX(position),0)+1 FROM dishes WHERE menu_id=?", (menu_id,)).fetchone()[0]
    cur = con.execute(
        """INSERT INTO dishes (menu_id, name_zh, name_en, price, price_label, specs, photo_url, what, eat, origin, allergens, spicy, tag, source, position)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (menu_id, payload.name_zh.strip(), payload.name_en, payload.price, (payload.price_label or "").strip(),
         json.dumps(payload.specs or [], ensure_ascii=False), payload.photo_url, payload.what,
         payload.eat, payload.origin, payload.allergens, 1 if payload.spicy else 0,
         clean_tag(payload.tag), payload.source or "owner", pos),
    )
    con.commit()
    con.close()
    db.log_event(user["id"], menu_id, "dish_added", payload.name_zh)
    return {"id": cur.lastrowid}


@app.patch("/api/dishes/{dish_id}")
def update_dish(dish_id: int, payload: DishIn, user=Depends(require_user)):
    con = db.connect()
    row = con.execute(
        """SELECT d.*, m.id AS mid FROM dishes d JOIN menus m ON m.id = d.menu_id
           WHERE d.id = ? AND m.user_id = ?""",
        (dish_id, user["id"]),
    ).fetchone()
    if not row:
        con.close()
        raise HTTPException(404, "Dish not found.")
    con.execute(
        """UPDATE dishes SET name_zh=?, name_en=?, price=?, price_label=?, specs=?, photo_url=?, what=?, eat=?, origin=?, allergens=?, spicy=?, tag=?, source=?
           WHERE id=?""",
        (payload.name_zh.strip(), payload.name_en, payload.price, (payload.price_label or "").strip(),
         json.dumps(payload.specs or [], ensure_ascii=False), payload.photo_url, payload.what,
         payload.eat, payload.origin, payload.allergens, 1 if payload.spicy else 0,
         clean_tag(payload.tag), payload.source or row["source"], dish_id),
    )
    con.execute("UPDATE menus SET updated_at=? WHERE id=?", (db.now(), row["mid"]))
    con.commit()
    con.close()
    db.log_event(user["id"], row["mid"], "dish_edited", payload.name_zh)
    return {"ok": True}


@app.delete("/api/dishes/{dish_id}")
def delete_dish(dish_id: int, user=Depends(require_user)):
    con = db.connect()
    row = con.execute(
        """SELECT d.*, m.id AS mid FROM dishes d JOIN menus m ON m.id = d.menu_id
           WHERE d.id = ? AND m.user_id = ?""",
        (dish_id, user["id"]),
    ).fetchone()
    if not row:
        con.close()
        raise HTTPException(404, "Dish not found.")
    con.execute("DELETE FROM dishes WHERE id = ?", (dish_id,))
    con.commit()
    con.close()
    return {"ok": True}


# ---------------------------------------------------------------- corpus + drafting
@app.get("/api/corpus/search")
def corpus_search(q: str = Query("", min_length=0), limit: int = 8):
    con = db.connect()
    if q.strip():
        nq = norm_cn(q)
        rows = con.execute(
            """SELECT * FROM corpus WHERE name_zh LIKE ? OR name_en LIKE ? OR what LIKE ?
               ORDER BY (name_zh LIKE ?) DESC, name_zh LIMIT ?""",
            (f"%{nq}%", f"%{q}%", f"%{q}%", f"{nq}%", limit),
        ).fetchall()
    else:
        rows = con.execute("SELECT * FROM corpus ORDER BY RANDOM() LIMIT ?", (limit,)).fetchall()
    con.close()
    return {"results": db.rows_to_dicts(rows), "stats": db.corpus_stats()}


def llm_configured() -> bool:
    return llm.available()


@app.get("/api/corpus/list")
def corpus_list(sort: str = Query("en"), offset: int = 0, limit: int = 40):
    """Browse the whole corpus without typing: A-Z by English name, or grouped by Chinese order."""
    con = db.connect()
    total = con.execute("SELECT COUNT(*) FROM corpus").fetchone()[0]
    order = "name_zh" if sort == "zh" else "name_en COLLATE NOCASE"
    rows = con.execute(
        f"""SELECT name_zh, name_en, tags, allergens, what, eat, origin, jyutping
            FROM corpus ORDER BY {order}, name_en COLLATE NOCASE LIMIT ? OFFSET ?""",
        (min(max(limit, 1), 100), max(offset, 0)),
    ).fetchall()
    con.close()
    return {"total": total, "offset": offset, "items": db.rows_to_dicts(rows)}

def similar_dishes(name: str, limit: int = 3):
    con = db.connect()
    n = norm_cn(name)
    rows = con.execute(
        """SELECT name_zh, name_en, what, eat, origin FROM corpus
           WHERE name_zh LIKE ? OR what LIKE ? ORDER BY (name_zh LIKE ?) DESC LIMIT ?""",
        (f"%{n}%", f"%{name}%", f"{n}%", limit),
    ).fetchall()
    if not rows:
        rows = con.execute(
            "SELECT name_zh, name_en, what, eat, origin FROM corpus WHERE id % 7 = ? LIMIT ?",
            (hash(name) % 7, limit),
        ).fetchall()
    con.close()
    return [dict(r) for r in rows]


@app.post("/api/draft")
def draft(payload: dict):
    name = (payload.get("name_zh") or "").strip()
    if not name:
        raise HTTPException(400, "Dish name is empty.")
    con = db.connect()
    exact = None
    for row in con.execute("SELECT * FROM corpus").fetchall():
        if norm_cn(row["name_zh"]) == norm_cn(name):
            exact = row
            break
    near = con.execute(
        "SELECT name_zh FROM corpus WHERE name_zh LIKE ? LIMIT 4", (f"%{norm_cn(name)}%",)
    ).fetchall()
    con.close()
    if exact:
        d = dict(exact)
        return {"source": "corpus", "verified": bool(d["verified"]), "fields": {
            "name_en": d["name_en"], "what": d["what"], "eat": d["eat"],
            "origin": d["origin"], "allergens": d["allergens"], "jyutping": d["jyutping"]}}
    refs = similar_dishes(name)
    got = llm.draft(name, refs)
    if got:
        return {"source": "llm", "verified": False, "provider": got.get("provider"),
                "model": got.get("model"), "cached": got.get("cached"), "tokens": got.get("tokens", 0),
                "fields": {k: got.get(k, "") for k in ("name_en", "what", "eat", "origin", "allergens")}}
    return {"source": "none", "suggestions": [r["name_zh"] for r in near], "llm": llm_configured(),
            "message": "Not in the project corpus yet, and no model key is configured. "
                       "Write the copy yourself and mark it as owner-written."}


@app.get("/api/llm_status")
def llm_status():
    cfg = llm.config()
    return {"configured": bool(cfg["key"]), "provider": cfg["provider"], "model": cfg["model"]}


# ---------------------------------------------------------------- guest side
GUEST_CSS = """
:root{--paper:%(paper)s;--ink:%(ink)s;--accent:%(accent)s}
*{box-sizing:border-box}
body{margin:0;background:#EFEAE0;font-family:"Helvetica Neue",Arial,"PingFang SC",sans-serif;color:var(--ink)}
.sheet{max-width:760px;margin:0 auto;background:var(--paper);color:var(--ink);padding:34px 28px 40px;min-height:100vh}
.sheet.font-serif{font-family:"Songti SC","Times New Roman",serif}
.sheet.font-round{font-family:"PingFang SC","Hiragino Sans GB",sans-serif}
.sheet.font-hand{font-family:"Kaiti SC","STKaiti",serif}
.shop{font-size:26px;letter-spacing:.5px;font-weight:700;margin:0}
.meta{opacity:.72;font-size:13px;margin:6px 0 0;line-height:1.6}
.rule{height:2px;background:var(--accent);margin:18px 0 8px;opacity:.85}
.hint{font-size:12.5px;opacity:.66;margin:0 0 14px}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 18px}
.chip{border:1px solid var(--accent);color:var(--accent);background:transparent;border-radius:999px;
padding:6px 12px;font-size:12.5px;cursor:pointer}
.chip.on{background:var(--accent);color:var(--paper)}
.section-title{font-size:13px;letter-spacing:.16em;color:var(--accent);font-weight:700;margin:22px 0 6px;
display:flex;align-items:center;gap:10px}
.section-title::after{content:"";flex:1;height:1px;background:var(--accent);opacity:.4}
.price .plab{display:block;font-size:9.5px;letter-spacing:.1em;color:var(--ink);opacity:.62;font-weight:400;margin-top:2px}
.price .spec{display:block;font-size:10px;color:var(--ink);opacity:.66;font-weight:400;margin-top:1px;white-space:nowrap}
.onlynote{margin:0 0 10px;font-size:12px;line-height:1.7;border-left:3px solid var(--accent);padding:7px 10px;background:color-mix(in srgb,var(--accent) 7%,transparent)}
.onlynote a{color:var(--accent);text-decoration:none;font-weight:700}
.dish{padding:16px 0 14px;border-bottom:1px solid color-mix(in srgb, var(--ink) 16%, transparent);cursor:pointer}
.dish.featured{border-left:3px solid var(--accent);padding-left:12px;margin-left:-12px}
.dishlink{display:flex;gap:12px;align-items:flex-start;text-decoration:none;color:inherit}
.thumb{width:66px;height:66px;flex:0 0 66px;border-radius:6px;background:#ddd center/cover no-repeat;border:1px solid color-mix(in srgb, var(--ink) 14%, transparent)}
.thumb.ph{background:color-mix(in srgb, var(--accent) 7%, transparent);display:flex;align-items:center;justify-content:center;padding:6px}
.more{font-size:11px;opacity:.55;margin:8px 0 0}
.row{display:flex;justify-content:space-between;align-items:baseline;gap:12px}
.cn{font-size:19px;font-weight:700}
.en{font-size:13.5px;opacity:.78;margin-top:2px}
.price{font-size:15px;font-weight:700;white-space:nowrap;color:var(--accent)}
.detail{font-size:13.5px;line-height:1.75;margin-top:10px}
.detail b{font-weight:700;opacity:.9}
.tag{display:inline-block;font-size:11.5px;border:1px solid color-mix(in srgb, var(--ink) 22%, transparent);border-radius:4px;padding:1px 6px;margin-right:6px}
.alg{color:var(--accent);font-weight:700}
.tbadge{display:inline-block;font-size:10.5px;letter-spacing:.04em;border-radius:4px;padding:2px 7px;margin-right:6px;white-space:nowrap}
.t-signature{background:var(--accent);color:var(--paper);font-weight:700}
.t-recommended{border:1px solid var(--accent);color:var(--accent)}
.t-specialty{border:1px dashed var(--accent);color:var(--accent)}
.t-limited{border:1px dashed var(--ink);color:var(--ink);opacity:.85}
.foot{margin-top:26px;font-size:11.5px;opacity:.55}
.layout-cards .dishlist{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.layout-cards .dish{border:1px solid color-mix(in srgb, var(--ink) 14%, transparent);border-radius:10px;padding:14px}
.layout-grid .dishlist{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.layout-grid .dish{border:1px solid color-mix(in srgb, var(--ink) 14%, transparent);border-radius:10px;padding:14px}
@media (max-width:560px){.layout-cards .dishlist,.layout-grid .dishlist{grid-template-columns:1fr}
.sheet{padding:24px 18px}
.thumb{width:54px;height:54px;flex-basis:54px}
.row{gap:8px}
.price{font-size:13.5px}
.cn{font-size:17px}}
"""

GUEST_JS = """
document.querySelectorAll('.chip').forEach(c=>c.addEventListener('click',()=>{
  const kind=c.dataset.f;
  document.querySelectorAll('.chip').forEach(x=>x.classList.remove('on'));
  c.classList.add('on');
  document.querySelectorAll('.dish').forEach(d=>{
    let show=true;
    if(kind==='nospicy') show=d.dataset.spicy!=='1';
    if(kind==='noallerg') show=d.dataset.allerg!=='1';
    if(kind && kind.startsWith('tag:')) show=d.dataset.tag===kind.slice(4);
    d.style.display=show?'':'none';
  });
}));
document.querySelectorAll('.dish').forEach(d=>d.addEventListener('click',()=>{
  const body=JSON.stringify({menu_id:MENU_ID,dish:d.getAttribute('data-name')});
  if(navigator.sendBeacon){navigator.sendBeacon('/api/guest_event',new Blob([body],{type:'application/json'}));}
}));
"""


def esc(s):
    return html.escape(s or "")


def tag_badge(tag: str) -> str:
    zh, en = DISH_TAGS.get(tag, ("", ""))
    if not zh:
        return ""
    return f'<span class="tbadge t-{esc(tag)}">{esc(zh)} · {esc(en)}</span>'


def _g(d: dict, key: str) -> str:
    try:
        return d[key] or ""
    except (KeyError, IndexError):
        return ""


def placeholder_svg(dish: dict, accent: str) -> str:
    """Neutral line-drawn placeholder when the shop has not uploaded a dish photo."""
    return (
        '<svg viewBox="0 0 64 64" width="100%" height="100%" aria-hidden="true">'
        f'<g fill="none" stroke="{accent}" stroke-linecap="round" opacity=".55">'
        '<path d="M13 30h38c0 11-8.5 19-19 19S13 41 13 30z" stroke-width="1.8"/>'
        '<path d="M25 50h14" stroke-width="1.8"/>'
        '<path d="M26 22c2-3 2-5 0-8" stroke-width="1.4" opacity=".7"/>'
        '<path d="M38 22c2-3 2-5 0-8" stroke-width="1.4" opacity=".7"/>'
        '</g></svg>'
    )


def thumb_block(dish: dict, accent: str, size_cls: str = "thumb") -> str:
    photo = _g(dish, "photo_url")
    if photo:
        return f'<div class="{size_cls}" style="background-image:url({esc(photo)})"></div>'
    return f'<div class="{size_cls} ph">{placeholder_svg(dish, accent)}</div>'


TAG_RANK = {"signature": 0, "recommended": 1, "specialty": 2, "limited": 3, "": 4}


SCAN_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scan a dish — ${shop}</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#E7E1D3;font-family:"Helvetica Neue",Arial,"PingFang SC",sans-serif;color:#1b1b1b}
.wrap{max-width:460px;margin:0 auto;padding:28px 20px}
h1{font-size:20px;margin:0 0 6px}
p.sub{font-size:13px;opacity:.65;margin:0 0 22px;line-height:1.6}
.drop{border:1.5px dashed #8a8377;border-radius:10px;padding:34px 18px;text-align:center;background:#FBF7EE}
.drop b{display:block;font-size:15px;margin-bottom:6px}
.drop span{font-size:12.5px;opacity:.6}
input[type=file]{display:none}
.btn{display:block;width:100%;margin-top:14px;padding:13px;border:0;border-radius:6px;background:#B0261C;color:#fff;font-size:14px}
.result{margin-top:18px;font-size:13.5px;line-height:1.7}
.link{display:block;margin-top:16px;font-size:12px;color:#8a8377}
</style></head><body>
<div class="wrap">
  <h1>Scan a dish · 掃一掃這道菜</h1>
  <p class="sub">${shop} · Point your camera at the dish photo on the printed menu, or upload a picture of it.</p>
  <div class="drop" id="drop">
    <b>Take or choose a photo</b>
    <span>The picture on the menu works best</span>
  </div>
  <input id="file" type="file" accept="image/*" capture="environment">
  <button class="btn" id="pick">Open camera / 開啟相機</button>
  <div class="result" id="result"></div>
  <a class="link" href="/m/${menu_id}">← back to the menu</a>
</div>
<canvas id="c" width="8" height="8" style="display:none"></canvas>
<script>
const MENU=${menu_id};
const file=document.getElementById('file'), res=document.getElementById('result');
document.getElementById('pick').onclick=()=>file.click();
document.getElementById('drop').onclick=()=>file.click();
file.onchange=()=>{ if(file.files[0]) handle(file.files[0]); };
function hashOf(img){
  const tmp=document.createElement('canvas'); tmp.width=32; tmp.height=32;
  tmp.getContext('2d').drawImage(img,0,0,32,32);
  const c=document.getElementById('c'), ctx=c.getContext('2d');
  ctx.drawImage(tmp,0,0,8,8);
  const d=ctx.getImageData(0,0,8,8).data;
  let vals=[], sum=0;
  for(let i=0;i<d.length;i+=4){ const g=(d[i]*0.3+d[i+1]*0.59+d[i+2]*0.11); vals.push(g); sum+=g; }
  const avg=sum/vals.length;
  return vals.map(v=>v>=avg?'1':'0').join('');
}
function handle(f){
  res.textContent='Reading the photo…';
  const img=new Image(); const url=URL.createObjectURL(f);
  img.onload=async()=>{
    const h=hashOf(img);
    try{
      const r=await fetch('/api/match_photo',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({menu_id:MENU,hash:h})}).then(x=>x.json());
      if(r.matched){ location.href='/d/'+MENU+'/'+r.dish_id; }
      else if(r.reason==='no_photo'){ res.textContent='This menu has no dish photos yet. Tap a dish name instead.'; }
      else { res.innerHTML='No match. Try the dish photo on the menu again, or <a href="/m/'+MENU+'">open the full menu</a>.'; }
    }catch(e){ res.textContent='Something went wrong. Please use the QR code instead.'; }
  };
  img.src=url;
}
</script></body></html>"""


@app.get("/scan/{menu_id}", response_class=HTMLResponse)
def scan_page(menu_id: int):
    con = db.connect()
    menu = con.execute("SELECT * FROM menus WHERE id = ?", (menu_id,)).fetchone()
    con.close()
    if not menu:
        raise HTTPException(404, "Menu not found.")
    db.log_event(None, menu_id, "scan_page")
    return Template(SCAN_HTML).safe_substitute(menu_id=menu_id, shop=esc(menu["shop_name"] or menu["title"]))


@app.get("/m/{menu_id}", response_class=HTMLResponse)
def guest_page(menu_id: int, request: Request, only: str = Query("")):
    con = db.connect()
    menu = con.execute("SELECT * FROM menus WHERE id = ?", (menu_id,)).fetchone()
    dishes = con.execute("SELECT * FROM dishes WHERE menu_id = ? ORDER BY position, id", (menu_id,)).fetchall()
    con.close()
    if not menu:
        raise HTTPException(404, "Menu not found.")
    style = STYLES.get(menu["style"], STYLES["cha"])
    css = (GUEST_CSS.replace("%(paper)s", style["paper"]).replace("%(ink)s", style["ink"])
           .replace("%(accent)s", style["accent"]))
    accent = style["accent"]

    def card(d: dict, featured: bool) -> str:
        alerg = (d["allergens"] or "").lower()
        has_major = any(k in alerg for k in ("peanut", "prawn", "shrimp", "sesame", "fish", "shellfish", "dairy", "egg", "nuts"))
        thumb = thumb_block(d, accent)
        badge = tag_badge(d["tag"] or "")
        lab = f'<span class="plab">{esc(d["price_label"])}</span>' if d["price_label"] else ""
        sp = []
        try:
            sp = json.loads(d["specs"] or "[]")
        except Exception:
            sp = []
        specs = "".join(
            f'<span class="spec">{esc(x.get("name", ""))}{(" HK$%g" % x["price"]) if x.get("price") is not None else ""}</span>'
            for x in sp if isinstance(x, dict)
        )
        return f"""
        <div class="dish{' featured' if featured else ''}" data-spicy="{d['spicy']}" data-allerg="{1 if has_major else 0}" data-tag="{esc(d['tag'] or '')}" data-name="{esc(d['name_zh'])}">
          <div class="dishlink">
            {thumb}
            <div style="flex:1">
              <div class="row">
                <div>
                  <div class="cn">{badge}{esc(d['name_zh'])}</div>
                  <div class="en">{esc(d['name_en'])}</div>
                </div>
                <div class="price">{'' if d['price'] is None else 'HK$%s' % (('%g' % d['price']))}{lab}{specs}</div>
              </div>
              <div class="detail">
                {('<p><b>What it is.</b> %s</p>' % esc(d['what'])) if d['what'] else ''}
                {('<p><b>How to eat it.</b> %s</p>' % esc(d['eat'])) if d['eat'] else ''}
                {('<p><b>The name.</b> %s</p>' % esc(d['origin'])) if d['origin'] else ''}
                <p>{'<span class="tag">spicy</span>' if d['spicy'] else ''}
                {('<span class="alg">Allergens: %s</span>' % esc(d['allergens']).replace('|', ' · ')) if d['allergens'] else ''}</p>
              </div>
            </div>
          </div>
          <p class="more"><a href="/d/{menu_id}/{d['id']}" style="color:inherit">Dish ID card · 菜品身份证 →</a></p>
        </div>"""

    ordered = sorted(dishes, key=lambda d: (TAG_RANK.get(d["tag"] or "", 4), d["position"] or 0, d["id"]))
    only = (only or "").strip().lower()
    if only == "signature":
        ordered = [d for d in ordered if d["tag"] in ("signature", "recommended")]
    featured = [d for d in ordered if d["tag"] in ("signature", "recommended")]
    rest = [d for d in ordered if d not in featured]

    chips = ['<button class="chip" data-f="all">All dishes</button>']
    present_tags = [t for t in ("signature", "recommended", "specialty", "limited") if any(d["tag"] == t for d in dishes)]
    for t in present_tags:
        zh, en = DISH_TAGS[t]
        chips.append(f'<button class="chip" data-f="tag:{t}">{esc(zh)} · {esc(en)}</button>')
    chips += ['<button class="chip" data-f="nospicy">Not spicy</button>',
              '<button class="chip" data-f="noallerg">No major allergens</button>']

    featured_html = ""
    if featured:
        ttl = "招牌推荐 · SIGNATURE &amp; RECOMMENDED" if only != "signature" else "招牌推荐 · SIGNATURE ONLY"
        featured_html = (f'<div class="section-title">{ttl}</div><div class="dishlist">'
                         + "".join(card(d, True) for d in featured) + "</div>")
    rest_html = ("<div class='dishlist'>" + "".join(card(d, False) for d in rest) + "</div>") if rest else ""

    only_note = ""
    if only == "signature":
        only_note = (f'<p class="onlynote">正顯示招牌推薦 · Showing signature dishes only · '
                     f'<a href="/m/{menu_id}">看整本 FULL MENU →</a></p>')
    db.log_event(None, menu_id, "guest_view", ("only:" + only) if only else None)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(menu['shop_name'] or menu['title'])} — Taste &amp; Tale</title>
<style>{css}</style></head><body>
<div class="sheet font-{esc(style['font'])} layout-{esc(style['layout'])}">
  <h1 class="shop">{esc(menu['shop_name'] or menu['title'])}</h1>
  <p class="meta">{esc(style['shop'])}<br>{esc(menu['address'])}<br>{esc(menu['phone'])}</p>
  <div class="rule"></div>
  {only_note}
  <p class="hint">{esc(style['cap'])} · Tap a dish to read what it is, how to eat it, and where the name comes from. You can also <a href="/scan/{menu_id}" style="color:inherit;text-decoration:underline">scan a dish photo</a>.</p>
  <div class="filters">
    {''.join(chips)}
  </div>
  {featured_html}
  {''.join(('<div class="section-title">全部菜品 · ALL DISHES</div>' if featured else ''))}
  {rest_html or '<p>This menu has no dishes yet.</p>'}
  <p class="foot">Built with Taste &amp; Tale</p>
</div>
<script>const MENU_ID={menu_id};{GUEST_JS}</script>
</body></html>"""


@app.post("/api/guest_event")
def guest_event(payload: dict):
    menu_id = payload.get("menu_id")
    dish = payload.get("dish")
    if menu_id:
        db.log_event(None, int(menu_id), "dish_opened", dish)
    return {"ok": True}


@app.get("/api/menus/{menu_id}/qr.png")
def qr_png(menu_id: int, request: Request, user=Depends(require_user)):
    base = base_url(request)
    url = f"{base}/m/{menu_id}"
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


@app.get("/api/menus/{menu_id}/section_qr.png")
def section_qr(menu_id: int, request: Request, only: str = Query("signature"), user=Depends(require_user)):
    con = db.connect()
    row = con.execute("SELECT id FROM menus WHERE id = ? AND user_id = ?", (menu_id, user["id"])).fetchone()
    con.close()
    if not row:
        raise HTTPException(404, "Menu not found.")
    base = base_url(request)
    url = f"{base}/m/{menu_id}" + ("?only=signature" if only == "signature" else "")
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


@app.get("/api/public_base")
def public_base(request: Request):
    return {"base": base_url(request)}


# ---------------------------------------------------------------- logging export
@app.get("/api/events.csv")
def events_csv(user=Depends(require_user)):
    con = db.connect()
    rows = con.execute(
        """SELECT e.kind, e.target, e.meta, e.created_at FROM events e
           LEFT JOIN menus m ON m.id = e.menu_id
           WHERE e.user_id = ? OR m.user_id = ?
           ORDER BY e.id""",
        (user["id"], user["id"]),
    ).fetchall()
    con.close()
    out = "kind,target,meta,created_at\n" + "\n".join(
        f'"{r[0]}","{(r[1] or "")}","{(r[2] or "")}","{r[3]}"' for r in rows
    )
    return Response(out, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=events.csv"})


@app.get("/api/stats")
def stats():
    return db.corpus_stats()


@app.get("/")
def index():
    return FileResponse(FRONTEND)
#（注：内容由AI生成）
