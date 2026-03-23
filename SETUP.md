# Sell Sheet Agent — Setup Guide

## 1. Fill in your distributor info

Edit `config/tenants.json` with your real distributor name, rep names, emails, and phone numbers.
Add additional reps under the `"reps"` array. Each rep's email address is how the agent
authenticates them — only registered emails will receive sell sheets.

---

## 2. Add your distributor logo

Drop your logo file at the path specified in `tenants.json` under `logo_filename`:
```
sell_sheet_agent/assets/logos/<tenant_id>/logo.png
```
PNG format, recommended width ~400px. The app will refuse to start without this file.

---

## 3. Set up Google Sheets

### 3a. Create the spreadsheet
1. Go to [Google Sheets](https://sheets.google.com) and create a new spreadsheet
2. Rename the first tab to `wine_list`
3. Copy your Spreadsheet ID from the URL:
   `https://docs.google.com/spreadsheets/d/**THIS_PART**/edit`

### 3b. Create a service account
1. Go to [Google Cloud Console](https://console.cloud.google.com)
2. Create a new project (or use an existing one)
3. Enable **Google Sheets API** and **Google Drive API**
4. Go to IAM → Service Accounts → Create Service Account
5. Download the JSON key file
6. Share your Google Sheet with the service account email address (give it **Editor** access)

### 3c. Encode the key
```bash
python -c "import base64; print(base64.b64encode(open('key.json','rb').read()).decode())"
```
Copy the output — this is your `GOOGLE_SERVICE_ACCOUNT_B64` value.

### 3d. Import your existing wine list
```bash
cd sell_sheet_agent
pip install -r requirements.txt
python import_excel.py --file "your_wine_list.xlsx" --sheet-id "YOUR_SHEET_ID"
```
Follow the column mapping wizard. Use `--dry-run` first to preview.

---

## 4. Set up Gmail for the agent

The agent uses a **dedicated Gmail account** for both receiving requests (IMAP) and
sending replies (SMTP). Do not use a personal account — create a new one specifically
for the agent (e.g. `winesheetagent@gmail.com`).

### 4a. Enable 2-Step Verification
The agent authenticates via an App Password, which requires 2FA to be enabled:
1. Go to your Google Account → Security
2. Enable **2-Step Verification** if not already on

### 4b. Create an App Password
1. Go to Google Account → Security → **App Passwords**
   (Direct link: https://myaccount.google.com/apppasswords)
2. Select app: **Mail** — Select device: **Other (Custom name)** → name it "Sell Sheet Agent"
3. Google generates a **16-character password** — copy it immediately (shown once)
4. Strip spaces before saving. It should look like: `abcdabcdabcdabcd`
5. This is your `GMAIL_APP_PASSWORD`

### 4c. Allow IMAP access
1. In Gmail → Settings → See all settings → **Forwarding and POP/IMAP**
2. Enable **IMAP Access**
3. Save changes

### 4d. Set credentials in .env
```
GMAIL_ADDRESS=youragent@gmail.com
GMAIL_APP_PASSWORD=abcdabcdabcdabcd
GMAIL_POLL_INTERVAL=15
```
The agent polls the inbox every `GMAIL_POLL_INTERVAL` seconds for new UNSEEN emails.
15 seconds gives a good balance of responsiveness and resource usage.

---

## 5. Get your xAI / Grok API key

1. Go to [console.x.ai](https://console.x.ai)
2. Create an API key
3. This is your `XAI_API_KEY`
4. Set `XAI_MODEL=grok-4-1-fast` for best performance

---

## 6. Configure environment variables

Copy `.env.example` to `.env` and fill in all values:
```bash
cp .env.example .env
# Edit .env with your values
```

Required variables:

| Variable | Description |
|---|---|
| `XAI_API_KEY` | xAI/Grok API key |
| `XAI_MODEL` | Model name (use `grok-4-1-fast`) |
| `GMAIL_ADDRESS` | Agent Gmail address |
| `GMAIL_APP_PASSWORD` | 16-char App Password (no spaces) |
| `GMAIL_POLL_INTERVAL` | Seconds between inbox checks (use `15`) |
| `GOOGLE_SHEETS_ID` | Google Sheets spreadsheet ID |
| `GOOGLE_SERVICE_ACCOUNT_B64` | Base64-encoded service account JSON |
| `WINE_LIST_TAB` | Sheet tab name (default: `wine_list`) |
| `DB_PATH` | Path to SQLite request log (default: `requests.db`) |

---

## 7. Test locally

```bash
cd sell_sheet_agent
pip install -r requirements.txt
python app.py
```

The app starts on `http://localhost:5000`. Verify the health check:
```
GET http://localhost:5000/health
```

You should see in the logs:
- `All N tenant logo(s) validated OK`
- `Starting Gmail poller for <your address> (interval=15s)`

To test end-to-end: send an email **from one of the registered rep addresses** to the
agent Gmail address with a wine request. Within ~30 seconds you should receive a `.docx`
sell sheet back.

Example email body:
```
Make a sell sheet for:
Caymus Special Selection Cabernet Sauvignon 2021
Jordan Cabernet Sauvignon 2020
```

---

## 8. Deploy to Render.com

1. Push this repo to a **private** GitHub repository
   (the `sell_sheet_agent/` folder should be the repo root where `render.yaml` lives)
2. Go to [render.com](https://render.com) → New → Web Service → Connect GitHub repo
3. Render detects `render.yaml` automatically — no manual config needed
4. In the Render dashboard, set the following **secret** environment variables:
   - `XAI_API_KEY`
   - `GMAIL_ADDRESS`
   - `GMAIL_APP_PASSWORD`
   - `GOOGLE_SERVICE_ACCOUNT_B64`
   - `GOOGLE_SHEETS_ID`
5. Deploy — you'll get a URL like `https://sell-sheet-agent.onrender.com`
6. Confirm the health check passes: `GET https://sell-sheet-agent.onrender.com/health`
7. Check Render logs to confirm `Starting Gmail poller` appears
8. Send a test email from a registered rep address to verify end-to-end

> **Important:** `render.yaml` sets `--workers 1`. Do not change this. Multiple Gunicorn
> workers would each start their own Gmail poller thread, causing every email to be
> processed multiple times.

> **Note on SQLite persistence:** The SQLite `requests.db` file is written to Render's
> ephemeral filesystem and will reset on each deploy. For persistent logging across deploys,
> add a Render Persistent Disk (under your service settings) and set `DB_PATH` to a path
> on that disk (e.g. `/data/requests.db`).

---

## 9. Send your first production email

Email the agent Gmail address from a registered rep address:

```
Subject: Sell sheet request

Make a sell sheet for Caymus Special Selection 2021 and Jordan Cab 2020
```

You will receive an immediate acknowledgment email, then the `.docx` sell sheet
within 30–90 seconds depending on how many wines were requested.

---

## Sheet Schema Reference

Your `wine_list` tab needs these columns (the import script sets them up):

| Column | Description | Required? |
|--------|-------------|-----------|
| `producer_name` | Winery name | Yes |
| `wine_name` | Wine/label name | Yes |
| `vintage` | Year (or NV) | Yes |
| `appellation` | e.g. Napa Valley | No |
| `varietal` | e.g. Cabernet Sauvignon | No |
| `bottle_price` | Price per bottle ($) | Yes |
| `case_price` | Price per case ($) | Yes |
| `case_size` | Usually 12 | No (default 12) |
| `bottle_size` | e.g. 750ml | No |
| `wine_color` | red / white / rosé / sparkling | No (auto-detected from varietal) |
| `in_stock` | TRUE or FALSE | No (default TRUE) |
| `producer_domain` | e.g. `caymusvineyards.com` | No (enables producer logo on single-producer sheets) |
| `notes_override` | Pre-written tasting note | No (skips LLM generation if set) |

---

## Adding a New Distributor (Tenant)

1. Add a new entry to `config/tenants.json` following the existing structure
2. Add the distributor's logo at `assets/logos/<tenant_id>/logo.png`
3. Create a new Google Sheet for their wine list and share it with the service account
4. Register the new `google_sheets_id` in `tenants.json`
5. Redeploy to Render (or restart locally)

> Note: Tenant configuration is loaded once at startup. Changes to `tenants.json`
> require a process restart to take effect.

---

## Troubleshooting

**App won't start:**
Check that every tenant's logo file exists at the path specified in `tenants.json`.

**Gmail poller not starting:**
Check that `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` are set in `.env`.
Verify IMAP is enabled in Gmail settings.

**No email received after sending a request:**
- Confirm the sending address is registered in `tenants.json`
- Check app logs for `Unregistered sender` warnings
- Verify the Google Sheet is shared with the service account email

**Wine not found:**
Check spelling in your Google Sheet. The fuzzy matcher is forgiving but the producer
name must be reasonably close. Try lowering `PRODUCER_MATCH_THRESHOLD` in
`services/sheets_service.py` if needed.

**No producer logo on single-producer sheets:**
Add the producer's domain to the `producer_domain` column in your Google Sheet
(e.g., `caymusvineyards.com`).

**Critic scores missing:**
The LLM only returns scores it is confident about. For less well-known producers
this will often be empty — that is intentional.
