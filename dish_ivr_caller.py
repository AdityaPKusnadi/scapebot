#!/usr/bin/env python3
"""
DISH IVR Phone-Number Checker — Automated Telephony Edition
============================================================
Calls DISH TV's IVR (1-800-531-5000), navigates the voice menu via DTMF
tones, enters phone numbers from a CSV, records the IVR's spoken
response, transcribes it with Whisper, then classifies each number as
found / not found.

Architecture (no webhook server needed):
  1. Twilio places an outbound call to the DISH IVR.
  2. Inline TwiML navigates the IVR with timed pauses + DTMF tones.
  3. The entire call is recorded (record=True on the call).
  4. After the call ends, the recording is downloaded.
  5. Whisper (local or API) transcribes the audio.
  6. The transcription is classified using keyword matching.
  7. Results are written to CSV (same format as the web-scraper version).

Prerequisites:
  - Twilio account  → https://www.twilio.com/try-twilio
      • Account SID + Auth Token  (from Console → Dashboard)
      • A purchased US phone number (~$1.15 /month)
  - Python 3.10+
  - ffmpeg installed  (required by Whisper)
      Windows:  choco install ffmpeg  OR  https://ffmpeg.org/download.html
      macOS:    brew install ffmpeg
      Linux:    apt install ffmpeg

Setup:
  pip install twilio openai-whisper pandas requests python-dotenv

  Copy .env.example → .env and fill in your Twilio credentials.

Usage:
  # Standard: check numbers from CSV
  python dish_ivr_caller.py -i phones.csv

  # Discovery mode: call the IVR without entering anything — shows
  # the full IVR greeting so you can map the menu tree.
  python dish_ivr_caller.py --discover

  # Use the OpenAI Whisper cloud API instead of the local model
  python dish_ivr_caller.py -i phones.csv --transcriber whisper-api

  # Custom IVR navigation flow
  python dish_ivr_caller.py -i phones.csv --ivr-flow custom_flow.json

  # Re-check all numbers (ignore previous results)
  python dish_ivr_caller.py -i phones.csv --fresh

Cost estimate:
  Twilio outbound call:  ~$0.014 /minute
  Average IVR call:      ~1–2 minutes  →  ~$0.02–0.03 per number
  Whisper local:         free (model is downloaded once, ~150 MB for 'base')
  Whisper API:           ~$0.006 /minute of audio
  1 000 numbers ≈ $20–30 in Twilio charges
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import pandas as pd
import requests

# ── Optional imports (graceful degradation) ──────────────────────────

try:
    from twilio.rest import Client as TwilioClient
    TWILIO_AVAILABLE = True
except ImportError:
    TWILIO_AVAILABLE = False

try:
    import whisper as whisper_lib
    WHISPER_LOCAL_AVAILABLE = True
except ImportError:
    WHISPER_LOCAL_AVAILABLE = False

try:
    from openai import OpenAI as OpenAIClient
    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # .env support is optional

# ═══════════════════════════════════════════════════════════════════════
#  CONFIGURATION
# ═══════════════════════════════════════════════════════════════════════

DISH_IVR_NUMBER = "+18005315000"

# ── Default IVR navigation flow ─────────────────────────────────────
# Each step: {"action": "pause"|"dtmf", "value": <seconds>|<digits>}
#
# Placeholder {phone} is replaced with the actual phone number.
# DTMF special characters:
#   w  = 0.5-second pause        #  = pound key
#   *  = star key                 0-9 = digit keys
#
# *** IMPORTANT ***  You must call the IVR manually once to map the
# menu tree, then edit this flow (or provide --ivr-flow JSON) to match.
# The defaults below are a reasonable starting guess:
#
#   1. Wait 12 s for "Welcome to DISH" greeting
#   2. Press 1 for English
#   3. Wait 10 s for the main menu / account-lookup prompt
#   4. Enter the phone number followed by #
#   5. Wait 20 s for the IVR to look up and respond
#
# Use --discover mode to hear the full IVR greeting and menu tree.

DEFAULT_IVR_FLOW: list[dict[str, Any]] = [
    {"action": "pause", "value": 12,
     "comment": "Wait for the welcome greeting to finish"},
    {"action": "dtmf",  "value": "ww1",
     "comment": "Press 1 for English (language selection)"},
    {"action": "pause", "value": 10,
     "comment": "Wait for main menu / account-lookup prompt"},
    {"action": "dtmf",  "value": "ww{phone}ww#",
     "comment": "Enter phone number + # to confirm"},
    {"action": "pause", "value": 20,
     "comment": "Wait for IVR to respond with account status"},
]

# Flow used in --discover mode: just listen for 60 seconds.
DISCOVER_FLOW: list[dict[str, Any]] = [
    {"action": "pause", "value": 60,
     "comment": "Listen to the full IVR greeting and menu tree"},
]

# ── Speech-transcription classification patterns ─────────────────────
# Substrings matched case-insensitively against the Whisper transcription.

FOUND_PATTERNS = [
    "found your account",
    "found an account",
    "account found",
    "welcome back",
    "verify your identity",
    "verification code",
    "verify code",
    "located your account",
    "located an account",
    "is this",
    "confirm your identity",
    "send a code",
    "we found",
    "account associated",
    "account number ending",
    "last four digits",
    "your account",
    "we see an account",
    "recognized",
]

NOT_FOUND_PATTERNS = [
    "couldn't find",
    "could not find",
    "not find",
    "not found",
    "no account",
    "unable to locate",
    "try again",
    "not associated",
    "doesn't match",
    "does not match",
    "don't recognize",
    "do not recognize",
    "not on file",
    "no results",
    "wasn't able",
    "was not able",
    "invalid",
    "not a valid",
    "re-enter",
    "reenter",
    "didn't match",
    "did not match",
    "not recognize",
]

# ── Timing ───────────────────────────────────────────────────────────
BETWEEN_CALLS_MIN = 15          # Min seconds between calls
BETWEEN_CALLS_MAX = 45          # Max seconds between calls
CALL_POLL_INTERVAL = 3          # Poll call status every N seconds
CALL_TIMEOUT = 180              # Max seconds to wait for call to complete
RECORDING_POLL_INTERVAL = 5     # Poll for recording every N seconds
RECORDING_POLL_TIMEOUT = 120    # Max seconds to wait for recording

# ═══════════════════════════════════════════════════════════════════════
#  LOGGING
# ═══════════════════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("dish_ivr")


# ═══════════════════════════════════════════════════════════════════════
#  HELPERS
# ═══════════════════════════════════════════════════════════════════════

def clean_phone(raw: str) -> str | None:
    """Strip to digits; return 10-digit US number or None."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", str(raw).strip())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return digits


