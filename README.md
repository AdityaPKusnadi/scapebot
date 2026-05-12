# DISH Phone-Number Checker (DrissionPage)

Automated tool that checks phone numbers against the DISH account-identification page (`https://my.dish.com/identify?flow=FOI`) and records whether each number is recognised or not.

**Two backends available:**

| Backend | File | Method | Best for |
|---|---|---|---|
| **Web scraper** | `dish_checker_dp.py` | DrissionPage / Chrome CDP | Fast, free, needs a browser |
| **IVR caller** | `dish_ivr_caller.py` | Twilio phone calls + Whisper | No browser needed, works when site blocks bots |

---

## Prerequisites

| Requirement | Notes |
|---|---|
| **Python 3.10+** | Tested on 3.13 |
| **Google Chrome** | Must be installed normally |
| **pip** | For installing Python packages |

---

## Setup

```bash
# 1. Clone / copy the project
cd scapebot

# 2. Install dependencies
pip install DrissionPage pandas
```

---

## Prepare your input CSV

The input file should contain phone numbers as **comma-separated values**.  
Any of these formats work — the script strips all non-digit characters automatically:

```
5551234567,5559876543,2125551234
(212) 555-1234, 555.987.6543
1-202-555-1234
```

Blank cells, text, or numbers that aren't 10/11 digits are **silently skipped**.

---

## Usage

### Takeover mode (RECOMMENDED — most stealthy)

Connect to your **existing Chrome** that you use day-to-day. Your real cookies, history, extensions, and fingerprint carry over — making the session indistinguishable from a human.

**Step 1:** Close all Chrome windows, then relaunch Chrome with remote debugging:

```bash
chrome.exe --remote-debugging-port=9222
```

**Step 2:** Run the script with `--takeover`:

```bash
python dish_checker_dp.py -i phones.csv --takeover
```

### Fresh run (ignore previous results)

```bash
python dish_checker_dp.py -i phones.csv --takeover --fresh
```

### Specify output file

```bash
python dish_checker_dp.py -i phones.csv --takeover -o results.csv
```

### Normal mode (launch new Chrome)

```bash
python dish_checker_dp.py -i phones.csv
```

### With a Chrome profile (alternative to takeover)

```bash
python dish_checker_dp.py -i phones.csv --profile "C:\Users\YOU\AppData\Local\Google\Chrome\User Data"
```

### Headless mode

```bash
python dish_checker_dp.py -i phones.csv --headless
```

> **Warning:** Headless mode is *more* detectable. If you see "Technical Difficulties", use `--takeover` instead.

### All options

```
usage: dish_checker_dp.py [-h] -i INPUT [-o OUTPUT] [--takeover] [--headless]
                          [--profile PROFILE] [--retries RETRIES]
                          [--delay-min DELAY_MIN] [--delay-max DELAY_MAX]
                          [--fresh] [--debug]

  -i, --input       Path to input CSV file (required)
  -o, --output      Path for results CSV (default: <input>_results.csv)
  --takeover        Connect to existing Chrome on port 9222 (RECOMMENDED)
  --headless        Run without visible browser window
  --profile         Path to Chrome user-data directory
  --retries         Retry count per number on error (default: 3)
  --delay-min       Min seconds between numbers (default: 8)
  --delay-max       Max seconds between numbers (default: 18)
  --fresh           Ignore existing results — re-check every number
  --debug           Enable verbose debug logging
```

---

## Output files

The script generates **3 output files** per run:

| File | Contents |
|---|---|
| `<input>_results.csv` | All numbers with their result |
| `<input>_found.csv` | Only numbers that were **found** (yes) |
| `<input>_not_found.csv` | Only numbers that were **not found** (no) |

### Results CSV format

```csv
phone,result
5551234567,yes
5559876543,no
2125551234,yes
5550001111,error
2025551234,no
```

### Found CSV

```csv
phone
5551234567
2125551234
```

### Not Found CSV

```csv
phone
5559876543
2025551234
```

### Result values

| Value     | Meaning |
|-----------|---------|
| `yes`     | DISH recognised the phone number (account found / verify code page) |
| `no`      | DISH did not recognise the number |
| `error`   | Site returned "Technical Difficulties" or similar |
| `unknown` | No recognisable text appeared within the timeout |
| *(blank)* | Number has not been processed yet (partial run) |

