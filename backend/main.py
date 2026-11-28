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
import secrets
import sqlite3
import urllib.request
from string import Template
from typing import Optional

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


def norm_cn(s: str) -> str:
    """Traditional -> simplified, so a traditional query matches the simplified corpus."""
    return CC_T2S.convert(s or "").strip().lower()

ROOT = db.ROOT
FRONTEND = ROOT / "frontend" / "index.html"

STYLES = {
    "cha": {"label": "茶记 Cha Chaan Teng", "paper": "#FFFDF6", "ink": "#1B1B1B", "accent": "#B3261E"},
    "night": {"label": "夜档 Night Stall", "paper": "#171512", "ink": "#F4E9D6", "accent": "#E0A32E"},
    "heritage": {"label": "老字号 Heritage", "paper": "#F3EBDC", "ink": "#2A1E16", "accent": "#7C2B1E"},
    "bar": {"label": "酒牌 Bar Menu", "paper": "#101820", "ink": "#E8E2D4", "accent": "#8FB8A8"},
    "artisan": {"label": "精品 Artisan", "paper": "#FBF6EE", "ink": "#2B2118", "accent": "#9C6B30", "premium": True},
    "minimal": {"label": "极简 Minimal", "paper": "#F4F4F1", "ink": "#141414", "accent": "#C8A45D", "premium": True},
}

FREE_STYLES = {k for k, v in STYLES.items() if not v.get("premium")}


def free_style(s: Optional[str], fallback: str = "cha") -> str:
    """Premium templates are preview-only and must never be persisted to a free menu."""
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
    base = os.environ.get("PUBLIC_BASE_URL") or str(request.base_url).rstrip("/")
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
    photo_block = f'<div class="photo" style="background-image:url({esc(photo)})"></div>' if photo else '<div class="photo"></div>'
    db.log_event(None, menu_id, "dish_card_view", dish["name_zh"])
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(dish['name_zh'])} — {esc(dish['name_en'])}</title>
<style>{ID_CARD_CSS % style}</style></head><body>
<div class="card">
  <div class="hdr"><span>菜 品 身 份 證</span><b>DISH ID</b></div>
  <div class="body">
    <div class="top">
      {photo_block}
      <div>
        <h1 class="nm">{esc(dish['name_zh'])}</h1>
        <p class="en">{esc(dish['name_en'])}</p>
        <p class="jp">{esc(menu['shop_name'] or menu['title'])}</p>
        <div class="code">NO. TT-{menu_id:03d}-{dish_id:03d}</div>
      </div>
    </div>
    <div class="sec"><p class="lbl">IT IS · 這是什麼</p><p class="txt">{esc(dish['what']) or '—'}</p></div>
    <div class="sec"><p class="lbl">HOW TO EAT · 怎麼吃</p><p class="txt">{esc(dish['eat']) or '—'}</p></div>
    <div class="sec"><p class="lbl">THE NAME · 名字與來歷</p><p class="txt">{esc(dish['origin']) or '—'}</p></div>
    <div class="sec"><p class="lbl">ALLERGENS · 過敏成分</p>
      {'<div class="alg"><b>Contains:</b> ' + esc(dish['allergens']) + '</div>' if dish['allergens'] else '<p class="txt">No declared allergens.</p>'}
    </div>
  </div>
  <div class="ft"><span class="price">{'' if dish['price'] is None else 'HK$%g' % dish['price']}</span>
    <span><a href="/m/{menu_id}">← {esc(menu['shop_name'] or menu['title'])} menu</a></span></div>