def load_ivr_flow(path: str | None) -> list[dict[str, Any]]:
    """Load IVR flow from a JSON file, or return the default flow."""
    if path is None:
        return DEFAULT_IVR_FLOW
    with open(path, "r", encoding="utf-8") as f:
        flow = json.load(f)
    if not isinstance(flow, list):
        raise ValueError("IVR flow JSON must be a list of step objects.")
    for step in flow:
        if step.get("action") not in ("pause", "dtmf"):
            raise ValueError(
                f"Invalid action '{step.get('action')}' — must be 'pause' or 'dtmf'."
            )
    log.info("Loaded custom IVR flow with %d steps from %s", len(flow), path)
    return flow


# ═══════════════════════════════════════════════════════════════════════
#  TWIML BUILDER
# ═══════════════════════════════════════════════════════════════════════

def build_twiml(phone: str, ivr_flow: list[dict[str, Any]]) -> str:
    """
    Build TwiML XML for navigating the DISH IVR.

    The TwiML instructs Twilio to play a sequence of pauses and DTMF
    tones.  The full call is recorded separately via ``record=True``
    on ``client.calls.create()``, so we don't need a <Record> verb.
    """
    lines = ["<Response>"]
    for step in ivr_flow:
        if step["action"] == "pause":
            lines.append(f'  <Pause length="{step["value"]}"/>')
        elif step["action"] == "dtmf":
            digits = str(step["value"]).replace("{phone}", phone)
            lines.append(f'  <Play digits="{digits}"/>')
    # Small buffer before hanging up
    lines.append('  <Pause length="5"/>')
    lines.append("  <Hangup/>")
    lines.append("</Response>")
    twiml = "\n".join(lines)
    log.debug("TwiML:\n%s", twiml)
    return twiml


