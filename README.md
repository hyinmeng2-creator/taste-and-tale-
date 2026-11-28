# Taste & Tale

A bilingual menu studio for small Hong Kong shops: the owner uploads dishes once, picks a shop-type template, tags signature / recommended / specialty / limited dishes, exports an A4 PDF, and the printed menu carries a QR code that opens a guest page explaining each dish.

## Run it (3 steps)

```bash
cd app
pip install -r requirements.txt
./run.sh            # http://localhost:8000
```

Python 3.10+. The database is created automatically at `data/taste.db` and seeded from `data/corpus.csv` on first start; on later starts CSV rows are upserted into the existing corpus without touching account or menu data. Search matches both traditional and simplified Chinese.

## What is inside

| Path | Purpose |
| --- | --- |
| `backend/main.py` | FastAPI app: auth, menus, dishes, corpus search, draft endpoint, guest page, QR image, event log |
| `backend/db.py` | SQLite schema + corpus seeding / CSV sync |
| `frontend/index.html` | Single-page owner workspace: menu list, editor, live A4 preview, print, QR |
| `data/corpus.csv` | Project corpus of Chinese dishes, nine fields per dish (zh/en/jyutping/what/eat/origin/allergens/tags/verified) |
| `data/taste.db` | Created on first run (not shipped) |

## Account model

The shop registers with a shop name and a password. Menus and dishes are stored against the account, so the next visit edits the existing menu instead of starting over. Sessions are httpOnly cookies; passwords are stored as PBKDF2-SHA256 hashes with a per-user salt.

On a fresh start there is no preloaded account: choose any shop name and a password of at least 4 characters to register. The project demo screenshots use a local sample shop (`祥兴烧味`); it exists only in the developer's local database and is not part of the package.

## Free vs Premium templates

The free tier ships eight shop-type templates: `cha` 茶记, `roast` 烧腊档, `noodle` 面家, `breakfast` 晨光早餐, `dimsum` 茶楼, `snack` 小食街, `seafood` 海排, `heritage` 老字号. Three refined templates (`artisan`, `minimal`, `bar`) appear in the style picker marked **Premium · 联系报价**; the owner can preview the look in the A4 sheet, but a premium template is never saved to the free menu — the backend strips any premium style on create/update and falls back to the saved free style. Legacy ids from older builds (`night`) map onto the nearest current free template. This version models a freemium custom-design service enquiry only; there is no online checkout, payment gateway, or order record in the current build, and integrating one is listed as future work.

## Draft endpoint (LLM optional, cheap by default)

`POST /api/draft {"name_zh": "干炒鸡河"}`

1. Looks the dish up in `data/corpus.csv` → returns the corpus copy, `source: "corpus"`, `verified: true`. **No model call, no cost.**
2. If not found and a key is configured, retrieves three similar corpus entries as grounding and asks the model for a four-field draft → `source: "llm"`, `verified: false`, plus `provider`/`model`/`tokens` for traceability.
3. Otherwise returns `source: "none"` plus near-name suggestions; the owner writes the copy and it is marked `owner`.

Cost control: the prompt is capped at 260 output tokens, the response is cached per `(provider, model, dish)` in the `llm_cache` table, so a second click on the same dish costs nothing. A typical draft is a few hundred tokens; at current entry-level prices that is well under one cent per dish — check your provider's page for the exact rate before quoting it in the report.

Choosing a provider (`TASTE_LLM_PROVIDER`):

| Provider | Default model | Why |
| --- | --- | --- |
| `deepseek` (default) | `deepseek-chat` | Cheapest of the practical options, strong Chinese, OpenAI-compatible API |
| `siliconflow` | `Qwen/Qwen2.5-7B-Instruct` | Small open model, good for short copy, low price |
| `doubao` | Ark flash/lite endpoint id | Use if the course expects Doubao; pick the flash or lite endpoint for the lowest price |
| `openai` | `gpt-4o-mini` | Fallback only, most expensive |

Set up in one line:

```bash
TASTE_LLM_PROVIDER=deepseek TASTE_LLM_KEY=sk-... ./run.sh
```

`GET /api/llm_status` reports whether a key is present, and the owner workspace shows the provider in the sidebar. Without a key the product still works: drafting falls back to the corpus only, which keeps the demo reproducible with zero cost.


## Corpus fields

`name_zh, name_en, jyutping, what, eat, origin, allergens, tags, verified`

Every row marks whether it was checked by hand. In the report, the corpus is described as project-authored, with each field written for a reader who has never seen the dish; no text is copied from recipe sites.

## Event log

`events` records `menu_created`, `menu_updated`, `dish_added`, `dish_edited`, `guest_view` with timestamps; the owner can download it as CSV from the workspace (`/api/events.csv`). This is the evidence for the "activity logging" part of the closed loop.

## Known limits (state them, do not hide them)

- No password reset, no email verification; this is a prototype account system.
- Photos are stored as URLs, not uploaded files; a hosted deployment needs an upload path for real shops.
- The guest page currently offers "not spicy" and "no major allergens" filters; richer personalisation (dish-level portion, dietary profiles) is future work.
- Dishes outside the corpus have no automatic copy unless an LLM key is configured.
- Photo recognition matches only dishes already uploaded or printed on this menu; it does not identify arbitrary dishes.

## Demo screenshots (`screenshots/`)

| File | What it shows |
| --- | --- |
| `owner_workspace.png` | Owner workspace: menu list, shop fields, eight free shop-type templates + three locked Premium cards, A4 preview |
| `premium_preview.png` | Artisan Premium template in preview with the locked-enquiry banner; not saved to the free menu |
| `guest_mobile.png` | Guest menu page: bilingual dishes, what / how to eat / name / allergens, dietary filters |
| `dish_id_card.png` | Single Dish ID card: photo, bilingual name, dish number, four fields, allergen callout |
| `library_search.png` | Corpus search matching traditional Chinese against the simplified corpus |
| `print_per_dish_qr.png` | A4 sheet with a per-dish QR code for the print-and-laminate flow |
| `scan_page.png` | Guest photo-match scan page |

## Reproduction check

```bash
curl -s localhost:8000/api/stats            # corpus size
curl -s -X POST localhost:8000/api/register -H 'Content-Type: application/json' \
  -d '{"shop_name":"demo","password":"demo1234"}' -c c.txt
curl -s -b c.txt -X POST localhost:8000/api/menus -H 'Content-Type: application/json' \
  -d '{"title":"Lunch","shop_name":"Demo","style":"cha"}'
```
