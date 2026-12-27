# Solvr Tech — WhatsApp Business Lead Bot (Gemini API + Google Sheets)

An automated WhatsApp Business intake assistant for **Solvr Tech** built with **FastAPI**, the **Gemini Interactions API** (`google-genai`, `gemini-helium`), **Meta WhatsApp Cloud API**, and **Google Sheets** (with optional SMTP email and local backups).

When a potential client (e.g., a medical shop, clinic, salon, or firm) messages your WhatsApp Business number, the bot:
1. Welcomes them on behalf of **Solvr Tech**.
2. Collects their business details and website requirements in short, friendly WhatsApp messages (matching English, Hindi, Hinglish, etc.).
3. Recaps the requirements and asks them to confirm.
4. Calls `submit_lead_summary` to append a structured row — including the **Executive Summary** and full **Conversation Transcript** — to your **Google Sheet**, saves a local backup in `./leads/`, and optionally sends an email.

## Files
- [app.py](app.py) — FastAPI webhook server (`GET /webhook`, `POST /webhook`, `POST /test-chat`, `GET /leads`, `GET /health`).
- [bot.py](bot.py) — Stateful multi-turn Gemini Interactions API agent for Solvr Tech with transcript recording and `submit_lead_summary` tool calling.
- [notifier.py](notifier.py) — Google Sheets webhook sender, optional HTML/plain-text SMTP email sender, and local lead archive.
- [google_sheets_script.gs](google_sheets_script.gs) — Ready-to-paste Google Apps Script that creates the header row and appends leads to your Sheet.
- [store.py](store.py) — SQLite persistence for WhatsApp sessions, message transcripts, webhook deduplication, and leads.
- [simulate.py](simulate.py) — Terminal simulator to test conversations locally before connecting Meta.
- [.env.example](.env.example) — Configuration template.

## 1. Setup & Local Test
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```
Edit `.env` and add `GEMINI_API_KEY` (`BUSINESS_NAME=Solvr Tech` is already set).

Test the chat flow immediately in your terminal:
```powershell
python simulate.py
```

## 2. Connect Your Google Sheet (2 Minutes, No Cloud Console Needed)
1. Open your Google Sheet (or create a new blank one).
2. Go to **Extensions → Apps Script**.
3. Replace the contents of `Code.gs` with [google_sheets_script.gs](google_sheets_script.gs).
   - *(Optional)* Set `SHARED_SECRET` to a random string and put the exact same value in `GOOGLE_SHEETS_SECRET` in `.env`.
4. Click **Deploy → New deployment**, choose type **Web app**:
   - **Execute as**: Me
   - **Who has access**: Anyone
5. Authorize when prompted, copy the generated Web App URL, and paste it into `GOOGLE_SHEETS_WEBHOOK_URL` in `.env`.

On the first captured lead, the script automatically creates a `Leads` tab with bold headers covering timestamp, WhatsApp number/name, client & business details, website goal, pages, features, budget, timeline, **Executive Summary**, notes, and **Conversation Transcript**.

## 3. Connect to Meta WhatsApp Business Cloud API
1. Go to [Meta for Developers](https://developers.facebook.com/) → **My Apps** → create a **Business** app → add **WhatsApp**.
2. Copy your **Access Token** (`WHATSAPP_TOKEN`) and **Phone Number ID** (`WHATSAPP_PHONE_NUMBER_ID`) into `.env`. For production, generate a permanent System User token in Business Settings.
3. Add your **App Secret** (`WHATSAPP_APP_SECRET`) from **App Settings → Basic** so incoming webhook signatures (`X-Hub-Signature-256`) are verified.
4. Set a random `WHATSAPP_VERIFY_TOKEN` in `.env`.
5. Run the server:
   ```powershell
   uvicorn app:app --host 0.0.0.0 --port 8000
   ```
6. Expose port `8000` over HTTPS (for testing use Cloudflare Tunnel / ngrok; for production deploy to Cloud Run, Railway, Render, etc.).
7. In Meta App → **WhatsApp → Configuration → Webhook**:
   - **Callback URL**: `https://<your-public-domain>/webhook`
   - **Verify token**: same value as `WHATSAPP_VERIFY_TOKEN`
   - Subscribe to the **`messages`** webhook field.

## API Endpoints
- `GET /health` — health check
- `GET /webhook` — Meta verification handshake
- `POST /webhook` — receives WhatsApp messages (returns `200` immediately and replies in the background)
- `POST /test-chat` — local test endpoint (`{"wa_id": "test-1", "message": "Hi, I own a medical shop"}`)
- `GET /leads` — view captured leads stored in SQLite

> Note: Before exposing publicly, protect or disable `/test-chat` and `/leads`. Clients can type `reset` or `new project` at any time to start a fresh requirements session.
