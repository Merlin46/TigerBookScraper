import os
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

# Path to store session cookies for reuse across runs
SESSION_FILE = Path("data/session_state.json")
load_dotenv()

def get_authenticated_context(headless: bool = False) -> tuple:
    """
    Initializes a Playwright browser context, handles CAS authentication,
    and returns an active session context.
    """
    p = sync_playwright().start()
    browser = p.chromium.launch(headless=headless)

    # Check if we have a saved session to bypass login/2FA
    if SESSION_FILE.exists():
        print("[*] Found existing session state. Loading cookies...")
        context = browser.new_context(storage_state=str(SESSION_FILE))
    else:
        print("[*] No existing session found. Starting fresh context...")
        context = browser.new_context()

    page = context.new_page()

    # Navigate to TigerBook (which will trigger CAS redirect if not logged in)
    print("[*] Navigating to TigerBook...")
    page.goto("https://tigernet.princeton.edu/people")

    # Check if we got redirected to CAS
    if "fed.princeton.edu" in page.url:
        print("[*] CAS login required. Entering credentials...")
        perform_cas_login(page)

        if urlparse(page.url).hostname != "tigernet.princeton.edu":
            raise RuntimeError(
                "CAS login did not complete (bad credentials or Duo not approved). "
                "Session not saved."
            )

        # Save session state after successful login/2FA
        SESSION_FILE.parent.mkdir(parents=True, exist_ok=True)
        context.storage_state(path=str(SESSION_FILE))
        print("[*] Session state saved successfully.")

    return p,browser,context


def perform_cas_login(page: Page):
    """
    Fills in Princeton NetID credentials and handles form submission.
    """
    username = os.getenv("PRINCETON_NETID")
    password = os.getenv("PRINCETON_PASSWORD")

    if not username or not password:
        raise ValueError(
            "Missing credentials! Please set PRINCETON_NETID and "
            "PRINCETON_PASSWORD environment variables."
        )

    page.wait_for_selector("input#username", timeout=15000)

    page.fill("input#username", username)
    page.fill("input#password", password)

    page.click("input[name='submit'], button[type='submit']")

    print("[*] Credentials submitted. Checking for Duo 2FA...")

    # Handle Duo 2FA Prompt if it appears
    try:
        page.wait_for_timeout(2000)  # brief pause to let Duo frame or redirect load
        if "duo" in page.url.lower() or page.locator("iframe#duo_iframe").count() > 0:
            print("[!] >>> DUO 2FA DETECTED <<< Please approve the push notification on your phone!")
            # Wait until the browser completely exits CAS and Duo domains
            page.wait_for_function(
                "() => !window.location.href.includes('fed.princeton.edu') && !window.location.href.includes('duo')",
                timeout=60000
            )
            print("[+] Duo 2FA approved successfully.")
        else:
            print("[*] No Duo prompt encountered.")
    except Exception as e:
        print(f"[!] Note during Duo check: {e}")

    # Allow the final redirect to settle
    try:
        page.wait_for_url("**/tigernet.princeton.edu/people**", timeout=60000)
    except Exception:
        pass

    print("[*] CAS login sequence finished.")

def close_authenticated_session(
    playwright: Playwright | None,
    browser: Browser | None,
    context: BrowserContext | None,
) -> None:
    """Safely closes context, browser, and Playwright driver in order."""
    for label, resource, close_fn in [
        ("context", context, lambda r: r.close()),
        ("browser", browser, lambda r: r.close()),
        ("playwright", playwright, lambda r: r.stop()),
    ]:
        if resource is not None:
            try:
                close_fn(resource)
                print(f"[*] Closed {label}.")
            except Exception as e:
                print(f"[!] Error closing {label}: {e}")