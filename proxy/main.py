import json
import os
import sqlite3
from datetime import date, datetime
from pathlib import Path

import httpx
import yaml
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

# --- Загрузка config.yaml ---
CONFIG_CANDIDATES = [
    Path(os.getenv("CONFIG_PATH", "")),
    Path("config.yaml"),
    Path("../config.yaml"),
]
CONFIG = {}
for p in CONFIG_CANDIDATES:
    if p and p.is_file():
        with p.open("r", encoding="utf-8") as f:
            CONFIG = yaml.safe_load(f) or {}
        break

UPSTREAM_URL = os.getenv("UPSTREAM_URL") or CONFIG.get("upstream_url", "https://api.openai.com")
DAILY_LIMIT_USD = float(os.getenv("DAILY_LIMIT_USD") or CONFIG.get("daily_limit_usd", 2.00))

tg_cfg = CONFIG.get("telegram") or {}
TG_TOKEN = os.getenv("TG_TOKEN") or tg_cfg.get("token", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID") or str(tg_cfg.get("chat_id", ""))

raw_prices = CONFIG.get("prices") or {}
PRICES = {
    k: (float(v[0]), float(v[1]))
    for k, v in raw_prices.items()
    if isinstance(v, (list, tuple)) and len(v) == 2
}
if "default" not in PRICES:
    PRICES["default"] = (2.50, 10.00)

# --- Настройки умного роутера моделей ---
ROUTING = CONFIG.get("routing") or {}
ROUTING_ENABLED = bool(ROUTING.get("enabled", False))
MAX_CHARS_CHEAP = int(ROUTING.get("max_chars_for_cheap", 1200))
CHEAP_MODEL = ROUTING.get("cheap_model", "gpt-4o-mini")
EXPENSIVE_MODEL = ROUTING.get("expensive_model", "gpt-4o")
COMPLEX_KEYWORDS = [k.lower() for k in (ROUTING.get("complex_keywords") or [])]

OLLAMA_CFG = ROUTING.get("ollama") or {}
OLLAMA_ENABLED = bool(OLLAMA_CFG.get("enabled", False))
OLLAMA_URL = str(OLLAMA_CFG.get("url", "http://127.0.0.1:11434")).rstrip("/")
OLLAMA_MODEL = OLLAMA_CFG.get("model", "qwen2.5-coder:7b")

DATA_DIR = Path("data")
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = str(DATA_DIR / "usage.db")

app = FastAPI(title="TokenSentry Proxy")


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS usage_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                day TEXT,
                model TEXT,
                prompt_tokens INTEGER,
                completion_tokens INTEGER,
                cost_usd REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                day TEXT PRIMARY KEY,
                sent_80 INTEGER DEFAULT 0,
                sent_100 INTEGER DEFAULT 0
            )
        """)


init_db()


def choose_route(req_json: dict) -> tuple[str, str]:
    """Возвращает (target_base_url, chosen_model) в зависимости от сложности запроса."""
    orig_model = req_json.get("model", "")
    if not ROUTING_ENABLED:
        return UPSTREAM_URL, orig_model

    text_parts = []
    for msg in req_json.get("messages") or []:
        c = msg.get("content", "")
        if isinstance(c, str):
            text_parts.append(c)
        elif isinstance(c, list):
            for item in c:
                if isinstance(item, dict) and item.get("type") == "text":
                    text_parts.append(item.get("text", ""))
    full_text = " ".join(text_parts).lower()

    is_complex = (
        len(full_text) > MAX_CHARS_CHEAP
        or any(kw in full_text for kw in COMPLEX_KEYWORDS)
    )

    if is_complex:
        return UPSTREAM_URL, EXPENSIVE_MODEL or orig_model

    if OLLAMA_ENABLED:
        return OLLAMA_URL, OLLAMA_MODEL

    return UPSTREAM_URL, CHEAP_MODEL or orig_model


def get_today_spend() -> float:
    today = date.today().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM usage_log WHERE day = ?",
            (today,),
        ).fetchone()
        return float(row[0])


def calc_cost(model: str, prompt_t: int, comp_t: int) -> float:
    in_price, out_price = PRICES.get(model, PRICES["default"])
    return (prompt_t * in_price + comp_t * out_price) / 1_000_000


async def send_tg(text: str):
    if not TG_TOKEN or not TG_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=10) as client:
        try:
            await client.post(
                url,
                data={"chat_id": TG_CHAT_ID, "parse_mode": "HTML", "text": text},
            )
        except Exception:
            pass


async def record_usage(today: str, model: str, pt: int, ct: int, prev_spent: float):
    if pt == 0 and ct == 0:
        return
    cost = calc_cost(model, pt, ct)
    ts = datetime.now().strftime("%H:%M:%S")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO usage_log(ts, day, model, prompt_tokens, completion_tokens, cost_usd) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ts, today, model, pt, ct, cost),
        )
    new_spent = prev_spent + cost
    if new_spent >= DAILY_LIMIT_USD * 0.8:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT sent_80 FROM alerts WHERE day = ?", (today,)
            ).fetchone()
            if not row or row[0] == 0:
                conn.execute(
                    "INSERT INTO alerts(day, sent_80) VALUES(?, 1) "
                    "ON CONFLICT(day) DO UPDATE SET sent_80 = 1",
                    (today,),
                )
                await send_tg(
                    f"⚠️ <b>[TokenSentry] Израсходовано 80% лимита</b>\n"
                    f"Расход: <b>${new_spent:.4f}</b> / ${DAILY_LIMIT_USD:.2f}"
                )


def extract_usage_from_dict(data: dict) -> tuple[str, int, int]:
    model = data.get("model") or "default"
    usage = data.get("usage")
    if isinstance(usage, dict):
        pt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        ct = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        return model, pt, ct
    msg = data.get("message")
    if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
        model = msg.get("model") or model
        pt = int(msg["usage"].get("input_tokens") or 0)
        ct = int(msg["usage"].get("output_tokens") or 0)
        return model, pt, ct
    return model, 0, 0


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    today = date.today().isoformat()
    spent = get_today_spend()
    pct = min(100.0, (spent / DAILY_LIMIT_USD * 100) if DAILY_LIMIT_USD > 0 else 0.0)
    bar_color = "#22c55e" if pct < 70 else ("#f59e0b" if pct < 90 else "#ef4444")

    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT ts, model, prompt_tokens, completion_tokens, cost_usd "
            "FROM usage_log WHERE day = ? ORDER BY id DESC LIMIT 20",
            (today,),
        ).fetchall()

    table_rows = "".join(
        f"<tr><td>{r[0]}</td><td><code>{r[1]}</code></td>"
        f"<td>{r[2]:,}</td><td>{r[3]:,}</td><td>${r[4]:.5f}</td></tr>"
        for r in rows
    ) or '<tr><td colspan="5" style="text-align:center;color:#94a3b8;">Запросов за сегодня пока нет</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta http-equiv="refresh" content="5">
  <title>TokenSentry Dashboard</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 32px; }}
    .wrap {{ max-width: 820px; margin: 0 auto; }}
    .card {{ background: #1e293b; border-radius: 12px; padding: 20px 24px; margin-bottom: 20px; }}
    .top {{ display: flex; justify-content: space-between; align-items: baseline; }}
    .muted {{ color: #94a3b8; font-size: 14px; }}
    .big {{ font-size: 32px; font-weight: 700; margin: 8px 0; }}
    .bar-bg {{ background: #334155; border-radius: 999px; height: 12px; overflow: hidden; }}
    .bar {{ background: {bar_color}; height: 100%; width: {pct:.1f}%; transition: width .3s; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
    th, td {{ padding: 10px 8px; border-bottom: 1px solid #334155; text-align: left; }}
    th {{ color: #94a3b8; font-weight: 500; }}
    code {{ background: #0f172a; padding: 2px 6px; border-radius: 4px; color: #38bdf8; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="top">
        <h2 style="margin:0;">🛡️ TokenSentry</h2>
        <span class="muted">{today} · {UPSTREAM_URL}</span>
      </div>
      <div class="big">${spent:.4f} <span class="muted" style="font-size:18px;">/ ${DAILY_LIMIT_USD:.2f}</span></div>
      <div class="bar-bg"><div class="bar"></div></div>
      <div class="muted" style="margin-top:8px;">Использовано {pct:.1f}% дневного бюджета · Остаток: ${max(0.0, DAILY_LIMIT_USD - spent):.4f} · Роутер: {"ВКЛ" if ROUTING_ENABLED else "ВЫКЛ"}</div>
    </div>
    <div class="card">
      <h3 style="margin-top:0;">Последние запросы</h3>
      <table>
        <thead><tr><th>Время</th><th>Модель</th><th>Input</th><th>Output</th><th>Стоимость</th></tr></thead>
        <tbody>{table_rows}</tbody>
      </table>
    </div>
  </div>
</body>
</html>"""