# ═══════════════════════════════════════════════════════════════════════
#  TWILIO CALL MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════

def get_twilio_client() -> TwilioClient:
    """Create a Twilio client from environment variables."""
    if not TWILIO_AVAILABLE:
        log.error(
            "twilio package not installed. Run:  pip install twilio"
        )
        sys.exit(1)
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
    token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    if not sid or not token:
        log.error(
            "TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be set.\n"
            "Copy .env.example → .env and fill in your credentials."
        )
        sys.exit(1)
    return TwilioClient(sid, token)


def get_twilio_from_number() -> str:
    """Get the Twilio phone number to call FROM."""
    num = os.environ.get("TWILIO_PHONE_NUMBER", "")
    if not num:
        log.error(
            "TWILIO_PHONE_NUMBER must be set (your purchased Twilio number)."
        )
        sys.exit(1)
    # Ensure E.164 format
    if not num.startswith("+"):
        num = "+1" + re.sub(r"\D", "", num)
    return num


def place_call(
    client: TwilioClient,
    from_number: str,
    twiml: str,
) -> str:
    """
    Place an outbound call to the DISH IVR with the given TwiML.
    Returns the Call SID.
    """
    call = client.calls.create(
        twiml=twiml,
        to=DISH_IVR_NUMBER,
        from_=from_number,
        record=True,                   # Record the full call
        recording_channels="dual",     # Separate channels for each party
        timeout=60,                    # Ring timeout (seconds)
    )
    log.info("Call created: SID=%s  Status=%s", call.sid, call.status)
    return call.sid


def wait_for_call_completion(
    client: TwilioClient,
    call_sid: str,
    timeout: int = CALL_TIMEOUT,
) -> str:
    """
    Poll until the call reaches a terminal state.
    Returns the final status: 'completed', 'failed', 'busy', 'no-answer', etc.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        call = client.calls(call_sid).fetch()
        status = call.status
        log.debug("Call %s → status: %s", call_sid[:12], status)
        if status in ("completed", "failed", "busy", "no-answer", "canceled"):
            log.info("Call %s finished: %s  (duration: %ss)", call_sid[:12], status, call.duration)
            return status
        time.sleep(CALL_POLL_INTERVAL)
    log.warning("Call %s did not complete within %ds — giving up.", call_sid[:12], timeout)
    # Try to hang up the call
    try:
        client.calls(call_sid).update(status="completed")
    except Exception:
        pass
    return "timeout"


def get_recording_url(
    client: TwilioClient,
    call_sid: str,
    timeout: int = RECORDING_POLL_TIMEOUT,
) -> tuple[str | None, str | None]:
    """
    Poll until a recording is available for the given call.
    Returns (recording_url, recording_sid) or (None, None).
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        recordings = client.recordings.list(call_sid=call_sid, limit=5)
        if recordings:
            rec = recordings[0]
            # Build download URL (.wav for best Whisper compatibility)
            url = f"https://api.twilio.com{rec.uri.replace('.json', '.wav')}"
            log.info(
                "Recording ready: SID=%s  Duration=%ss",
                rec.sid, rec.duration,
            )
            return url, rec.sid
        log.debug("No recording yet for %s — waiting…", call_sid[:12])
        time.sleep(RECORDING_POLL_INTERVAL)
    log.warning("No recording found for call %s within %ds.", call_sid[:12], timeout)
    return None, None


def download_recording(
    url: str,
    account_sid: str,
    auth_token: str,
    output_dir: str,
    filename: str,
) -> str | None:
    """Download a Twilio recording WAV file to disk."""
    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, filename)
    try:
        resp = requests.get(url, auth=(account_sid, auth_token), timeout=60)
        resp.raise_for_status()
        with open(output_path, "wb") as f:
            f.write(resp.content)
        size_kb = len(resp.content) / 1024
        log.info("Downloaded recording: %s  (%.1f KB)", output_path, size_kb)
        return output_path
    except Exception as exc:
        log.error("Failed to download recording: %s", exc)
        return None


