#!/usr/bin/env python3
"""
DISH Phone-Number Checker — DrissionPage (Stealth Edition)
==========================================================
Uses DrissionPage to control Chrome via CDP — NO webdriver at all.

KEY ANTI-DETECTION STRATEGY:
Instead of launching a fresh Chrome (which has a clean fingerprint that
sites flag instantly), this script can **take over your existing Chrome
browser** that you already use day-to-day.  Your real cookies, history,
extensions, and fingerprint carry over — making the session
indistinguishable from a human.

Two modes:
  1. --takeover   (RECOMMENDED)  Connect to an already-running Chrome.
     You must start Chrome with remote debugging first:
       chrome.exe --remote-debugging-port=9222
     Then run:  python dish_checker_dp.py -i phones.csv --takeover

  2. Normal mode  Launch a new Chrome with optional --profile.

Install:  pip install DrissionPage pandas
"""

import argparse
import logging
import os
import random
import re
import sys
import time

import pandas as pd

from DrissionPage import ChromiumPage, ChromiumOptions
from DrissionPage.errors import ElementNotFoundError

# ═══════════════════════════════════════════════════════════════════════
#  CONFIGURATION — edit this section if the page layout changes
# ═══════════════════════════════════════════════════════════════════════

TARGET_URL = "https://my.dish.com/identify?flow=FOI"

# ── Remote-debugging port for --takeover mode ────────────────────────
# Must match the port you used when launching Chrome manually.
REMOTE_DEBUG_PORT = 9222

# ── Element locators for DrissionPage ────────────────────────────────
# DrissionPage locator syntax:
#   'xpath:/...'              — raw XPath
#   'css:selector'            — raw CSS selector
#   'text:visible text'       — match by visible text (partial)
#   '@attribute=value'        — match by attribute

# Step 1: Click "Phone" mode button to switch identification method.
PHONE_MODE_BUTTON_LOCATORS = [
    # Exact XPath from the live page (Feb 2026)
    'xpath:/html/body/div[1]/div[2]/div[1]/div/div/div[2]/div[3]/button',
    # Fallback locators
    'text:Phone',
    'text:Mobile',
]

# Step 2: Phone number input field (appears after clicking Phone mode).
PHONE_INPUT_LOCATORS = [
    # The actual element ID on the page
    'css:#phoneNumber',
    # Exact XPath from the live page (Feb 2026)
    'xpath:/html/body/div[1]/div[2]/div[1]/div/div/div[2]/div[2]/div[1]/div/input',
    # Fallback locators
    'css:input[type="tel"]',
    'css:input[name="phoneNumber"]',
    'css:input[name="phone"]',
    'css:input[id*="phone"]',
    'css:input[placeholder*="phone" i]',
    'css:input[aria-label*="phone" i]',
]

# Step 3: "Continue" / submit button.
SUBMIT_BUTTON_LOCATORS = [
    # Exact XPath from the live page (Feb 2026)
    'xpath:/html/body/div[1]/div[2]/div[1]/div/div/div[2]/div[5]/button[2]',
    # Fallback locators
    'css:button[type="submit"]',
    'text:Continue',
    'text:Submit',
    'text:Next',
]

# ── Outcome detection (case-insensitive substrings in page body) ─────
LOCATED_PATTERNS = [
    "we found your account",
    "account found",
    "welcome back",
    "verify your identity",
    "verify code",              # <-- appears on the code-entry page = account found
    "we located",
    "account located",
    "select a verification",
    "confirm your identity",
    "verification method",
    "send a code",
]

# Heading element that tells us which mode the page is currently in.
# Same XPath, different text:
#   "Knock knock. Who's there?"  = default mode (need to click Phone button)
#   "What's your number?"        = Phone mode (ready to enter number)
PAGE_HEADING_XPATH    = 'xpath:/html/body/div[1]/div[2]/div[1]/div/div/div[2]/div[1]/h1'
HEADING_PHONE_MODE    = "what's your number"    # ← means we're in Phone mode
HEADING_DEFAULT_MODE  = "knock knock"           # ← means we need to click Phone

