import argparse
from dotenv import load_dotenv
from src.auth import get_authenticated_context
from src.scraper import run_scraper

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

    # 2. Kick off scraping logic...
    page = context.new_page()
    run_scraper(page, limit=args.limit, output_path=args.output)


if __name__ == "__main__":
    main()