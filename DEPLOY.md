# Deploying Solvr Tech WhatsApp Bot 24/7

Your project includes `Dockerfile`, `render.yaml`, and `Procfile`, so you can run it 24/7 without keeping your PC on.

## 1. Deploy the Server (Pick One)

### Option A — Render (Easiest with `render.yaml`)
1. Push this folder to a **private** GitHub repository (`.gitignore` already excludes `.env`, `data/`, `leads/`, and `.venv/`).
2. Sign in to [Render](https://render.com/) → **New → Blueprint** → connect your GitHub repo.
   - *(Or **New → Web Service**, choose **Docker**, and set the env vars manually.)*
3. Enter the secret environment variables from your local `.env`:
   `GEMINI_API_KEY`, `GOOGLE_SHEETS_WEBHOOK_URL`, `WHATSAPP_TOKEN` (use your **permanent System User token** from Step 2 below), `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, and optional `GOOGLE_SHEETS_SECRET`.
4. Render gives you a permanent HTTPS URL like:
   `https://solvr-tech-whatsapp-bot.onrender.com`
   - Landing page: `/` (use as **App Website URL** in Meta!)
   - Privacy policy: `/privacy` (use as **Privacy Policy URL** in Meta!)
   - Health check: `/health`
   - Meta webhook: `/webhook`
   *(Note: Render's free tier sleeps after 15 minutes of inactivity and wakes up on the next request — upgrade to Starter or add a free 10-minute ping to `/health` using [UptimeRobot](https://uptimerobot.com/) for instant replies.)*

### Option B — Railway
1. Push to GitHub → sign in to [Railway](https://railway.app/) → **New Project → Deploy from GitHub Repo**.
2. Railway auto-detects `Dockerfile` / `Procfile`. Add the same environment variables (`ENV=production` included) and generate a public domain under **Settings → Networking**.

### Option C — Google Cloud Run (Always fast, scale-to-zero)
```powershell
gcloud run deploy solvr-tech-whatsapp-bot `
  --source . `
  --region asia-south1 `
  --allow-unauthenticated
```
Then add the environment variables in Cloud Run → **Variables & Secrets**.

---

## 2. Create a Permanent Meta System User Token (Never Expires!)
1. Go to [Meta Business Settings](https://business.facebook.com/settings/).
2. Left menu → **Users → System users** → click **Add** → name it `SolvrBot`, role **Admin**.
3. Click **Assign assets** on `SolvrBot`:
   - **Apps** → select **`Automation for WA`** → enable **Manage app / Full control**.
   - **WhatsApp accounts** → select your WABA (`1816087709502998`) → enable **Full control**.
4. Click **Generate new token**:
   - Select app **`Automation for WA`**
   - Token expiration: **Never**
   - Permissions: **`whatsapp_business_messaging`** and **`whatsapp_business_management`**
5. Copy that token into `WHATSAPP_TOKEN` on your cloud host (Render / Railway / Cloud Run).

---

## 3. Point Meta's Webhook to Your Permanent URL
1. In Meta App **`Automation for WA`** → **WhatsApp → Configuration → Webhook → Edit**:
   - **Callback URL:** `https://<your-permanent-domain>/webhook`
   - **Verify token:** same `WHATSAPP_VERIFY_TOKEN` as your host
   - Click **Verify and save** and ensure **`messages`** is **Subscribed**.
2. Re-subscribe your WABA (`1816087709502998`) to your new permanent URL:
   ```powershell
   POST https://graph.facebook.com/v21.0/1816087709502998/subscribed_apps
   Authorization: Bearer <PERMANENT_TOKEN>
   Body: {"override_callback_uri": "https://<your-permanent-domain>/webhook", "verify_token": "<WHATSAPP_VERIFY_TOKEN>"}
   ```
3. In **App Settings → Basic**:
   - **Website URL:** `https://<your-permanent-domain>/`
   - **Privacy Policy URL:** `https://<your-permanent-domain>/privacy`

---

## 4. Switch to Your Real Business Number (Optional When Ready)
- Using a **separate dedicated number** for the Cloud API bot is safest so you don't disconnect chats on your existing WhatsApp Business mobile app (unless your account supports Meta's **Coexistence** onboarding).
- Add it under **WhatsApp → API Setup → Add phone number**, verify it via OTP, and update `WHATSAPP_PHONE_NUMBER_ID` on your cloud host.

## 5. Security Checklist
- [ ] `ENV=production` is set (automatically blocks `/leads` and `/test-chat` unless `X-Admin-Key` matches `ADMIN_API_KEY`).
- [ ] `WHATSAPP_APP_SECRET` is set (enables both inbound `X-Hub-Signature-256` verification and outbound `appsecret_proof`).
- [ ] `SHARED_SECRET` (Apps Script) matches `GOOGLE_SHEETS_SECRET` (cloud host).
- [ ] Test rows deleted from `Leads` tab in **Solvr Tech - WhatsApp Leads**.