NOT_LOCATED_PATTERNS = [
    "we couldn't find",
    "couldn't find",
    "not found",
    "no account",
    "unable to locate",
    "we couldn't locate",
    "try again",
    "not associated",
    "doesn't match",
    "don't recognize",
    "didn't match",
    "enter a valid",
    "not on file",
    "no results",
]

ERROR_PATTERNS = [
    "technical difficulties",
    "something went wrong",
    "service unavailable",
    "please try again later",
    "unexpected error",
]

# ── Timing (seconds) — deliberately slow to mimic lazy human ────────
PAGE_LOAD_TIMEOUT    = 25       # Max wait for any element to appear
RESULT_WAIT_TIMEOUT  = 25       # Max wait for result after submit
BETWEEN_NUMBERS_MIN  = 8        # Min random pause between numbers (raised!)
BETWEEN_NUMBERS_MAX  = 18       # Max random pause between numbers (raised!)
TYPING_DELAY_MIN     = 0.06     # Min delay per keystroke
TYPING_DELAY_MAX     = 0.22     # Max delay per keystroke (slower = more human)
PRE_SUBMIT_PAUSE     = (1.5, 4.0)   # Pause before clicking submit
POST_SUBMIT_PAUSE    = (2.5, 5.0)   # Pause after clicking submit
FRESH_PAGE_PAUSE     = (2.0, 5.0)   # Pause after navigating to fresh page
RETRY_PAUSE          = (15, 30)      # Long pause before retrying on error

# ═══════════════════════════════════════════════════════════════════════
#  END CONFIGURATION
# ═══════════════════════════════════════════════════════════════════════

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("dish_dp")


# ─── Helpers ────────────────────────────────────────────────────────

def clean_phone(raw: str) -> str | None:
    """Strip to digits; return 10-digit number or None."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", str(raw).strip())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return digits


def human_type(element, text: str):
    """
    Type text character by character with random pauses.
    Occasionally adds a longer "thinking" pause to simulate a real person
    looking at the keyboard or screen.
    """
    for i, ch in enumerate(text):
        element.input(ch, clear=False)
        # Every 3-4 chars, add a slightly longer pause (like a human
        # pausing to look at what they typed).
        if random.random() < 0.25:
            time.sleep(random.uniform(0.2, 0.5))
        else:
            time.sleep(random.uniform(TYPING_DELAY_MIN, TYPING_DELAY_MAX))


def random_pause(bounds: tuple):
    """Sleep for a random duration within *bounds* (min, max)."""
    time.sleep(random.uniform(*bounds))


def jittered_sleep(base: float, jitter: float = 0.5):
    """Sleep for *base* ± *jitter* seconds."""
    time.sleep(base + random.uniform(-jitter, jitter))


def random_mouse_movement(page):
    """
    Execute a small random mouse move via JS to simulate human fidgeting.
    Some bot detectors track mouse movement patterns.
    """
    try:
        x = random.randint(100, 800)
        y = random.randint(100, 600)
        page.run_js(f"""
            document.dispatchEvent(new MouseEvent('mousemove', {{
                clientX: {x}, clientY: {y}, bubbles: true
            }}));
        """)
    except Exception:
        pass  # Non-critical — skip silently


def random_scroll(page):
    """Small random scroll up or down to look human."""
    try:
        delta = random.choice([-120, -80, 80, 120, 200])
        page.run_js(f"window.scrollBy(0, {delta});")
    except Exception:
        pass


def wait_for_page_ready(page, timeout: float = PAGE_LOAD_TIMEOUT):
    """
    Wait until the page is fully loaded (not just the DOM, but also
    dynamic JS content).  Checks document.readyState and waits for
    the main content container to appear.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            state = page.run_js("return document.readyState")
            if state == "complete":
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False


