# Solvr Tech — WhatsApp Marketing Templates (Meta Approved Flow)

To send **1,000 marketing messages/day** safely on Meta WhatsApp Cloud API (`+91 87507 10240`), you **must** use **Meta-approved `MARKETING` templates** and **opted-in contacts only**.

---

## Step 1 — Unlock 1,000 Messages/Day (`TIER_1K`)
Your number **`+91 87507 10240`** starts at **`TIER_250`** (250 unique business-initiated conversations per 24h).
To move to **`TIER_1K` (1,000/day)**:
1. Complete **Business Verification** in [Meta Business Settings → Security Center](https://business.facebook.com/settings/security) (upload GST / shop registration / utility bill).
2. Keep quality rating **`GREEN`** (only message people who opted in — zero spam!).
3. Once you send high-quality messages near your limit over a few days, Meta automatically upgrades **`TIER_250 → TIER_1K → TIER_10K`**.
4. Check your live tier anytime via:
   ```
   GET https://solvr-tech-whatsapp-bot.onrender.com/admin/meta-tier
   Header: X-Admin-Key: <ADMIN_API_KEY>
   ```

---

## Step 2 — Submit These Templates in Meta WhatsApp Manager
Go to **Meta Business Suite → WhatsApp Manager → Message templates → Create template**:

### Template 1: `solvr_web_app_offer_en` (Category: `MARKETING`, Language: `en`)
- **Body:**
  > Hi {{1}}! 👋 Looking to grow *{{2}}* online?
  >
  > At *Solvr Tech*, we build fast, mobile-friendly *Websites & Mobile Apps* for medical shops, clinics, stores, and growing businesses — with online orders, bookings, and WhatsApp integration.
  >
  > Tap below to share your requirement in 60 seconds or request a quick call!
- **Quick Reply Buttons:**
  1. `Get Free Quote` *(triggers your existing Solvr Tech intake bot!)*
  2. `STOP` *(triggers automatic opt-out suppression!)*

### Template 2: `solvr_web_app_offer_hi` (Category: `MARKETING`, Language: `hi`)
- **Body:**
  > नमस्ते {{1}} जी! 👋 क्या आप *{{2}}* को ऑनलाइन बढ़ाना चाहते हैं?
  >
  > *Solvr Tech* मेडिकल शॉप, क्लिनिक, दुकान और बिज़नेस के लिए *वेबसाइट और मोबाइल ऐप* बनाती है — ऑनलाइन ऑर्डर, बुकिंग और WhatsApp सपोर्ट के साथ।
  >
  > 60 सेकंड में अपनी ज़रूरत बताने के लिए नीचे टैप करें!
- **Quick Reply Buttons:**
  1. `फ्री कोट पाएं`
  2. `STOP`

---

## Step 3 — Sample Opted-In Contacts CSV (`contacts.csv`)
Only contacts with `opt_in=true` (or `yes` / `1`) will be sent. Everyone else is automatically skipped.

```csv
phone,name,business_name,opt_in
919876543210,Rahul,CarePlus Medical,true
919811112222,Dr. Neha,SmileCare Dental,yes
919822223333,Suresh,Suresh Traders,false
```

---

## Step 4 — Preview (Dry-Run) & Send a Campaign
Always run `dry_run=true` first to check eligible vs skipped counts and your daily tier limit!

```powershell
# 1. Dry-run preview (sends 0 messages)
curl -X POST "https://solvr-tech-whatsapp-bot.onrender.com/admin/campaigns/upload-csv?name=Jan-Launch&template_name=solvr_web_app_offer_en&language_code=en&dry_run=true" `
  -H "X-Admin-Key: <YOUR_ADMIN_API_KEY>" `
  -F "file=@contacts.csv"

# 2. Launch live (set dry_run=false)
curl -X POST "https://solvr-tech-whatsapp-bot.onrender.com/admin/campaigns/upload-csv?name=Jan-Launch&template_name=solvr_web_app_offer_en&language_code=en&dry_run=false" `
  -H "X-Admin-Key: <YOUR_ADMIN_API_KEY>" `
  -F "file=@contacts.csv"

# 3. Check live progress
curl "https://solvr-tech-whatsapp-bot.onrender.com/admin/campaigns/<campaign_id>" `
  -H "X-Admin-Key: <YOUR_ADMIN_API_KEY>"
```