---

## Resume support

If the script is interrupted (Ctrl+C, crash, etc.), just run the **same command again** (without `--fresh`). The script reads the existing output file and skips numbers that already have a `yes` or `no` result. Numbers with `error` or `unknown` are automatically retried.

---

## Bot-detection countermeasures

The DISH site uses aggressive bot detection. This script uses several layers of countermeasures:

1. **DrissionPage (CDP, no webdriver)** — controls Chrome via the DevTools Protocol. There is NO chromedriver binary, so there is nothing to fingerprint.
2. **Takeover mode** — reuses your real Chrome browser with all your cookies, history, and extensions. Indistinguishable from a real human session.
3. **Human-like typing** — each keystroke has a random delay (60–220 ms) with occasional "thinking" pauses.
4. **Random mouse movements** — simulates human fidgeting between actions.
5. **Jittered timing** — every pause is randomised to avoid robotic cadence.
6. **Slow pacing** — 8–18 seconds between numbers by default.

### If detection still occurs

1. **Use `--takeover` mode** — this is the most impactful change.
2. **Increase delays** — `--delay-min 15 --delay-max 30` makes the script slower but stealthier.
3. **Run in visible mode** (avoid `--headless`).
4. **Manually browse the site first** — open Chrome (with `--remote-debugging-port=9222`), visit `my.dish.com`, browse around for a minute, then run the script.
5. **Wait and retry** — if you get "Technical Difficulties", wait 15–30 minutes before running again.

---

## Customising selectors

If DISH redesigns their page, open Chrome DevTools (F12), inspect the elements, and update the locator lists at the top of `dish_checker_dp.py`:

```python
PHONE_MODE_BUTTON_LOCATORS = [
    'xpath:/html/body/div[1]/div[2]/div[1]/div/div/div[2]/div[3]/button',
    'text:Phone',
]

PHONE_INPUT_LOCATORS = [
    'css:#phoneNumber',
    'css:input[type="tel"]',
    ...
]

SUBMIT_BUTTON_LOCATORS = [
    'xpath:/html/body/div[1]/div[2]/div[1]/div/div/div[2]/div[5]/button[2]',
    'text:Continue',
    ...
]
```

Similarly, update `LOCATED_PATTERNS` / `NOT_LOCATED_PATTERNS` if the success/failure text changes.

---

## Customising timing

All timing constants are at the top of `dish_checker_dp.py`:

```python
PAGE_LOAD_TIMEOUT    = 25       # Max wait for any element to appear
RESULT_WAIT_TIMEOUT  = 25       # Max wait for result after submit
BETWEEN_NUMBERS_MIN  = 8        # Min random pause between numbers
BETWEEN_NUMBERS_MAX  = 18       # Max random pause between numbers
TYPING_DELAY_MIN     = 0.06     # Min delay per keystroke
TYPING_DELAY_MAX     = 0.22     # Max delay per keystroke
```

Override between-numbers delay from the command line: `--delay-min` and `--delay-max`.

---

## License

Internal tool — use as needed.

---

---

# IVR Caller Backend (`dish_ivr_caller.py`)

Calls DISH TV's IVR at **1-800-531-5000**, navigates the voice menu with DTMF tones, enters phone numbers, records the spoken response, transcribes it with **OpenAI Whisper**, and classifies each number as found / not found.

No browser needed — works entirely over the phone network via Twilio.

---

## IVR Checker — Prerequisites

| Requirement | Notes |
|---|---|
| **Python 3.10+** | |
| **Twilio account** | Free trial available at https://www.twilio.com/try-twilio |
| **Twilio phone number** | ~$1.15/month for a US local number |
| **ffmpeg** | Required by Whisper for audio processing |

---

## IVR Checker — Setup

```bash
# 1. Install dependencies
pip install twilio openai-whisper pandas requests python-dotenv

# 2. Install ffmpeg (Windows)
choco install ffmpeg
# OR download from https://ffmpeg.org/download.html and add to PATH

# 3. Copy .env.example → .env and fill in your Twilio credentials
copy .env.example .env
# Then edit .env with your values
```

### Twilio setup