def get_page_heading(page) -> str:
    """
    Read the h1 heading text to determine which mode the page is in.
    Returns the heading text in lowercase, or empty string if not found.
    """
    try:
        el = page.ele(PAGE_HEADING_XPATH, timeout=3)
        if el and el.text:
            txt = el.text.strip().lower()
            log.debug("Page heading: '%s'", txt)
            return txt
    except (ElementNotFoundError, Exception):
        pass
    return ""


def is_phone_mode(page) -> bool:
    """
    The DEFINITIVE check for Phone mode:
    Look for the #phoneNumber input element on the page.
    If it exists, we are in Phone mode — regardless of what the heading says.
    """
    try:
        el = page.ele('css:#phoneNumber', timeout=1)
        if el:
            log.debug("Found #phoneNumber input → Phone mode confirmed.")
            return True
    except (ElementNotFoundError, Exception):
        pass
    # Fallback: also try the XPath
    try:
        el = page.ele(PHONE_INPUT_LOCATORS[0], timeout=1)
        if el:
            log.debug("Found phone input via XPath → Phone mode confirmed.")
            return True
    except (ElementNotFoundError, Exception):
        pass
    return False


def ensure_phone_mode(page, max_attempts: int = 5) -> bool:
    """
    Make sure we are in Phone mode by checking for the #phoneNumber input.

    Logic:
      1. Check if #phoneNumber input exists → already in Phone mode.
      2. If not, click the Phone button, wait, then re-check.
      3. Repeat up to max_attempts times using multiple click strategies.

    Returns True if we end up in Phone mode, False otherwise.
    """
    for attempt in range(1, max_attempts + 1):
        # Check if already in Phone mode
        if is_phone_mode(page):
            log.info("In Phone mode (#phoneNumber found). Attempt %d.", attempt)
            return True

        log.info(
            "#phoneNumber not found — clicking Phone button (attempt %d/%d).",
            attempt, max_attempts,
        )

        # Strategy 1: Click via DrissionPage locator
        try:
            phone_btn = find_element(page, PHONE_MODE_BUTTON_LOCATORS, timeout=8)
            random_mouse_movement(page)
            jittered_sleep(0.3, 0.2)
            phone_btn.click()
            log.debug("Clicked Phone mode button via locator.")
        except (ElementNotFoundError, Exception) as exc:
            log.warning("Could not find/click Phone button via locator: %s", exc)

        time.sleep(random.uniform(1.5, 3.0))

        if is_phone_mode(page):
            log.info("Phone mode confirmed after locator click.")
            return True

        # Strategy 2: JS click on the exact XPath element
        log.debug("Trying JS click on exact XPath…")
        try:
            page.run_js(
                """var el = document.evaluate(
                    '/html/body/div[1]/div[2]/div[1]/div/div/div[2]/div[3]/button',
                    document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null
                ).singleNodeValue;
                if (el) el.click();"""
            )
        except Exception:
            pass
        time.sleep(random.uniform(1.5, 2.5))

        if is_phone_mode(page):
            log.info("Phone mode confirmed after JS XPath click.")
            return True

        # Strategy 3: JS click matching button text
        log.debug("Trying JS click by button text…")
        try:
            page.run_js(
                """var btns = document.querySelectorAll('button');
                for (var b of btns) {
                    var t = b.textContent.toLowerCase();
                    if (t.includes('phone') || t.includes('mobile')) {
                        b.click(); break;
                    }
                }"""
            )
        except Exception:
            pass
        time.sleep(random.uniform(1.5, 2.5))

        if is_phone_mode(page):
            log.info("Phone mode confirmed after JS text click.")
            return True

        log.warning(
            "Still not in Phone mode after attempt %d.", attempt
        )
        time.sleep(random.uniform(0.5, 1.0))

    log.error("Failed to switch to Phone mode after %d attempts.", max_attempts)
    return False


