# TokenSentry

Lightweight self-hosted **AI Budget Proxy & Smart Model Router** for coding agents (Claude Code, Cursor, Cline, scripts) with a real-time web dashboard, hard daily spend caps, Telegram alerts, and one-click setup.

---

## Features

- **Smart Model Router** — automatically sends simple/short prompts to a cheap model (e.g. `gpt-4o-mini` / `claude-3-5-haiku`) and complex ones to a strong model (e.g. `gpt-4o` / `claude-sonnet-4`). Optional local **Ollama** support (disabled by default).
- **OpenAI & Anthropic compatible** (`/v1/chat/completions`, `/v1/messages`)
- **Streaming (SSE) support** — counts tokens on the fly without buffering responses
- **Hard daily limit (`429 Too Many Requests`)** — stops runaway agent loops before they drain your balance
- **Telegram alerts** at **80%** and **100%** of your daily budget
- **Minimal dark web dashboard** at `http://127.0.0.1:8088/` (auto-refreshes every 5s)
- **Zero external DB** — everything is stored locally in SQLite (`data/usage.db`)
- **Interactive Setup Wizard** — one command installs dependencies, asks your settings, builds `config.yaml`, and starts the proxy

---

## Quick Start

1. Clone the repository:
   ```bash
   git clone [https://github.com/freiv-dev/tokensentry.git](https://github.com/freiv-dev/tokensentry.git)
   cd tokensentry


## Support

If these scripts saved you an evening of debugging, you can support the project:

* **TON / USDT (TON network):** `UQCSeJuuv2aB3n6MWZhC9USzPZbLnbyqAfcpXCulJegTFqCB`
* **USDT (TRC20):** `TDdCBzxCBJFmnPZuTbLb5CJ3TVop6edtco`