</div></body></html>"""



@app.on_event("startup")
def _startup():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    db.init_db()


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
    title: str
    shop_name: Optional[str] = ""
    address: Optional[str] = ""
    phone: Optional[str] = ""
    style: Optional[str] = "cha"


class DishIn(BaseModel):
    name_zh: str
    name_en: Optional[str] = ""
    price: Optional[float] = None
    photo_url: Optional[str] = ""
    what: Optional[str] = ""
    eat: Optional[str] = ""
    origin: Optional[str] = ""
    allergens: Optional[str] = ""
    spicy: Optional[bool] = False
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
        (user["id"], payload.title.strip(), payload.shop_name, payload.address, payload.phone,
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
        (payload.title.strip(), payload.shop_name, payload.address, payload.phone,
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
        """INSERT INTO dishes (menu_id, name_zh, name_en, price, photo_url, what, eat, origin, allergens, spicy, source, position)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (menu_id, payload.name_zh.strip(), payload.name_en, payload.price, payload.photo_url, payload.what,
         payload.eat, payload.origin, payload.allergens, 1 if payload.spicy else 0,
         payload.source or "owner", pos),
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
        """UPDATE dishes SET name_zh=?, name_en=?, price=?, photo_url=?, what=?, eat=?, origin=?, allergens=?, spicy=?, source=?
           WHERE id=?""",
        (payload.name_zh.strip(), payload.name_en, payload.price, payload.photo_url, payload.what,
         payload.eat, payload.origin, payload.allergens, 1 if payload.spicy else 0,
         payload.source or row["source"], dish_id),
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
body{margin:0;background:#EFEAE0;font-family:"Helvetica Neue",Arial,"PingFang SC",sans-serif;color:#1b1b1b}
.sheet{max-width:760px;margin:0 auto;background:var(--paper);color:var(--ink);padding:34px 28px 40px;min-height:100vh}
.shop{font-size:26px;letter-spacing:.5px;font-weight:700;margin:0}
.meta{opacity:.72;font-size:13px;margin:6px 0 0;line-height:1.6}
.rule{height:2px;background:var(--accent);margin:18px 0 8px;opacity:.85}
.hint{font-size:12.5px;opacity:.66;margin:0 0 14px}
.filters{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 18px}
.chip{border:1px solid var(--accent);color:var(--accent);background:transparent;border-radius:999px;
padding:6px 12px;font-size:12.5px;cursor:pointer}
.chip.on{background:var(--accent);color:var(--paper)}
.dish{padding:16px 0 14px;border-bottom:1px solid rgba(0,0,0,.12);cursor:pointer}
.dishlink{display:flex;gap:12px;align-items:flex-start;text-decoration:none;color:inherit}
.thumb{width:66px;height:66px;flex:0 0 66px;border-radius:6px;background:#ddd center/cover no-repeat;border:1px solid rgba(0,0,0,.12)}
.more{font-size:11px;opacity:.55;margin:8px 0 0}
.row{display:flex;justify-content:space-between;align-items:baseline;gap:12px}
.cn{font-size:19px;font-weight:700}
.en{font-size:13.5px;opacity:.78;margin-top:2px}
.price{font-size:15px;font-weight:700;white-space:nowrap}
.detail{font-size:13.5px;line-height:1.75;margin-top:10px}
.detail b{font-weight:700;opacity:.9}
.tag{display:inline-block;font-size:11.5px;border:1px solid rgba(0,0,0,.22);border-radius:4px;padding:1px 6px;margin-right:6px}
.alg{color:var(--accent);font-weight:700}
.foot{margin-top:26px;font-size:11.5px;opacity:.55}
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
def guest_page(menu_id: int, request: Request):
    con = db.connect()
    menu = con.execute("SELECT * FROM menus WHERE id = ?", (menu_id,)).fetchone()
    dishes = con.execute("SELECT * FROM dishes WHERE menu_id = ? ORDER BY position, id", (menu_id,)).fetchall()
    con.close()
    if not menu:
        raise HTTPException(404, "Menu not found.")
    style = STYLES.get(menu["style"], STYLES["cha"])
    css = GUEST_CSS % style
    parts = []
    for d in dishes:
        alerg = (d["allergens"] or "").lower()
        has_major = any(k in alerg for k in ("peanut", "prawn", "shrimp", "sesame", "fish", "shellfish", "dairy", "egg"))
        thumb = f'<div class="thumb" style="background-image:url({esc(d["photo_url"])})"></div>' if (d["photo_url"] or "") else ""
        parts.append(f"""
        <div class="dish" data-spicy="{d['spicy']}" data-allerg="{1 if has_major else 0}" data-name="{esc(d['name_zh'])}">
          <div class="dishlink">
            {thumb}
            <div style="flex:1">
              <div class="row">
                <div>
                  <div class="cn">{esc(d['name_zh'])}</div>
                  <div class="en">{esc(d['name_en'])}</div>
                </div>
                <div class="price">{'' if d['price'] is None else 'HK$%s' % (('%g' % d['price']))}</div>
              </div>
              <div class="detail">
                {('<p><b>What it is.</b> %s</p>' % esc(d['what'])) if d['what'] else ''}
                {('<p><b>How to eat it.</b> %s</p>' % esc(d['eat'])) if d['eat'] else ''}
                {('<p><b>The name.</b> %s</p>' % esc(d['origin'])) if d['origin'] else ''}
                <p>{'<span class="tag">spicy</span>' if d['spicy'] else ''}
                {('<span class="alg">Allergens: %s</span>' % esc(d['allergens'])) if d['allergens'] else ''}</p>
              </div>
            </div>
          </div>
          <p class="more"><a href="/d/{menu_id}/{d['id']}" style="color:inherit">Dish ID card · 菜品身份证 →</a></p>
        </div>""")
    db.log_event(None, menu_id, "guest_view")
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(menu['shop_name'] or menu['title'])} — Taste &amp; Tale</title>
<style>{css}</style></head><body>
<div class="sheet">
  <h1 class="shop">{esc(menu['shop_name'] or menu['title'])}</h1>
  <p class="meta">{esc(menu['address'])}<br>{esc(menu['phone'])}</p>
  <div class="rule"></div>
  <p class="hint">Tap a dish to read what it is, how to eat it, and where the name comes from. You can also <a href="/scan/{menu_id}" style="color:inherit;text-decoration:underline">scan a dish photo</a>.</p>
  <div class="filters">
    <button class="chip" data-f="all">All dishes</button>
    <button class="chip" data-f="nospicy">Not spicy</button>
    <button class="chip" data-f="noallerg">No major allergens</button>
  </div>
  {''.join(parts) or '<p>This menu has no dishes yet.</p>'}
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
    base = os.environ.get("PUBLIC_BASE_URL") or str(request.base_url).rstrip("/")
    url = f"{base}/m/{menu_id}"
    img = qrcode.make(url)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")


@app.get("/api/public_base")
def public_base(request: Request):
    return {"base": os.environ.get("PUBLIC_BASE_URL") or str(request.base_url).rstrip("/")}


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
