import argparse
import sys

from dotenv import load_dotenv
from src.auth import get_authenticated_context, close_authenticated_session
from src.scraper import run_scraper, discover_profiles

load_dotenv()


def main():
    parser = argparse.ArgumentParser(description="TigerBook Directory Scraper")

    # Define parameters
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run browser in headless mode (no GUI window visible). Omit to watch browser."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limit the number of profiles to scrape (useful for testing/debugging)."
    )
    parser.add_argument(
        "--output",
        type=str,
        default="data/tigerbook_output.csv",
        help="Path to save the final CSV output."
    )

    args = parser.parse_args()

    print(f"[*] Starting scraper with parameters:")
    print(f"    - Headless mode: {args.headless}")
    print(f"    - Profile limit: {args.limit if args.limit else 'None (Scrape all)'}")
    print(f"    - Output path:   {args.output}")

    # 1. Authenticate via Playwright
    context = get_authenticated_context(headless=args.headless)

    playwright = None
    browser = None
    context = None
    page = None

    try:
        try:
            playwright, browser, context = get_authenticated_context(
                headless=args.headless
            )
        except Exception as auth_err:
            print(f"[!] Authentication / session startup failed: {auth_err}")
            sys.exit(1)
        page = context.new_page()

        profile_urls = discover_profiles(page, limit=args.limit)

        if profile_urls:
            run_scraper(page, profile_urls, output_path=args.output)
        else:
            print("[!] No profile URLs were discovered. Check selectors or permissions.")

    finally:
        if page is not None:
            try:
                page.close()
            except Exception as e:
                print(f"[!] Error closing page: {e}")
        close_authenticated_session(playwright, browser, context)


if __name__ == "__main__":
    main()