def delete_recording(client: TwilioClient, recording_sid: str):
    """Delete a recording from Twilio (to save storage / privacy)."""
    try:
        client.recordings(recording_sid).delete()
        log.debug("Deleted recording %s from Twilio.", recording_sid)
    except Exception as exc:
        log.warning("Could not delete recording %s: %s", recording_sid, exc)


# ═══════════════════════════════════════════════════════════════════════
#  TRANSCRIPTION
# ═══════════════════════════════════════════════════════════════════════

_whisper_model = None  # Lazy-loaded singleton


def transcribe_whisper_local(audio_path: str, model_size: str = "base") -> str:
    """Transcribe audio using a local Whisper model."""
    global _whisper_model
    if not WHISPER_LOCAL_AVAILABLE:
        log.error("openai-whisper not installed. Run:  pip install openai-whisper")
        return ""
    if _whisper_model is None:
        log.info("Loading Whisper '%s' model (first time may download ~150 MB)…", model_size)
        _whisper_model = whisper_lib.load_model(model_size)
    result = _whisper_model.transcribe(audio_path, language="en")
    text = result.get("text", "").strip()
    log.info("Transcription (local): %s", text[:200])
    return text


def transcribe_whisper_api(audio_path: str) -> str:
    """Transcribe audio using the OpenAI Whisper cloud API."""
    if not OPENAI_AVAILABLE:
        log.error("openai package not installed. Run:  pip install openai")
        return ""
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        log.error("OPENAI_API_KEY must be set for whisper-api transcription.")
        return ""
    client = OpenAIClient(api_key=api_key)
    with open(audio_path, "rb") as f:
        transcript = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            language="en",
        )
    text = transcript.text.strip()
    log.info("Transcription (API): %s", text[:200])
    return text


def transcribe(audio_path: str, method: str = "whisper-local", **kwargs) -> str:
    """
    Transcribe an audio file using the specified method.

    Methods:
      'whisper-local'  — Local OpenAI Whisper model (free, requires ffmpeg)
      'whisper-api'    — OpenAI Whisper cloud API (paid, fast)
    """
    if method == "whisper-local":
        return transcribe_whisper_local(audio_path, model_size=kwargs.get("model_size", "base"))
    elif method == "whisper-api":
        return transcribe_whisper_api(audio_path)
    else:
        log.error("Unknown transcription method: %s", method)
        return ""


# ═══════════════════════════════════════════════════════════════════════
#  CLASSIFICATION
# ═══════════════════════════════════════════════════════════════════════

def classify_transcription(text: str) -> str:
    """
    Classify a transcription as 'yes' (account found), 'no' (not found),
    or 'unknown' based on keyword matching.
    """
    if not text:
        return "unknown"
    text_lower = text.lower()
    for pattern in FOUND_PATTERNS:
        if pattern in text_lower:
            log.debug("Matched FOUND pattern: '%s'", pattern)
            return "yes"
    for pattern in NOT_FOUND_PATTERNS:
        if pattern in text_lower:
            log.debug("Matched NOT_FOUND pattern: '%s'", pattern)
            return "no"
    return "unknown"


# ═══════════════════════════════════════════════════════════════════════
#  CORE WORKFLOW
# ═══════════════════════════════════════════════════════════════════════