1. Create a free account at https://www.twilio.com/try-twilio
2. From the Console Dashboard, copy your **Account SID** and **Auth Token**
3. Buy a phone number: Console → Phone Numbers → Buy a Number (~$1.15/month)
4. Paste all three values into your `.env` file:

```env
TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_AUTH_TOKEN=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_PHONE_NUMBER=+12125551234
```

> **Note:** Twilio trial accounts can only call verified numbers. To call 800-531-5000, you may need to upgrade ($20 minimum top-up, which becomes call credit).

---

## IVR Checker — Discovery Mode

Before checking numbers, **map the IVR menu** by running discovery mode:

```bash
python dish_ivr_caller.py --discover
```

This calls the DISH IVR, records the full greeting (60 seconds), and transcribes it. Listen to the recording in the `recordings/` folder and note:
- Which key selects English
- Which key/menu leads to account lookup
- Whether you enter a phone number or account number
- Whether you need to press `#` after entering digits

Then update `default_ivr_flow.json` (or create a new JSON file) to match the actual IVR flow.

---

## IVR Checker — Usage

```bash
# Check numbers from a CSV
python dish_ivr_caller.py -i phones.csv

# Fresh run (ignore previous results)
python dish_ivr_caller.py -i phones.csv --fresh

# Custom IVR flow
python dish_ivr_caller.py -i phones.csv --ivr-flow my_flow.json

# Use OpenAI Whisper API (faster, requires OPENAI_API_KEY)
python dish_ivr_caller.py -i phones.csv --transcriber whisper-api

# Use a larger Whisper model for better accuracy
python dish_ivr_caller.py -i phones.csv --whisper-model small
```

### All IVR options

```
  -i, --input           Path to input CSV file
  -o, --output          Path for results CSV (default: <input>_results.csv)
  --discover            Discovery mode — call IVR and transcribe greeting
  --ivr-flow            Path to IVR navigation JSON file
  --transcriber         whisper-local (default) or whisper-api
  --whisper-model       tiny | base (default) | small | medium | large
  --recordings-dir      Directory for WAV files (default: recordings/)
  --delete-twilio-recordings  Delete recordings from Twilio after download
  --retries             Retries per number on error (default: 2)
  --delay-min           Min seconds between calls (default: 15)
  --delay-max           Max seconds between calls (default: 45)
  --fresh               Re-check every number
  --debug               Verbose logging
```

---

## IVR Flow Configuration

The IVR navigation is controlled by a JSON file with a list of steps:

```json
[
    {"action": "pause", "value": 12, "comment": "Wait for greeting"},
    {"action": "dtmf",  "value": "ww1", "comment": "Press 1 for English"},
    {"action": "pause", "value": 10, "comment": "Wait for menu"},
    {"action": "dtmf",  "value": "ww{phone}ww#", "comment": "Enter phone + #"},
    {"action": "pause", "value": 20, "comment": "Wait for response"}
]
```

| Action | Value | Description |
|--------|-------|-------------|
| `pause` | seconds (int) | Wait silently for N seconds |
| `dtmf` | digit string | Send DTMF tones. `w` = 0.5s pause, `{phone}` = the number being checked |

---

## IVR Output Files

Same format as the web scraper — **3 CSV files**:

| File | Contents |
|---|---|
| `<input>_results.csv` | All numbers with result + transcription |
| `<input>_found.csv` | Only found numbers |
| `<input>_not_found.csv` | Only not-found numbers |

The results CSV includes a `transcription` column with the IVR's spoken response for manual review.

---

## Cost Estimate

| Item | Cost |
|---|---|
| Twilio phone number | ~$1.15/month |
| Outbound call to 800 number | ~$0.014/min |
| Average call duration | ~1–2 min |
| **Per number checked** | **~$0.02–0.03** |
| **1,000 numbers** | **~$20–30** |
| Whisper local transcription | Free |
| Whisper API transcription | ~$0.006/min |

---

## Why Twilio Instead of Zoho/Zoom Dialer?

While Zoho Voice and Zoom Phone have calling APIs, they lack:
- Programmatic DTMF control mid-call
- Built-in call recording with API download
- Integration with speech-to-text pipelines

Twilio provides full programmatic control: make calls, send DTMF at precise moments, record, and download — all via a clean Python SDK. It's purpose-built for this kind of automation.
