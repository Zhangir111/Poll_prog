import asyncio
import csv
import os
import sys
from datetime import datetime, time
from pathlib import Path

from playwright.async_api import Error as PlaywrightError, async_playwright


# ============================================================
# CONFIGURATION
# ============================================================

# Put the URL of the Poll Everywhere presentation/activity here.
PRESENTATION_URL = "https://pollev.com/isabelvogt815"
LOGIN_URL = "https://www.polleverywhere.com/login"
SCREEN_NAME = "Zhangir I"

# Run Monday, Wednesday, and Friday.
CHECK_DAYS = {0, 2, 4}

# Check from 9:00 AM through 9:50 AM, using the computer's local time.
START_TIME = time(9, 0)
END_TIME = time(9, 50)

# How often to check the page, in seconds.
CHECK_INTERVAL = 90

# Browser profile where the login session will be stored.
PROFILE_DIR = Path("poll_everywhere_profile")

# Output files.
LOG_FILE = Path("poll_status.csv")
SCREENSHOT_DIR = Path("screenshots")


# ============================================================
# OPTIONAL STATUS DETECTION
# ============================================================

CLOSED_PHRASES = [
    "not accepting responses",
    "not accepting responses at this time",
    "activity is closed",
    "activity is not active",
    "this activity is closed",
    "waiting for",
    "presentation to begin",
    "as soon as the activity is active",
    "closed",
    "Stay put",
]

QUESTION_STARTS = {
    "what",
    "which",
    "who",
    "whom",
    "whose",
    "where",
    "when",
    "why",
    "how",
    "do",
    "does",
    "did",
    "is",
    "are",
    "was",
    "were",
    "can",
    "could",
    "would",
    "should",
    "will",
    "have",
    "has",
}


# ============================================================
# AUTOMATIC LOGIN
# ============================================================


def load_local_environment():
    """Load Poll Everywhere credentials from the local .env file."""

    env_path = Path(__file__).with_name(".env")
    if not env_path.is_file():
        return

    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        if key not in {"POLL_EVERYWHERE_EMAIL", "POLL_EVERYWHERE_PASSWORD"}:
            continue

        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]

        os.environ.setdefault(key, value)


async def first_visible_field(page, selectors):
    """Return the first visible field matching the CSS selectors."""

    for selector in selectors:
        field = page.locator(selector).first
        if await field.count() and await field.is_visible():
            return field

    return None


async def login_if_required(page):
    """Submit a standard email/password login form when one is shown."""

    password_field = await first_visible_field(page, ['input[type="password"]'])
    login_url = any(
        marker in page.url.lower() for marker in ("login", "sign-in", "signin", "auth")
    )

    if password_field is None and not login_url:
        print("No login form shown; the existing browser session is already signed in.")
        return False

    email_field = await first_visible_field(
        page,
        [
            'input[type="email"]',
            'input[autocomplete="username"]',
            'input[name="email"]',
            'input[name="username"]',
        ],
    )

    if (
        password_field is not None
        and not await password_field.is_enabled()
    ) or (
        email_field is not None
        and not await email_field.is_enabled()
    ):
        print("Disabled login fields detected; continuing with the existing session.")
        return False

    email = os.environ.get("POLL_EVERYWHERE_EMAIL")
    password = os.environ.get("POLL_EVERYWHERE_PASSWORD")
    if not email or not password:
        raise RuntimeError(
            "Set POLL_EVERYWHERE_EMAIL and POLL_EVERYWHERE_PASSWORD "
            "environment variables to sign in automatically."
        )

    print("Poll Everywhere sign-in required; submitting credentials from .env.")

    if email_field is not None and await email_field.is_enabled():
        await email_field.fill(email)

    submit_button = await first_visible_field(
        page, ['button[type="submit"]', 'input[type="submit"]']
    )

    if password_field is None:
        if submit_button is not None:
            await submit_button.click()
        elif email_field is not None:
            await email_field.press("Enter")
        else:
            raise RuntimeError("Could not find the login form's email field.")

        password_field = page.locator('input[type="password"]').first
        await password_field.wait_for(state="visible", timeout=15000)

    try:
        await password_field.fill(password)
    except PlaywrightError:
        raise RuntimeError(
            "The sign-in page changed while entering the password. "
            "No password details were displayed."
        ) from None

    submit_button = await first_visible_field(
        page, ['button[type="submit"]', 'input[type="submit"]']
    )
    if submit_button is not None:
        await submit_button.click()
    else:
        await password_field.press("Enter")

    await page.wait_for_timeout(2000)
    if await first_visible_field(page, ['input[type="password"]']) is not None:
        raise RuntimeError(
            "Automatic sign-in did not complete. Check the credentials; "
            "the account may require SSO or multi-factor authentication."
        )

    print("Sign-in form completed.")
    return True


