import os
import json
import logging
import sys
import re
import atexit
import signal
from dotenv import load_dotenv
from datetime import datetime, timedelta
import argparse
import random
import time
from urllib.request import Request, urlopen

from selenium import webdriver

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import NoSuchElementException, TimeoutException

# A transaction amount is a standalone currency value ("$54.50 CAD",
# "US$1,234.56", "54.50 CAD"). Composite strings like the DRIP panel's
# "1.1444 shares x $47.62 CAD" (Filled quantity) must not match.
MONEY_RE = re.compile(r'^[+-]?(?:(?:US|C)?\$[\d,]+(?:\.\d+)?(?:\s+[A-Z]{3})?|[\d,]+(?:\.\d+)?\s+[A-Z]{3})$')

# Panel details that hold the transaction total, most specific first.
AMOUNT_LABELS = ('Total cost', 'Total', 'Amount', 'Amount invested', 'Total value', 'Value', 'Dividend')
NON_AMOUNT_LABEL_RE = re.compile(r'price|share|rate|quantity|fx', re.IGNORECASE)
INACTIVE_STATUSES = {'cancelled', 'canceled', 'rejected', 'expired', 'failed'}

# Wealthsimple renders negatives with a Unicode minus ("\u2212 $47.23 CAD").
# Normalize only for matching: the original string is kept in the output so
# myResultParser.js keeps its existing type-based sign handling.
def normalize_money(value):
    text = str(value or '').replace('\u2212', '-').replace('\u2013', '-').replace('\u2014', '-').replace('\xa0', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    return re.sub(r'^([+-])\s+', r'\1', text)

def is_money(value):
    return bool(MONEY_RE.match(normalize_money(value)))

def one_line(value):
    return re.sub(r'\s+', ' ', str(value or '')).strip()

# Pick the pure money value out of an expanded activity panel. Labels alone
# are not trusted: Wealthsimple sometimes labels the share quantity "Total",
# so only currency-shaped values are accepted, and price/share rows skipped.
def pick_amount(details):
    for label in AMOUNT_LABELS:
        value = (details.get(label) or '').strip()
        if is_money(value):
            return value
    for label, value in details.items():
        if NON_AMOUNT_LABEL_RE.search(label):
            continue
        value = (value or '').strip()
        if is_money(value):
            return value
    return None

# Convert a date string from the activity page ('Today', 'Yesterday',
# 'January 30, 2024', or 'August 30, 2026 4:00 pm') to a datetime.
def convert_datetime(input_string):
    text = re.sub(r'\s+', ' ', input_string).strip()
    today = datetime.now()
    if text.lower() == 'today':
        return today.replace(hour=0, minute=0, second=0, microsecond=0)
    if text.lower() == 'yesterday':
        return (today - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    for fmt in ('%B %d, %Y %I:%M %p', '%B %d, %Y'):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"unparseable date: {input_string!r}")

# Click an element after centering it in the viewport: the activity page has a
# sticky header that would otherwise intercept clicks on rows scrolled to the top.
def click_visible(driver, element):
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'}); arguments[0].click();", element)

# A cancelled run kills this process before it can quit the WebDriver session.
# The sidecar has a single slot, so the dead session blocks every later run and
# its noVNC viewer shows a blank screen. Clear sessions that no longer answer.
def clear_stale_sessions(remote, log):
    base = remote.rstrip("/")
    try:
        with urlopen(f"{base}/status", timeout=5) as response:
            status = json.load(response)
    except Exception as e:
        log.warning("Could not read Selenium status: %s", e)
        return
    for node in (status.get("value") or {}).get("nodes", []):
        for slot in node.get("slots", []):
            session_id = (slot.get("session") or {}).get("sessionId")
            if not session_id:
                continue
            try:
                with urlopen(f"{base}/session/{session_id}/url", timeout=2) as response:
                    if response.status == 200:
                        continue
            except Exception:
                pass
            try:
                with urlopen(Request(f"{base}/session/{session_id}", method="DELETE"), timeout=5) as response:
                    response.read()
                log.info("Cleared stale Selenium session %s", session_id)
            except Exception as e:
                log.warning("Could not clear Selenium session %s: %s", session_id, e)

def quit_driver(driver, log):
    try:
        driver.quit()
    except Exception as e:
        log.warning("Could not close the browser: %s", e)

def stop_on_signal(signum, _frame):
    raise SystemExit(128 + signum)

# The password step can change the URL before 2FA is finished. Treating any
# URL change as "logged in" navigated away mid-2FA, which then surfaced as a
# second "wrong credentials" error. Stay on the page until the login/2FA form
# is gone and the app is no longer on a login/challenge route.
def login_complete(driver):
    url = driver.current_url
    if any(token in url for token in ("/login", "/2fa", "/mfa", "/otp", "/verify", "/verification", "/authenticate", "/challenge")):
        return False
    try:
        fields = driver.find_elements(
            By.CSS_SELECTOR,
            'input[type="password"], input[name="email"], input[name="code"], input[name="otp"], input[autocomplete="one-time-code"]',
        )
        return not any(field.is_displayed() for field in fields)
    except Exception:
        return False

# Main function
if __name__ == "__main__":
    # Validate arguments
    output_path=""
    after_str=None
    parser = argparse.ArgumentParser()
    parser.add_argument('--file', help='Where to save the output (can be an existing file for incremental scraping)')
    parser.add_argument('--after', help='A \'Y-m-d H:M\' string to filter out orders older than a certain date/time')
    parser.add_argument('-v', '--verbose', action='store_true', help='Enable verbose/debug logging to stderr')
    args = parser.parse_args()
    if args.file:
        output_path = args.file
    if args.after:
        after_str = args.after

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s %(message)s',
        datefmt='%H:%M:%S',
        stream=sys.stderr,
    )
    log = logging.getLogger('wealthsimpleton')
    signal.signal(signal.SIGTERM, stop_on_signal)
    signal.signal(signal.SIGINT, stop_on_signal)

    log.info("Wealthsimpleton starting")
    load_dotenv()
    options = webdriver.ChromeOptions()
    dataDir = os.path.expanduser("~/.config/wealthsimpleton-selenium")
    remote = os.environ.get("SELENIUM_REMOTE_URL")
    if remote and not os.environ.get("SELENIUM_PROFILE_DIR"):
        # The profile lives on the Selenium sidecar (it runs Chrome as
        # `seluser`); the path is resolved there, so never touch it locally.
        dataDir = "/home/seluser/.config/" + os.path.basename(dataDir)
    dataDir = os.environ.get("SELENIUM_PROFILE_DIR", dataDir)
    options.add_argument(f"--user-data-dir={dataDir}")
    options.add_argument("--profile-directory=Default")
    # Wealthsimple's login uses an invisible Cloudflare Turnstile challenge.
    # The old selenium-stealth Win32/WebGL overrides and the chromedriver
    # excludeSwitches/useAutomationExtension options both made Turnstile end in
    # failure_retry and submit an empty token, so a correct password was
    # reported as "email or password is incorrect". This single flag passes.
    options.add_argument("--disable-blink-features=AutomationControlled")
    os.environ["TMPDIR"] = "/tmp"
    if remote:
        clear_stale_sessions(remote, log)
    driver = None
    for attempt in range(3):
        try:
            if remote:
                options.add_argument("--no-sandbox")
                driver = webdriver.Remote(command_executor=remote, options=options)
            else:
                import glob
                os.makedirs(dataDir, exist_ok=True)
                for f in glob.glob(os.path.join(dataDir, "Singleton*")):
                    os.remove(f)
                driver = webdriver.Chrome(options=options)
            break
        except Exception as e:
            log.warning("Chrome launch failed (attempt %d/3): %s", attempt + 1, e)
            time.sleep(5)
    if driver is None:
        raise RuntimeError("Chrome failed to launch after 3 attempts")
    atexit.register(quit_driver, driver, log)

    driver.get("https://my.wealthsimple.com/login")
    log.info("Waiting for login/2FA (timeout: 3600s)...")
    WebDriverWait(driver, 3600).until(login_complete) # Let the person finish password + 2FA without navigating away
    log.info("Authenticated, loading activity page")
    driver.get("https://my.wealthsimple.com/app/activity")
    WebDriverWait(driver, 300).until(EC.presence_of_element_located((By.XPATH, "//main//button[span[1]/span[3]]")))
    time.sleep(2)
    if after_str is not None:
        cutoff = datetime.strptime(after_str, '%Y-%m-%d %H:%M')
    else:
        cutoff = datetime.now() - timedelta(days=45)  # ~1.5 months
    for _ in range(60):
        try:
            load_more = driver.find_element(By.XPATH, "//button[.//span[text()='Load more']]")
        except NoSuchElementException:
            break
        headers = driver.find_elements(By.XPATH, "//main//h3")
        if headers:
            oldest = convert_datetime(headers[-1].text)
            if oldest < cutoff.replace(hour=0, minute=0, second=0, microsecond=0):
                log.info("Reached cutoff %s, stopping 'Load more'", cutoff.date().isoformat())
                break
        click_visible(driver, load_more)
        time.sleep(2)
    tickers = driver.find_elements(By.XPATH, "//main//button[span[1]/span[3]]")
    log.info("Found %d transactions, scraping...", len(tickers))
    transactions = []
    for x in range(len(tickers)):
        ticker = None
        try:
            ticker = driver.find_elements(By.XPATH, "//main//button[span[1]/span[3]]")[x]
            description = ticker.find_element(By.XPATH, "./span[1]/span[2]/span[1]").text
            transactionType = ticker.find_element(By.XPATH, "./span[1]/span[2]/span[2]/span[1]/span[1]/span[1]").text
            click_visible(driver, ticker)
            panel = WebDriverWait(driver, 10).until(EC.presence_of_element_located((
                By.XPATH, f"(//main//button[span[1]/span[3]])[{x + 1}]/following-sibling::div[1]")))
            try:
                WebDriverWait(driver, 5).until(lambda _: panel.find_elements(By.TAG_NAME, 'dt'))
            except TimeoutException:
                pass
            # Pair each label with its own value; zipping the dt and dd lists
            # globally mispairs every row after an unpaired dd.
            details = {}
            for dt in panel.find_elements(By.TAG_NAME, 'dt'):
                dd = dt.find_elements(By.XPATH, './following-sibling::dd[1]')
                if dd:
                    details[dt.text] = dd[0].text
            click_visible(driver, ticker)  # collapse
            status = (details.get('Status') or '').strip()
            if status.lower() in INACTIVE_STATUSES:
                log.info("  Skipped %s transaction %d/%d: %s | %s",
                         status, x + 1, len(tickers), description, transactionType)
                continue
            row_amount_matches = ticker.find_elements(
                By.XPATH, "./span[1]/span[3]/span[last()]/span[1]/span[1]")
            row_amount = row_amount_matches[0].text.strip() if row_amount_matches else ''
            amount = pick_amount(details)
            if amount is None:
                if row_amount and is_money(row_amount):
                    amount = row_amount
                    log.debug("  using row amount for %d/%d: %s | %s",
                              x + 1, len(tickers), description, transactionType)
                else:
                    suffix = f" (status: {status})" if status else ""
                    log.warning("  Skipped %d/%d: %s | %s%s: no amount",
                                x + 1, len(tickers), description, transactionType, suffix)
                    continue
            date_str = details.get('Date')
            if not date_str:
                date_str = ticker.find_element(By.XPATH, "ancestor::div[.//h3][1]//h3").text
            date = convert_datetime(date_str).isoformat()
        except Exception as e:
            label = one_line(ticker.text) if ticker is not None else f"index {x}"
            log.warning("  Skipped %d/%d: %s (%s)", x + 1, len(tickers), label, type(e).__name__)
            log.debug("  scrape error for %d/%d", x + 1, len(tickers), exc_info=True)
            continue
        log.debug("  %d/%d: %s | %s | %s | %s", x + 1, len(tickers), description, transactionType, amount, date)

        if datetime.fromisoformat(date) < cutoff:
            log.info("Cutoff %s reached, stopping", cutoff.date().isoformat())
            break

        transactions.append({
            "description": description,
            "type": transactionType,
            "amount": amount,
            "date": date,
            "details": details,
        })

    log.info("Scraped %d transactions", len(transactions))
    report = json.dumps(transactions, indent=4)
    print(report)
    if output_path:
        log.info("Writing %s", output_path)
        with open(output_path, 'w') as f:
            f.write(report)