@app.get("/status")
async def status():
    today = date.today().isoformat()
    spent = get_today_spend()
    return {
        "day": today,
        "spent_usd": round(spent, 6),
        "daily_limit_usd": DAILY_LIMIT_USD,
        "remaining_usd": round(max(0.0, DAILY_LIMIT_USD - spent), 6),
        "upstream": UPSTREAM_URL,
        "routing_enabled": ROUTING_ENABLED,
    }


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(path: str, request: Request):
    today = date.today().isoformat()
    spent = get_today_spend()

    if spent >= DAILY_LIMIT_USD:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT sent_100 FROM alerts WHERE day = ?", (today,)
            ).fetchone()
            if not row or row[0] == 0:
                conn.execute(
                    "INSERT INTO alerts(day, sent_100) VALUES(?, 1) "
                    "ON CONFLICT(day) DO UPDATE SET sent_100 = 1",
                    (today,),
                )
                await send_tg(
                    f"🛑 <b>[TokenSentry] Лимит исчерпан!</b>\n"
                    f"Расход за {today}: <b>${spent:.4f}</b> / ${DAILY_LIMIT_USD:.2f}\n"
                    f"Запросы заблокированы."
                )
        return JSONResponse(
            status_code=429,
            content={"error": f"TokenSentry: daily limit ${DAILY_LIMIT_USD:.2f} reached"},
        )

    body = await request.body()
    req_json = {}
    is_stream = False
    try:
        req_json = json.loads(body) if body else {}
        is_stream = bool(req_json.get("stream", False))
    except Exception:
        pass

    chosen_upstream = UPSTREAM_URL
    if req_json and request.method == "POST":
        chosen_upstream, chosen_model = choose_route(req_json)
        if chosen_model and req_json.get("model") != chosen_model:
            req_json["model"] = chosen_model
            body = json.dumps(req_json).encode("utf-8")

    headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in ("host", "content-length")
    }
    target = f"{chosen_upstream.rstrip('/')}/{path}"

    if is_stream:
        client = httpx.AsyncClient(timeout=180)
        req = client.build_request(request.method, target, headers=headers, content=body)
        resp = await client.send(req, stream=True)

        async def stream_gen():
            model = "default"
            in_tokens = 0
            out_tokens = 0
            buffer = ""
            try:
                async for chunk in resp.aiter_bytes():
                    yield chunk
                    text = chunk.decode("utf-8", errors="ignore")
                    buffer += text
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip()
                        if line.startswith("data: "):
                            payload = line[6:].strip()
                            if payload and payload != "[DONE]":
                                try:
                                    d = json.loads(payload)
                                    m, pt, ct = extract_usage_from_dict(d)
                                    if m != "default":
                                        model = m
                                    if pt:
                                        in_tokens = max(in_tokens, pt)
                                    if ct:
                                        out_tokens = max(out_tokens, ct)
                                except Exception:
                                    pass
            finally:
                await resp.aclose()
                await client.aclose()
                await record_usage(today, model, in_tokens, out_tokens, spent)

        return StreamingResponse(
            stream_gen(),
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "text/event-stream"),
        )

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.request(
            request.method, target, headers=headers, content=body
        )

    if resp.status_code == 200 and "application/json" in resp.headers.get("content-type", ""):
        try:
            data = resp.json()
            model, pt, ct = extract_usage_from_dict(data)
            await record_usage(today, model, pt, ct, spent)
        except Exception:
            pass

    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type"),
    )