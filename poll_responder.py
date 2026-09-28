import asyncio
import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError, async_playwright

import poll_monitor


SUBMIT_LABELS = (
    "Submit response",
    "Submit answer",
    "Submit",
    "Send response",
    "Send",
    "Vote",
)
LOG_PATH = Path(__file__).with_name("poll_responder.log")
LOGGER = logging.getLogger("poll_responder")


def configure_logging():
    """Log operational details to the terminal and a small rotating file."""

    LOGGER.setLevel(logging.INFO)
    LOGGER.propagate = False
    for handler in LOGGER.handlers[:]:
        LOGGER.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    file_handler = RotatingFileHandler(
        LOG_PATH,
        maxBytes=1_000_000,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    LOGGER.addHandler(console_handler)
    LOGGER.addHandler(file_handler)


def safe_url(url):
    """Return a URL without query parameters or fragments for logging."""

    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


async def find_submit_button(page):
    """Find an explicit response-submit control without clicking it."""

    for label in SUBMIT_LABELS:
        button = page.get_by_role("button", name=label, exact=True).first
        if await button.count() and await button.is_visible():
            return button

    return None


async def find_first_answer_choice(page):
    """Return the first visible, enabled radio or checkbox choice."""

    for role in ("radio", "checkbox"):
        choices = page.get_by_role(role)
        for index in range(await choices.count()):
            choice = choices.nth(index)
            if await choice.is_visible() and await choice.is_enabled():
                LOGGER.info(
                    "Found an enabled %s choice at position %d.", role, index + 1
                )
                return choice

    LOGGER.warning("No visible enabled radio or checkbox answer choice was found.")
    return None


async def select_and_submit_first_answer(page):
    """Select the first accessible answer and submit it when possible."""

    choice = await find_first_answer_choice(page)
    if choice is None:
        LOGGER.error("OPEN was detected, but no answer choice was available.")
        raise RuntimeError(
            "OPEN was detected, but no accessible radio or checkbox choice "
            "was found. No response was submitted."
        )

    is_selected = await choice.evaluate(
        "element => Boolean(element.checked || "
        "element.getAttribute('aria-checked') === 'true' || "
        "element.getAttribute('aria-pressed') === 'true')"
    )
    if not is_selected:
        await choice.click()
        await page.wait_for_timeout(200)
        is_selected = await choice.evaluate(
            "element => Boolean(element.checked || "
            "element.getAttribute('aria-checked') === 'true' || "
            "element.getAttribute('aria-pressed') === 'true')"
        )

    if not is_selected:
        LOGGER.warning(
            "The first answer choice did not remain selected after clicking."
        )
        raise RuntimeError(
            "The first answer choice could not be confirmed as selected."
        )

    submit_button = await find_submit_button(page)
    if submit_button is not None and await submit_button.is_enabled():
        await submit_button.click()
        await page.wait_for_timeout(1000)
        LOGGER.info("Selected and submitted the first answer choice.")
    else:
        LOGGER.info("Selected the first answer choice; leaving it for the poll timer.")


async def wait_until_schedule():
    """Wait until the monitor's configured weekday/time window."""

    LOGGER.info("Outside the monitoring window; waiting for the next scheduled window.")
    while True:
        now = datetime.now()
        if poll_monitor.is_monitoring_day(now) and poll_monitor.is_monitoring_time(now):
            LOGGER.info("The scheduled monitoring window is open.")
            return
        await poll_monitor.sleep_until_next_check()


async def run_responder():
    LOGGER.info("Starting Poll Everywhere responder.")
    LOGGER.info("Schedule: Monday, Wednesday, Friday, 9:00-9:50 AM local time.")
    poll_monitor.load_local_environment()

    async with async_playwright() as playwright:
        LOGGER.info("Launching persistent browser profile.")
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(poll_monitor.PROFILE_DIR),
            headless=False,
            viewport={"width": 1280, "height": 900},
        )

        try:
            page = await context.new_page()
            LOGGER.info("Opening sign-in page: %s", safe_url(poll_monitor.LOGIN_URL))
            await page.goto(
                poll_monitor.LOGIN_URL,
                wait_until="domcontentloaded",
                timeout=30000,
            )
            login_performed = await poll_monitor.login_if_required(page)
            LOGGER.info(
                "Sign-in step complete (%s).",
                "login form submitted" if login_performed else "existing session used",
            )
            LOGGER.info(
                "Opening presentation: %s", safe_url(poll_monitor.PRESENTATION_URL)
            )
            await page.goto(
                poll_monitor.PRESENTATION_URL,
                wait_until="domcontentloaded",
                timeout=30000,
            )

            LOGGER.info("Presentation opened. Waiting for the configured schedule.")

            last_status = None
            last_page_text = None

            while True:
                await wait_until_schedule()
                LOGGER.info("Loading presentation for scheduled status check.")
                await page.goto(
                    poll_monitor.PRESENTATION_URL,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await poll_monitor.login_if_required(page)
                LOGGER.info("Setting participant screen name.")
                await poll_monitor.set_screen_name(page)
                await page.wait_for_timeout(3000)

                page_text = await page.locator("body").inner_text()
                normalized_page_text = " ".join(page_text.split())
                status = await poll_monitor.determine_status(page)
                LOGGER.info("Presentation status: %s", status)

                change_reasons = []
                if status != last_status:
                    change_reasons.append("status changed")
                if normalized_page_text != last_page_text:
                    change_reasons.append("page text changed")
                if change_reasons:
                    LOGGER.info(
                        "Saving screenshot because %s.",
                        " and ".join(change_reasons),
                    )
                    await poll_monitor.save_screenshot(page, status)

                last_status = status
                last_page_text = normalized_page_text

                if status == "OPEN":
                    LOGGER.info("OPEN confirmed; selecting the first answer choice.")
                    await select_and_submit_first_answer(page)
                    LOGGER.info(
                        "Browser left open. Press Ctrl+C in this terminal to close it."
                    )
                    await asyncio.Event().wait()

                LOGGER.info(
                    "Next status check in %d seconds.", poll_monitor.CHECK_INTERVAL
                )
                await asyncio.sleep(poll_monitor.CHECK_INTERVAL)
        finally:
            LOGGER.info("Closing browser context.")
            await context.close()


if __name__ == "__main__":
    configure_logging()
    try:
        asyncio.run(run_responder())
    except KeyboardInterrupt:
        LOGGER.info("Responder stopped by keyboard interrupt.")
    except (PlaywrightError, RuntimeError, OSError) as error:
        LOGGER.error(
            "Responder stopped with %s. Raw exception details were omitted to protect input data.",
            type(error).__name__,
        )
        raise SystemExit(1) from None