def check_number_via_ivr(
    client: TwilioClient,
    from_number: str,
    phone: str,
    ivr_flow: list[dict[str, Any]],
    transcription_method: str = "whisper-local",
    recordings_dir: str = "recordings",
    keep_recordings: bool = True,
    whisper_model: str = "base",
) -> dict[str, str]:
    """
    Call the DISH IVR, enter *phone*, record + transcribe the response.

    Returns a dict:
      {
        "phone": "5551234567",
        "result": "yes" | "no" | "error" | "unknown",
        "transcription": "We found your account...",
        "call_sid": "CA...",
        "recording_path": "recordings/5551234567.wav",
      }
    """
    result = {
        "phone": phone,
        "result": "error",
        "transcription": "",
        "call_sid": "",
        "recording_path": "",
    }

    # 1. Build TwiML and place the call
    twiml = build_twiml(phone, ivr_flow)
    try:
        call_sid = place_call(client, from_number, twiml)
    except Exception as exc:
        log.error("Failed to create call for %s: %s", phone, exc)
        return result
    result["call_sid"] = call_sid

    # 2. Wait for call to complete
    status = wait_for_call_completion(client, call_sid)
    if status != "completed":
        log.warning("Call for %s ended with status: %s", phone, status)
        result["result"] = "error"
        return result

    # 3. Get the recording
    rec_url, rec_sid = get_recording_url(client, call_sid)
    if not rec_url:
        log.warning("No recording available for %s", phone)
        result["result"] = "error"
        return result

    # 4. Download the recording
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
    token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    audio_path = download_recording(
        rec_url, sid, token,
        output_dir=recordings_dir,
        filename=f"{phone}.wav",
    )
    if not audio_path:
        result["result"] = "error"
        return result
    result["recording_path"] = audio_path

    # 5. Transcribe the recording
    text = transcribe(audio_path, method=transcription_method, model_size=whisper_model)
    result["transcription"] = text

    # 6. Classify
    verdict = classify_transcription(text)
    result["result"] = verdict
    log.info("Phone %s → %s", phone, verdict)

    # 7. Optionally clean up the recording from Twilio (keep local copy)
    if rec_sid and not keep_recordings:
        delete_recording(client, rec_sid)

    return result


def discover_ivr(
    client: TwilioClient,
    from_number: str,
    transcription_method: str = "whisper-local",
    recordings_dir: str = "recordings",
    whisper_model: str = "base",
):
    """
    Discovery mode: call the IVR without entering anything.
    Records and transcribes the full greeting so you can map the menu tree.
    """
    log.info("═══ DISCOVERY MODE ═══")
    log.info("Calling DISH IVR at %s to record the greeting…", DISH_IVR_NUMBER)

    twiml = build_twiml("0000000000", DISCOVER_FLOW)  # phone not used
    try:
        call_sid = place_call(client, from_number, twiml)
    except Exception as exc:
        log.error("Failed to place discovery call: %s", exc)
        return

    status = wait_for_call_completion(client, call_sid, timeout=120)
    if status != "completed":
        log.warning("Discovery call ended with status: %s", status)
        return

    rec_url, rec_sid = get_recording_url(client, call_sid)
    if not rec_url:
        log.warning("No recording from discovery call.")
        return

    sid = os.environ.get("TWILIO_ACCOUNT_SID", "")
    token = os.environ.get("TWILIO_AUTH_TOKEN", "")
    audio_path = download_recording(
        rec_url, sid, token,
        output_dir=recordings_dir,
        filename="discovery_ivr.wav",
    )
    if not audio_path:
        return

    text = transcribe(audio_path, method=transcription_method, model_size=whisper_model)
    print("\n" + "=" * 70)
    print("  IVR GREETING TRANSCRIPTION")
    print("=" * 70)
    print(text)
    print("=" * 70)
    print(f"\n  Recording saved to: {audio_path}")
    print(f"  Listen to it and update the IVR flow in your config JSON.")
    print(f"  Then run:  python dish_ivr_caller.py -i phones.csv --ivr-flow flow.json\n")


# ═══════════════════════════════════════════════════════════════════════
#  RESUME / RESULTS
# ═══════════════════════════════════════════════════════════════════════

def load_existing_results(output_path: str) -> dict[str, dict]:
    """Load previous results, skipping error/unknown (they get retried)."""
    if not os.path.isfile(output_path):
        return {}
    try:
        df = pd.read_csv(output_path, dtype=str)
    except Exception:
        return {}
    if "phone" not in df.columns or "result" not in df.columns:
        return {}
    existing = {}
    for _, row in df.iterrows():
        if row["result"] in ("yes", "no"):
            existing[row["phone"]] = {
                "result": row["result"],
                "transcription": row.get("transcription", ""),
            }
    return existing


