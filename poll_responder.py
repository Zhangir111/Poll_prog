import asyncio
from datetime import datetime

import poll_monitor
from playwright.async_api import async_playwright


SUBMIT_LABELS = (
    "Submit response",
    "Submit answer",
    "Submit",
    "Send response",
    "Send",
    "Vote",
)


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
                return choice

    return None


async def select_and_submit_first_answer(page):
    """Select the first accessible answer and submit it when possible."""

    choice = await find_first_answer_choice(page)
    if choice is None:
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
        raise RuntimeError(
            "The first answer choice could not be confirmed as selected."
        )

    submit_button = await find_submit_button(page)
    if submit_button is not None and await submit_button.is_enabled():
        await submit_button.click()
        await page.wait_for_timeout(1000)
        print("Selected and submitted the first answer choice.")
    else:
        print("Selected the first answer choice; leaving it for the poll timer.")


async def wait_until_schedule():
    """Wait until the monitor's configured weekday/time window."""

    while True:
        now = datetime.now()
        if poll_monitor.is_monitoring_day(now) and poll_monitor.is_monitoring_time(now):
            return
        await poll_monitor.sleep_until_next_check()


async def run_responder():
    poll_monitor.load_local_environment()

    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            user_data_dir=str(poll_monitor.PROFILE_DIR),
            headless=False,
            viewport={"width": 1280, "height": 900},
        )

        try:
            page = await context.new_page()
            await page.goto(
                poll_monitor.LOGIN_URL,
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await poll_monitor.login_if_required(page)

            print("Waiting for an open presentation during the configured schedule.")

            while True:
                await wait_until_schedule()
                await page.goto(
                    poll_monitor.PRESENTATION_URL,
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await poll_monitor.login_if_required(page)
                await poll_monitor.set_screen_name(page)
                await page.wait_for_timeout(3000)

                status = await poll_monitor.determine_status(page)
                print(f"Presentation status: {status}")

                if status == "OPEN":
                    await select_and_submit_first_answer(page)
                    print(
                        "Browser left open. Press Ctrl+C in this terminal to close it."
                    )
                    await asyncio.Event().wait()

                await asyncio.sleep(poll_monitor.CHECK_INTERVAL)
        finally:
            await context.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_responder())
    except KeyboardInterrupt:
        print("Responder stopped.")
