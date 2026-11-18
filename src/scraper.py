import csv
import time
import json
from playwright.sync_api import Page
from pathlib import Path


def discover_profiles(page: Page, limit: int) -> list[str]:
    """
    Phase 1: Scroll/paginate through directory list to collect all unique profile URLs.
    """
    print("[*] Starting Phase 1: Discovering profile links...")
    page.goto("https://tigerbook.princeton.edu/directory")  # Adjust to actual directory list URL

    profile_urls = set()
    last_count = 0
    scroll_attempts = 0
    # To prevent infinite scrolling
    max_scroll_attempts = 500

    # Scroll loop to load all profiles into the DOM, accounts for limit
    while scroll_attempts < max_scroll_attempts and (not limit or len(profile_urls) < limit):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(1.5)  # Allow chunked items to render

        link_elements = page.locator("a[data-testid='react-link-element']")
        count = link_elements.count()

        # Collect hrefs matching user paths
        for i in range(count):
            href = link_elements.nth(i).get_attribute("href")
            if href and href.startswith("/users/"):
                profile_urls.add(f"https://tigerbook.princeton.edu{href}")

        if limit and len(profile_urls) >= limit:
            print(f"[+] Reached user-defined limit of {limit} profiles.")
            break

        if len(profile_urls) == last_count:
            scroll_attempts += 1  # Increment if no new profiles loaded
        else:
            scroll_attempts = 0  # Reset if we found new profiles
            last_count = len(profile_urls)
            print(f"[*] Discovered {len(profile_urls)} unique profiles so far...")

    urls_list = list(profile_urls)

    print(f"[+] Phase 1 complete. Total profiles queued for scraping: {len(urls_list)}")
    return urls_list


def _scrape_single_profile(page: Page, url: str, idx: int) -> dict:
    """
    Helper function to scrape a single profile page. Returns the extracted dictionary.
    Raises an exception if scraping fails.
    """
    page.goto(url, timeout=15000)
    page.wait_for_selector("[data-testid='user-presentation'], main, div", timeout=5000)

    profile_dict = {"profile_url": url, "scraped_index": idx}

    # Extract text content dynamically from the page blocks
    text_blocks = page.locator("div, span, p").all_inner_texts()
    # (You can add specific key-value parsing logic here based on your target fields)

    time.sleep(1.0)  # Rate limiting throttle
    return profile_dict


def scrape_profiles_data(page: Page, profile_urls: list[str], output_path: str):
    """
    Phase 2: Visit each profile URL, extract deep details, handle errors,
    retry failed profiles, and export both success and inaccessible CSVs.
    """
    print("[*] Starting Phase 2: Extracting deep profile details...")

    all_profiles_data = []
    all_keys = set()
    failed_attempts = []  # Stores tuples of (url, index, error_message)

    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)

    # --- FIRST PASS ---
    for idx, url in enumerate(profile_urls, 1):
        try:
            profile_dict = _scrape_single_profile(page, url, idx)
            all_profiles_data.append(profile_dict)
            all_keys.update(profile_dict.keys())

            if idx % 100 == 0:
                print(f"[*] Progress: Successfully scraped {idx}/{len(profile_urls)} profiles.")

        except Exception as e:
            print(f"[!] Error scraping profile {url}: {e}")
            failed_attempts.append((url, idx, str(e)))
            continue

    # --- RETRY PASS FOR FAILED PROFILES ---
    still_failed = []
    if failed_attempts:
        print(f"\n[!] Encountered {len(failed_attempts)} failed profiles. Initiating retry pass...")

        for url, idx, original_error in failed_attempts:
            print(f"[*] Retrying profile: {url}...")
            try:
                # Add a slightly longer buffer delay before retrying
                time.sleep(2.0)
                profile_dict = _scrape_single_profile(page, url, idx)
                all_profiles_data.append(profile_dict)
                all_keys.update(profile_dict.keys())
                print(f"[+] Retry successful for: {url}")
            except Exception as retry_error:
                print(f"[!] Retry failed for {url}: {retry_error}")
                still_failed.append({
                    "profile_url": url,
                    "scraped_index": idx,
                    "initial_error": original_error,
                    "retry_error": str(retry_error)
                })
    else:
        print("[+] First pass completed with 0 errors!")

    # --- EXPORT SUCCESSFUL PROFILES TO MAIN CSV ---
    print(f"\n[*] Writing successful data to {output_path}...")
    fieldnames = sorted(list(all_keys)) if all_keys else ["profile_url", "scraped_index"]

    with open(output_file, mode="w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in all_profiles_data:
            cleaned_row = {k: v if v is not None else "" for k, v in row.items()}
            writer.writerow(cleaned_row)

    print(f"[+] Successfully exported valid profiles to {output_path}")

    # --- EXPORT INACCESSIBLE PROFILES TO SEPARATE CSV ---
    if still_failed:
        inaccessible_path = output_file.parent / "Inaccessible_Profiles.csv"
        print(f"[!] Exporting {len(still_failed)} permanently inaccessible profiles to {inaccessible_path}...")

        with open(inaccessible_path, mode="w", encoding="utf-8", newline="") as f:
            fieldnames = ["profile_url", "scraped_index", "initial_error", "retry_error"]
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in still_failed:
                writer.writerow(row)
        print(f"[+] Inaccessible profiles log saved to {inaccessible_path}")
    else:
        print("[+] Zero inaccessible profiles! All retries succeeded.")

def run_scraper(page, limit, output_path):
    scrape_profiles_data(page, discover_profiles(page, limit), output_path)