def write_results(
    path: str,
    ordered_phones: list[str],
    results: dict[str, dict],
):
    """
    Write results to THREE CSV files (same convention as web scraper):
      1. <base>_results.csv   — all numbers with result + transcription
      2. <base>_found.csv     — only 'yes' numbers
      3. <base>_not_found.csv — only 'no' numbers
    """
    rows = []
    for p in ordered_phones:
        info = results.get(p, {})
        rows.append({
            "phone": p,
            "result": info.get("result", ""),
            "transcription": info.get("transcription", ""),
        })
    pd.DataFrame(rows).to_csv(path, index=False)

    base, ext = os.path.splitext(path)
    if base.endswith("_results"):
        base = base[: -len("_results")]
    ext = ext or ".csv"

    found_path = f"{base}_found{ext}"
    not_found_path = f"{base}_not_found{ext}"

    found = [{"phone": p} for p in ordered_phones if results.get(p, {}).get("result") == "yes"]
    not_found = [{"phone": p} for p in ordered_phones if results.get(p, {}).get("result") == "no"]

    pd.DataFrame(found).to_csv(found_path, index=False)
    pd.DataFrame(not_found).to_csv(not_found_path, index=False)

    log.info(
        "Written %d found → %s  |  %d not found → %s",
        len(found), found_path, len(not_found), not_found_path,
    )


# ═══════════════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════════════