def find_element(page, locators: list, timeout: float = PAGE_LOAD_TIMEOUT):
    """
    Try each DrissionPage locator until one finds a visible element.
    Raises ElementNotFoundError if nothing matches within timeout.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for loc in locators:
            try:
                el = page.ele(loc, timeout=1)
                if el:
                    log.debug("Matched locator: %s", loc)
                    return el
            except (ElementNotFoundError, Exception):
                continue
        time.sleep(0.5)
    raise ElementNotFoundError(f"None of the locators matched: {locators}")


def classify_page(page, timeout: float = RESULT_WAIT_TIMEOUT) -> str:
    """
    Wait up to *timeout* seconds for the page text to contain a
    recognisable outcome.  Returns 'yes', 'no', 'error', or 'unknown'.

    Detection priority:
      1. Check for the "Verify code" element (definitive yes).
      2. Check for error patterns (Technical Difficulties).
      3. Check body text for located / not-located patterns.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        # ── Priority 1: Check for Verify-code element ────────────
        # If /html/body/div[1]/div[2]/div[1]/div[2] exists and
        # contains "Verify code", the account was found → yes.
        try:
            verify_el = page.ele('xpath:/html/body/div[1]/div[2]/div[1]/div[2]', timeout=0.5)
            if verify_el:
                el_text = verify_el.text.lower() if verify_el.text else ""
                if "verify code" in el_text:
                    log.debug("Found 'Verify code' element → yes")
                    return "yes"
        except (ElementNotFoundError, Exception):
            pass

        # ── Priority 2: Check body text ──────────────────────────
        try:
            body = page.html.lower()
        except Exception:
            time.sleep(1)
            continue

        # Check error first (Technical Difficulties)
        for pat in ERROR_PATTERNS:
            if pat in body:
                return "error"
        for pat in LOCATED_PATTERNS:
            if pat in body:
                return "yes"
        for pat in NOT_LOCATED_PATTERNS:
            if pat in body:
                return "no"
        time.sleep(0.5)

    log.warning("Could not classify page within %ds.", timeout)
    return "unknown"


# ─── Browser factory ────────────────────────────────────────────────

def make_browser(
    headless: bool = False,
    profile_dir: str | None = None,
    takeover: bool = False,
) -> ChromiumPage:
    """
    Launch or connect to Chrome.

    Parameters
    ----------
    headless : bool
        Run headless.  Less stealthy — use only for known-good sites.
    profile_dir : str | None
        Chrome user-data directory for persistent cookies/fingerprint.
    takeover : bool
        If True, connect to an already-running Chrome that was started
        with  --remote-debugging-port=9222.  This is the MOST stealthy
        option because the browser is your real daily-driver Chrome.
    """
    co = ChromiumOptions()

    if takeover:
        # Connect to existing Chrome — do NOT launch a new one.
        co.set_local_port(REMOTE_DEBUG_PORT)
        log.info(
            "Connecting to existing Chrome on port %d…", REMOTE_DEBUG_PORT
        )
    else:
        # Launch a new browser with stealth settings.
        if headless:
            co.headless(True)

        co.set_argument("--window-size", "1280,900")
        co.set_argument("--no-first-run")
        co.set_argument("--no-default-browser-check")
        co.set_argument("--disable-popup-blocking")
        co.set_argument("--disable-gpu")
        co.set_argument("--log-level", "3")
        # Disable automation-related flags
        co.set_argument("--disable-blink-features", "AutomationControlled")

        if profile_dir:
            co.set_user_data_path(profile_dir)

    page = ChromiumPage(co)
    log.info("Browser connected. URL: %s", page.url)
    return page


# ─── Core workflow ──────────────────────────────────────────────────