# ============================================================
# LOGGING
# ============================================================


def initialize_log():
    """Create the CSV file if it doesn't exist yet."""

    if not LOG_FILE.exists():
        with open(LOG_FILE, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)

            writer.writerow(["timestamp", "weekday", "status", "url"])


def log_result(status):
    """Save a monitoring result to CSV."""

    now = datetime.now()

    with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)

        writer.writerow(
            [
                now.isoformat(timespec="seconds"),
                now.strftime("%A"),
                status,
                PRESENTATION_URL,
            ]
        )

    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] Status: {status}")


# ============================================================
# TIME CONTROL
# ============================================================


def is_monitoring_day(now):
    """Return True if today is Monday, Wednesday, or Friday."""

    return now.weekday() in CHECK_DAYS


def is_monitoring_time(now):
    """Return True if current time is between 9:00 and 9:50 AM."""

    current = now.time()

    return START_TIME <= current <= END_TIME


async def sleep_until_next_check():
    """
    Sleep for a short period.

    We deliberately check every 10 seconds outside the monitoring
    window so that the program does not needlessly consume CPU.
    """

    await asyncio.sleep(10)


# ============================================================
# STATUS DETECTION
# ============================================================


async def determine_status(page):
    """
    Determine whether the presentation appears open.

    IMPORTANT:
    Poll Everywhere can change its HTML/UI, so this function may
    need to be customized after you inspect the page.
    """

    # Get visible text from the page.
    text = await page.locator("body").inner_text()

    text_lower = text.lower()

    # Check explicit closed indicators first.
    for phrase in CLOSED_PHRASES:
        if phrase.lower() in text_lower:
            return "CLOSED"

    if "responding as" not in text_lower:
        return "UNKNOWN"

    for line in text.splitlines():
        question_line = line.strip().lstrip("-*• ")
        if not question_line:
            continue

        first_word = question_line.split(maxsplit=1)[0].strip(".,:;!").lower()
        if "?" in question_line or first_word in QUESTION_STARTS:
            return "OPEN"

    return "UNKNOWN"


async def set_screen_name(page):
    """Set the presentation response identity, not the account profile."""

    identity_button = page.locator("button").filter(has_text="Responding as").first
    await identity_button.wait_for(state="visible", timeout=15000)

    if SCREEN_NAME.casefold() in (await identity_button.inner_text()).casefold():
        print(f"Participant screen name is already {SCREEN_NAME}.")
        return

    await identity_button.click()
    await page.get_by_text("Update your screen name", exact=True).click()

    name_field = page.locator("#participant_presenter_relationship_screen_name")
    await name_field.wait_for(state="visible", timeout=10000)
    await name_field.fill(SCREEN_NAME)
    await page.get_by_role("button", name="Update", exact=True).click()

    updated_identity = page.locator("button").filter(
        has_text=f"Responding as {SCREEN_NAME}"
    )
    await updated_identity.wait_for(state="visible", timeout=15000)
    print(f"Participant screen name changed to {SCREEN_NAME}.")


# ============================================================
# SCREENSHOTS
# ============================================================


async def save_screenshot(page, status):
    """Save a screenshot when useful for debugging."""

    SCREENSHOT_DIR.mkdir(exist_ok=True)

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")  # noqa: DTZ005

    filename = SCREENSHOT_DIR / f"{timestamp}_{status.lower()}.png"

    await page.screenshot(path=str(filename), full_page=True)

    print(f"Screenshot saved: {filename}")