def main():
    ap = argparse.ArgumentParser(
        description=(
            "Check phone numbers against DISH by calling their IVR "
            "(1-800-531-5000), navigating via DTMF, and transcribing "
            "the response with Whisper."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python dish_ivr_caller.py -i phones.csv\n"
            "  python dish_ivr_caller.py -i phones.csv --fresh\n"
            "  python dish_ivr_caller.py --discover\n"
            "  python dish_ivr_caller.py -i phones.csv --transcriber whisper-api\n"
            "  python dish_ivr_caller.py -i phones.csv --ivr-flow custom.json\n"
        ),
    )
    ap.add_argument("-i", "--input", default=None, help="Input CSV with phone numbers.")
    ap.add_argument("-o", "--output", default=None, help="Output CSV path (default: <input>_results.csv).")
    ap.add_argument(
        "--discover", action="store_true",
        help="Discovery mode: call IVR, record greeting, transcribe. Use to map the IVR menu.",
    )
    ap.add_argument(
        "--ivr-flow", default=None,
        help="Path to a JSON file defining the IVR navigation steps.",
    )
    ap.add_argument(
        "--transcriber", default="whisper-local",
        choices=["whisper-local", "whisper-api"],
        help="Transcription method (default: whisper-local).",
    )
    ap.add_argument(
        "--whisper-model", default="base",
        choices=["tiny", "base", "small", "medium", "large"],
        help="Whisper model size for local transcription (default: base).",
    )
    ap.add_argument("--recordings-dir", default="recordings", help="Directory for WAV files.")
    ap.add_argument(
        "--keep-recordings", action="store_true", default=True,
        help="Keep recordings on Twilio after download (default: True).",
    )
    ap.add_argument(
        "--delete-twilio-recordings", action="store_true",
        help="Delete recordings from Twilio after downloading (saves storage).",
    )
    ap.add_argument("--retries", type=int, default=2, help="Retries per number on error (default: 2).")
    ap.add_argument("--delay-min", type=float, default=BETWEEN_CALLS_MIN)
    ap.add_argument("--delay-max", type=float, default=BETWEEN_CALLS_MAX)
    ap.add_argument(
        "--fresh", action="store_true",
        help="Ignore existing results — re-check every number.",
    )
    ap.add_argument("--debug", action="store_true", help="Verbose debug logging.")
    args = ap.parse_args()

    if args.debug:
        log.setLevel(logging.DEBUG)

    # ── Validate ─────────────────────────────────────────────────
    if not args.discover and not args.input:
        ap.error("Either -i/--input or --discover is required.")

    # ── Connect to Twilio ────────────────────────────────────────
    client = get_twilio_client()
    from_number = get_twilio_from_number()
    log.info("Twilio client ready.  From number: %s", from_number)

    # ── Discovery mode ───────────────────────────────────────────
    if args.discover:
        discover_ivr(
            client, from_number,
            transcription_method=args.transcriber,
            recordings_dir=args.recordings_dir,
            whisper_model=args.whisper_model,
        )
        return

    # ── Load IVR flow ────────────────────────────────────────────
    ivr_flow = load_ivr_flow(args.ivr_flow)

    # ── Determine output path ────────────────────────────────────
    if args.output is None:
        base, ext = os.path.splitext(args.input)
        args.output = f"{base}_results{ext or '.csv'}"

    # ── Read & clean input ───────────────────────────────────────
    try:
        df_in = pd.read_csv(args.input, header=None, dtype=str)
    except Exception as exc:
        log.error("Failed to read input CSV: %s", exc)
        sys.exit(1)

    raw_numbers = df_in.values.flatten().tolist()
    phone_list = [p for raw in raw_numbers if (p := clean_phone(raw))]
    log.info("Valid phone numbers: %d / %d raw entries", len(phone_list), len(raw_numbers))

    if not phone_list:
        log.error("No valid phone numbers found in %s", args.input)
        sys.exit(1)

    # ── Resume support ───────────────────────────────────────────
    if args.fresh:
        existing: dict[str, dict] = {}
        log.info("--fresh flag set — ignoring previous results.")
    else:
        existing = load_existing_results(args.output)

    remaining = [p for p in phone_list if p not in existing]
    if existing:
        log.info("Resuming — %d done, %d remaining.", len(existing), len(remaining))

    if not remaining:
        log.info("All numbers already processed. Use --fresh to re-check.")
        return

    # ── Process numbers ──────────────────────────────────────────
    results: dict[str, dict] = {
        k: v for k, v in existing.items()
    }
    keep = not args.delete_twilio_recordings

    try:
        for idx, phone in enumerate(remaining, start=1):
            log.info("═══ %d / %d  (%s) ═══", idx, len(remaining), phone)

            best_result = None
            for attempt in range(1, args.retries + 1):
                if attempt > 1:
                    log.info("Retry %d/%d for %s", attempt, args.retries, phone)

                res = check_number_via_ivr(
                    client=client,
                    from_number=from_number,
                    phone=phone,
                    ivr_flow=ivr_flow,
                    transcription_method=args.transcriber,
                    recordings_dir=args.recordings_dir,
                    keep_recordings=keep,
                    whisper_model=args.whisper_model,
                )
                best_result = res

                if res["result"] in ("yes", "no"):
                    break  # Got a definitive answer
                if res["result"] == "error" and attempt < args.retries:
                    pause = random.uniform(20, 40)
                    log.info("Pausing %.0fs before retry…", pause)
                    time.sleep(pause)
                    continue
                if res["result"] == "unknown" and attempt < args.retries:
                    log.info("Got 'unknown' — retrying to get a clearer response.")
                    time.sleep(random.uniform(10, 20))
                    continue

            results[phone] = {
                "result": best_result["result"],
                "transcription": best_result["transcription"],
            }
            log.info(
                "Phone %s → %s  |  Transcription: %s",
                phone, best_result["result"], best_result["transcription"][:120],
            )

            # Save after each number (resume-safe)
            write_results(args.output, phone_list, results)

            # Random delay between calls
            if idx < len(remaining):
                pause = random.uniform(args.delay_min, args.delay_max)
                log.info("Pausing %.1fs before next call…", pause)
                time.sleep(pause)

    except KeyboardInterrupt:
        log.warning("Interrupted — saving progress.")
    finally:
        write_results(args.output, phone_list, results)

    # ── Summary ──────────────────────────────────────────────────
    total = len(phone_list)
    found = sum(1 for v in results.values() if v.get("result") == "yes")
    not_found = sum(1 for v in results.values() if v.get("result") == "no")
    errors = sum(1 for v in results.values() if v.get("result") in ("error", "unknown", ""))
    log.info(
        "═══ DONE ═══  Total: %d  |  Found: %d  |  Not Found: %d  |  Errors: %d",
        total, found, not_found, errors,
    )
    base_no_ext = os.path.splitext(args.output)[0]
    if base_no_ext.endswith("_results"):
        base_no_ext = base_no_ext[: -len("_results")]
    log.info(
        "Files → %s  |  %s_found.csv  |  %s_not_found.csv",
        args.output, base_no_ext, base_no_ext,
    )


if __name__ == "__main__":
    main()