def check_number(page, phone: str, retries: int = 2, takeover: bool = False) -> str:
    """
    Navigate to the DISH identify page, enter *phone*, and return
    'yes', 'no', 'error', or 'unknown'.
    """
    for attempt in range(1, retries + 1):
        try:
            log.info("Checking %s  (attempt %d/%d)", phone, attempt, retries)

            # ── Navigate ─────────────────────────────────────────
            # Use a fresh page load every time to avoid stale state.
            page.get(TARGET_URL)
            random_pause(FRESH_PAGE_PAUSE)
            wait_for_page_ready(page)

            # Sprinkle some human-like mouse movement after page load
            random_mouse_movement(page)
            jittered_sleep(0.5, 0.3)
            random_mouse_movement(page)

            # ── Step 1: Ensure we're in Phone mode ──────────────
            # Read the h1 heading to know which mode we're in:
            #   "Knock knock. Who's there?" = default → click Phone button
            #   "What's your number?"        = Phone mode → proceed
            if not ensure_phone_mode(page):
                log.warning("Failed to switch to Phone mode on attempt %d.", attempt)
                if attempt < retries:
                    random_pause(RETRY_PAUSE)
                    continue
                return "error"

            time.sleep(random.uniform(0.5, 1.2))

            # ── Step 2: Enter the phone number ───────────────────
            log.debug("Looking for phone input field…")
            random_mouse_movement(page)

            inp = find_element(page, PHONE_INPUT_LOCATORS)
            inp.click()
            time.sleep(random.uniform(0.3, 0.8))

            # Clear the field
            inp.clear()
            time.sleep(random.uniform(0.2, 0.5))

            # Type with human cadence
            human_type(inp, phone)

            # Small pause like a human reviewing what they typed
            jittered_sleep(0.8, 0.4)
            random_mouse_movement(page)

            random_pause(PRE_SUBMIT_PAUSE)

            # ── Step 3: Click "Continue" button ──────────────────
            log.debug("Looking for Continue/Submit button…")
            btn = find_element(page, SUBMIT_BUTTON_LOCATORS)

            random_mouse_movement(page)
            jittered_sleep(0.3, 0.2)

            btn.click()
            log.debug("Clicked Continue.")

            random_pause(POST_SUBMIT_PAUSE)

            # ── Step 4: Read the result ──────────────────────────
            result = classify_page(page)

            if result == "error" and attempt < retries:
                log.warning(
                    "Got 'Technical Difficulties' — pausing %d–%ds before retry.",
                    RETRY_PAUSE[0], RETRY_PAUSE[1],
                )
                random_pause(RETRY_PAUSE)
                continue

            return result

        except ElementNotFoundError as exc:
            log.warning("Element not found on attempt %d: %s", attempt, exc)
            if attempt < retries:
                random_pause(RETRY_PAUSE)
                continue
            return "error"
        except Exception as exc:
            log.warning("Error on attempt %d: %s", attempt, exc)
            if attempt < retries:
                random_pause(RETRY_PAUSE)
                continue
            return "error"

    return "error"


# ─── Resume support ─────────────────────────────────────────────────

def load_existing_results(output_path: str) -> dict:
    """Load previous results, skipping error/unknown so they get retried."""
    if not os.path.isfile(output_path):
        return {}
    try:
        df = pd.read_csv(output_path, dtype=str)
    except Exception:
        return {}
    if "phone" not in df.columns or "result" not in df.columns:
        return {}
    # Only keep definitive yes/no — let error/unknown be re-checked
    return {
        k: v
        for k, v in zip(df["phone"], df["result"])
        if v in ("yes", "no")
    }