# ============================================================
# MONITOR
# ============================================================


async def check_once(playwright, keep_open=False):
    """Check the configured presentation once, independent of schedule."""

    context = await playwright.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        headless=False,
        viewport={"width": 1280, "height": 900},
    )

    try:
        page = await context.new_page()
        await page.goto(
            LOGIN_URL,
            wait_until="domcontentloaded",
            timeout=30000,
        )
        await login_if_required(page)
        await page.goto(
            PRESENTATION_URL,
            wait_until="domcontentloaded",
            timeout=30000,
        )
        await set_screen_name(page)
        await page.wait_for_timeout(3000)
        status = await determine_status(page)
        print(f"One-time check result: {status}")
        if status == "UNKNOWN":
            print("The page loaded, but its text did not match known status phrases.")
        if keep_open:
            print("Browser left open. Press Ctrl+C in this terminal to close it.")
            await asyncio.Event().wait()
        return status
    finally:
        await context.close()


async def monitor(playwright):
    """Main monitoring loop."""

    initialize_log()

    context = await playwright.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        # Change to False if you want to watch the browser.
        headless=True,
        # Makes the browser behave more like a normal desktop
        # browser.
        viewport={"width": 1280, "height": 900},
    )

    page = await context.new_page()
    await page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=30000)
    await login_if_required(page)

    last_status = None

    try:
        while True:
            now = datetime.now()

            # ------------------------------------------------
            # Outside Monday, Wednesday, and Friday
            # ------------------------------------------------

            if not is_monitoring_day(now):
                await sleep_until_next_check()
                continue

            # ------------------------------------------------
            # Outside 9:00-9:50 AM
            # ------------------------------------------------

            if not is_monitoring_time(now):
                # Reset status for the next monitoring session.
                last_status = None

                await sleep_until_next_check()
                continue

            # ------------------------------------------------
            # Check Poll Everywhere
            # ------------------------------------------------

            try:
                print(f"[{now.strftime('%H:%M:%S')}] Checking Poll Everywhere...")

                await page.goto(
                    PRESENTATION_URL, wait_until="domcontentloaded", timeout=30000
                )

                await login_if_required(page)
                await set_screen_name(page)

                # Give the page a moment to finish rendering.
                await page.wait_for_timeout(3000)

                status = await determine_status(page)

                # ------------------------------------------------
                # Log every check
                # ------------------------------------------------

                log_result(status)

                # ------------------------------------------------
                # Screenshot when status changes
                # ------------------------------------------------

                if status != last_status:
                    await save_screenshot(page, status)

                    last_status = status

            except Exception as e:
                print(f"Error while checking Poll Everywhere: {e}")

                log_result("ERROR: " + type(e).__name__)

            # ------------------------------------------------
            # Wait before next check
            # ------------------------------------------------

            await asyncio.sleep(CHECK_INTERVAL)

    finally:
        await context.close()


# ============================================================
# MAIN
# ============================================================


async def main():
    load_local_environment()
    test_mode = "--test" in sys.argv[1:]
    keep_open = "--keep-open" in sys.argv[1:]

    # Check configuration.
    if "YOUR_PRESENTATION" in PRESENTATION_URL:
        print()
        print("ERROR:")
        print()
        print("Please change PRESENTATION_URL at the top of poll_monitor.py.")
        print()

        sys.exit(1)

    async with async_playwright() as playwright:
        if test_mode:
            await check_once(playwright, keep_open=keep_open)
            return

        # ----------------------------------------------------
        # Start monitoring
        # ----------------------------------------------------

        print("=" * 60)
        print("POLL EVERYWHERE MONITOR")
        print("=" * 60)

        print("Days: Monday, Wednesday, Friday")

        print("Time: 9:00 AM - 9:50 AM")

        print(f"Interval: every {CHECK_INTERVAL} seconds")

        print(f"Log: {LOG_FILE}")

        print()

        await monitor(playwright)


if __name__ == "__main__":
    try:
        asyncio.run(main())

    except KeyboardInterrupt:
        print()
        print("Monitoring stopped.")