# ─── Entry point ────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(
        description=(
            "Check phone numbers against DISH (DrissionPage backend). "
            "Use --takeover for maximum stealth."
        )
    )
    ap.add_argument("-i", "--input", required=True, help="Input CSV path.")
    ap.add_argument("-o", "--output", default=None, help="Output CSV path.")
    ap.add_argument(
        "--takeover",
        action="store_true",
        help=(
            "Connect to an already-running Chrome (started with "
            "--remote-debugging-port=9222).  MOST stealthy option."
        ),
    )
    ap.add_argument("--headless", action="store_true", help="Headless mode.")
    ap.add_argument("--profile", default=None, help="Chrome user-data directory.")
    ap.add_argument("--retries", type=int, default=3, help="Retries per number (default: 3).")
    ap.add_argument("--delay-min", type=float, default=BETWEEN_NUMBERS_MIN)
    ap.add_argument("--delay-max", type=float, default=BETWEEN_NUMBERS_MAX)
    ap.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore existing results file — re-check every number.",
    )
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    if args.debug:
        log.setLevel(logging.DEBUG)

    if args.output is None:
        base, ext = os.path.splitext(args.input)
        args.output = f"{base}_results{ext or '.csv'}"

    # ── Read & clean input ───────────────────────────────────────
    try:
        df_in = pd.read_csv(args.input, header=None, dtype=str)
    except Exception as exc:
        log.error("Failed to read input: %s", exc)
        sys.exit(1)

    raw_numbers = df_in.values.flatten().tolist()
    phone_list = [p for raw in raw_numbers if (p := clean_phone(raw))]
    log.info("Valid phone numbers: %d / %d raw entries", len(phone_list), len(raw_numbers))

    if not phone_list:
        log.error("No valid numbers found.")
        sys.exit(1)

    # ── Resume support ───────────────────────────────────────────
    if args.fresh:
        existing = {}
        log.info("--fresh flag set — ignoring previous results.")
    else:
        existing = load_existing_results(args.output)

    remaining = [p for p in phone_list if p not in existing]
    if existing:
        log.info("Resuming — %d done, %d remaining.", len(existing), len(remaining))

    if not remaining:
        log.info("All numbers already processed. Use --fresh to re-check.")
        return

    # ── Launch / connect browser ─────────────────────────────────
    page = make_browser(
        headless=args.headless,
        profile_dir=args.profile,
        takeover=args.takeover,
    )
    results = dict(existing)

    try:
        for idx, phone in enumerate(remaining, start=1):
            log.info("═══ %d / %d ═══", idx, len(remaining))
            verdict = check_number(
                page, phone, retries=args.retries, takeover=args.takeover
            )
            results[phone] = verdict
            log.info("Result for %s → %s", phone, verdict)
            _write_results(args.output, phone_list, results)

            if idx < len(remaining):
                pause = random.uniform(args.delay_min, args.delay_max)
                log.info("Pausing %.1fs before next number…", pause)
                time.sleep(pause)

    except KeyboardInterrupt:
        log.warning("Interrupted — saving progress.")
    finally:
        # In takeover mode, do NOT close the user's browser.
        if not args.takeover:
            _safe_quit(page)
        else:
            log.info("Takeover mode — leaving your Chrome open.")

    _write_results(args.output, phone_list, results)
    base_no_ext = os.path.splitext(args.output)[0]
    if base_no_ext.endswith("_results"):
        base_no_ext = base_no_ext[: -len("_results")]
    log.info(
        "Done.  Files → %s  |  %s_found.csv  |  %s_not_found.csv",
        args.output, base_no_ext, base_no_ext,
    )


def _safe_quit(page):
    """Quit browser, suppressing errors during cleanup."""
    try:
        page.quit()
    except Exception as exc:
        log.debug("Ignoring error during quit: %s", exc)


def _write_results(path, ordered_phones, results):
    """Write results into THREE files:
       1. <base>_results.csv   — all numbers with their result
       2. <base>_found.csv     — only numbers that returned 'yes'
       3. <base>_not_found.csv — only numbers that returned 'no'
    """
    rows = [{"phone": p, "result": results.get(p, "")} for p in ordered_phones]
    pd.DataFrame(rows).to_csv(path, index=False)

    base, ext = os.path.splitext(path)
    # Strip the '_results' suffix if present so filenames stay clean
    if base.endswith("_results"):
        base = base[: -len("_results")]
    ext = ext or ".csv"

    found_path     = f"{base}_found{ext}"
    not_found_path = f"{base}_not_found{ext}"

    found     = [{"phone": p} for p in ordered_phones if results.get(p) == "yes"]
    not_found = [{"phone": p} for p in ordered_phones if results.get(p) == "no"]

    pd.DataFrame(found).to_csv(found_path, index=False)
    pd.DataFrame(not_found).to_csv(not_found_path, index=False)

    log.info(
        "Written %d found → %s  |  %d not found → %s",
        len(found), found_path, len(not_found), not_found_path,
    )


if __name__ == "__main__":
    main()
