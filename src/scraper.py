import csv
import random
import time
import json
import re
from playwright.sync_api import Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import Error as PlaywrightError
from pathlib import Path

from checkpoint import load_checkpoint_items, flush_if_due, flush_remaining

MAX_CONSECUTIVE_FAILURES = 5
DISCOVERY_RETRY_DELAYS = (10, 30, 60, 120, 300)  # seconds
_cookie_banner_checked = False
PRIVATE_TEXT = re.compile(r"This profile is private", re.I)

class SessionExpiredError(Exception):
    """Raised when TigerNet redirects back to CAS mid-run."""

def _normalize_key(label: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", label.strip().lower()).strip("_")
    return cleaned

STATE_FILENAME = "discovery_state.json"

def _load_discovery_state(path: Path) -> dict:
    default = {"last_page": 1, "complete": False}
    if not path.exists():
        return default
    try:
        return {**default, **json.loads(path.read_text(encoding="utf-8"))}
    except (json.JSONDecodeError, OSError):
        return default


def _save_discovery_state(path: Path, last_page: int, complete: bool = False) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"last_page": last_page, "complete": complete}), encoding="utf-8"
    )
    tmp.replace(path)  # atomic: a crash never leaves a half-written state file


def _current_page_text(page: Page) -> str:
    loc = page.locator('[data-testid="pagination"] [aria-current="true"]')
    return loc.first.inner_text().strip() if loc.count() > 0 else ""


def _current_page_number(page: Page) -> int | None:
    match = re.search(r"\d+", _current_page_text(page))
    return int(match.group()) if match else None


def _page_user_hrefs(page: Page) -> list[str]:
    """Every profile link currently on the page."""
    return page.eval_on_selector_all(
        "a[data-testid='react-link-element'][href^='/users/']",
        "els => els.map(e => e.getAttribute('href'))",
    )

def _dismiss_cookie_banner(page: Page, wait_ms: int = 0) -> None:
    """Closes the cookie consent dialog if present. Prefers 'Reject all'."""
    reject = page.get_by_role("button", name=re.compile(r"reject all", re.I))
    accept = page.get_by_role("button", name=re.compile(r"accept all", re.I))
    either = reject.or_(accept)

    if wait_ms:
        try:
            either.first.wait_for(state="visible", timeout=wait_ms)
        except PlaywrightTimeoutError:
            return
    elif either.count() == 0:
        return

    try:
        button = reject if reject.count() > 0 else accept
        button.first.click(timeout=3000)
        button.first.wait_for(state="hidden", timeout=5000)
        print("[*] Dismissed cookie banner.")
    except PlaywrightTimeoutError:
        print("[!] Cookie banner buttons found but click failed; removing the dialog.")
        page.evaluate(
            """() => document.querySelector('[aria-labelledby="cookie-banner-title"]')?.remove()"""
        )

def _advance_page(page: Page) -> bool:
    """
    Clicks 'Next' and waits for the new list. Returns False only when the button
    is present and disabled (the real last page). Anything unexpected raises.
    """
    next_btn = page.locator('[data-testid="pagination-next"]').first
    try:
        next_btn.wait_for(state="visible", timeout=15000)
    except PlaywrightTimeoutError:
        raise RuntimeError(
            "Next button not found; discovery is NOT complete. Re-run with --resume."
        )
    if next_btn.is_disabled() or next_btn.get_attribute("aria-disabled") == "true":
        return False

    _dismiss_cookie_banner(page)

    prev_page = _current_page_text(page)
    prev_hrefs = _page_user_hrefs(page)

    next_btn.scroll_into_view_if_needed()
    next_btn.click()

    try:
        page.wait_for_function(
            """({ prevPage, prevHrefs }) => {
                const activeEl = document.querySelector('[data-testid="pagination"] [aria-current="true"]');
                const nowPage = activeEl ? activeEl.innerText.trim() : "";
                const seen = new Set(prevHrefs);
                const hasNewLink = Array.from(
                    document.querySelectorAll("a[data-testid='react-link-element'][href^='/users/']")
                ).some((el) => !seen.has(el.getAttribute('href')));
                const pageChanged = !prevPage || nowPage !== prevPage;
                return pageChanged && hasNewLink;
            }""",
            arg={"prevPage": prev_page, "prevHrefs": prev_hrefs},
            timeout=30000,
        )
    except PlaywrightTimeoutError:
        # Don't click again: a late response would make us jump two pages.
        raise RuntimeError("Next page never loaded. Re-run with --resume.")

    time.sleep(random.uniform(0.8, 2.0))
    return True


def _discover_once(
    page: Page,
    limit: int | None = None,
    output_path: str = "data/tigerbook_output.csv",
) -> list[str]:
    """
    Phase 1: Paginate through the directory to collect all unique profile URLs.
    Persists URLs after every page plus the current page number, so --resume
    can pick up where it stopped instead of re-crawling from page 1.
    """
    print("[*] Starting Phase 1: Discovering profile links...")
    out_dir = Path(output_path).parent
    url_checkpoint = out_dir / "discovered_urls.jsonl"
    state_path = out_dir / STATE_FILENAME

    existing_records, seen_urls = load_checkpoint_items(
        url_checkpoint,
        key_fn=lambda rec: rec.get("url") if isinstance(rec, dict) else None,
    )
    ordered_urls: list[str] = [
        str(rec["url"]) for rec in existing_records if isinstance(rec, dict) and rec.get("url")
    ]
    state = _load_discovery_state(state_path)

    if ordered_urls:
        print(f"[*] Loaded {len(ordered_urls)} previously discovered URLs from checkpoint.")
    if limit and len(ordered_urls) >= limit:
        return ordered_urls[:limit]
    if state["complete"]:
        print("[*] Discovery already completed in a previous run; skipping crawl.")
        return ordered_urls

    page.goto("https://tigernet.princeton.edu/people", wait_until="domcontentloaded")
    page.wait_for_load_state("networkidle")
    if "fed.princeton.edu" in page.url:
        raise SessionExpiredError(
            "Redirected to CAS. Delete data/session_state.json and re-run with --resume."
        )

    _dismiss_cookie_banner(page, wait_ms=4000)

    page.wait_for_selector(
        "a[data-testid='react-link-element'][href^='/users/']",
        state="attached",
        timeout=30000,
    )

    # Fast-forward to one page before where we stopped (overlap is deduped).
    target_page = max(1, int(state["last_page"]) - 1)
    page_no = 1
    if target_page > 1:
        print(f"[*] Resuming discovery near page {target_page}...")
        while (_current_page_number(page) or page_no) < target_page:
            if not _advance_page(page):
                print("[!] Could not fast-forward any further; continuing from here.")
                break
            page_no += 1
        page_no = _current_page_number(page) or page_no

    pending_url_batch: list[dict[str, str]] = []
    finished = False

    while True:
        hrefs = page.eval_on_selector_all(
            "a[data-testid='react-link-element']",
            "els => els.map(e => e.getAttribute('href'))",
        )
        page_hrefs = [
            f"https://tigernet.princeton.edu{h}"
            for h in hrefs
            if h and h.startswith("/users/")
        ]

        added = 0
        for full_url in page_hrefs:
            if full_url not in seen_urls:
                seen_urls.add(full_url)
                ordered_urls.append(full_url)
                pending_url_batch.append({"url": full_url})
                added += 1
                if limit and len(ordered_urls) >= limit:
                    break

        # Persist this page's URLs BEFORE recording the page number, so the
        # state file never claims progress that isn't on disk.
        flush_remaining(url_checkpoint, pending_url_batch)
        _save_discovery_state(state_path, page_no, complete=False)
        print(f"[*] Page {page_no}: +{added} new (total unique: {len(ordered_urls)}).")

        if limit and len(ordered_urls) >= limit:
            print(f"[+] Reached user-defined limit of {limit} profiles.")
            break

        if not _advance_page(page):
            print("[*] Reached final page.")
            finished = True
            break
        page_no += 1

    # Only mark complete if we genuinely hit the last page (not limit or stuck).
    _save_discovery_state(state_path, page_no, complete=finished)

    urls_list = ordered_urls[:limit] if limit else ordered_urls
    print(f"[+] Phase 1 complete. Total profiles queued for scraping: {len(urls_list)}")
    return urls_list

def discover_profiles(
    page: Page,
    limit: int | None = None,
    output_path: str = "data/tigerbook_output.csv",
) -> list[str]:
    """
    Runs Phase 1, retrying after page or network errors. Each retry resumes from
    the saved checkpoint. Gives up after repeated failures with no new URLs.
    """
    url_checkpoint = Path(output_path).parent / "discovered_urls.jsonl"
    failures = 0
    saved = len(load_checkpoint_items(url_checkpoint)[0])

    while True:
        try:
            return _discover_once(page, limit=limit, output_path=output_path)
        except (RuntimeError, PlaywrightError) as e:
            now_saved = len(load_checkpoint_items(url_checkpoint)[0])
            if now_saved > saved:
                failures = 0  # progress was made, so start the count over
                saved = now_saved

            if failures >= len(DISCOVERY_RETRY_DELAYS):
                print("[!] Discovery keeps failing. Progress is saved; re-run with --resume.")
                raise

            delay = DISCOVERY_RETRY_DELAYS[failures]
            failures += 1
            print(f"[!] Discovery error: {e}")
            print(f"[*] Retry {failures}/{len(DISCOVERY_RETRY_DELAYS)} in {delay}s...")
            time.sleep(delay)
            try:
                page.goto("about:blank")  # clear a half-loaded or error page
            except PlaywrightError:
                pass

def _scrape_single_profile(page: Page, url: str, idx: int) -> dict:
    """
    Visits a single TigerBook profile page and extracts structured fields
    tailored to TigerBook's React DOM layout into a flat dictionary.
    """
    global _cookie_banner_checked
    response = page.goto(url, wait_until="domcontentloaded", timeout=20000)
    if response is not None and response.status in (429, 503):
        raise RuntimeError(f"HTTP {response.status}: rate limited or unavailable")
    if "fed.princeton.edu" in page.url:
        raise SessionExpiredError(
            "Redirected to CAS. Delete data/session_state.json and re-run with --resume."
        )
    _dismiss_cookie_banner(page, wait_ms=0 if _cookie_banner_checked else 3000)
    _cookie_banner_checked = True
    page.locator("[data-testid='user-profile-layout-container']").first.wait_for(
        state="visible", timeout=10000
    )
    page.locator("h1").first.wait_for(state="visible", timeout=10000)
    try:
        page.locator("[data-testid^='display-attribute-']").first.wait_for(
            state="attached", timeout=10000
        )
    except PlaywrightTimeoutError:
        if page.get_by_text(PRIVATE_TEXT).count() == 0:
            raise  # not marked private, so probably a loading failure
        time.sleep(random.uniform(1.0, 2.5))
        return {
            "profile_url": url,
            "scraped_index": idx,
            "display_name": page.locator("h1").first.inner_text().strip(),
            "profile_status": "private",
        }
    raw_data = page.evaluate(
        r"""() => {
                    const root = document.querySelector('#main-container') || document.body;
                    const extracted = {};
                    
                    const isEmptyOrPlaceholder = (str) => {
                        if (!str) return true;
                        const normalized = str.replace(/\s+/g, ' ').trim().toLowerCase();
                        const isCallToAction =
                            /^add an? (education|experience)\b/.test(normalized) ||
                            normalized.includes('tell us where you');
                        return (
                            !normalized ||
                            isCallToAction ||
                            normalized === 'information not available' ||
                            normalized === '-' ||
                            normalized === '--' ||
                            normalized === 'n/a' ||
                            normalized === 'na' ||
                            normalized === 'none' ||
                            normalized === 'null' ||
                            normalized === 'undefined'
                        );
                    };
                    
                    const addValue = (key, val) => {
                        if (!key || isEmptyOrPlaceholder(val)) return;
                        const cleanKey = key.replace(/:+$/, '').trim();
                        const cleanVal = val.replace(/\s+/g, ' ').trim();
                        if (!cleanKey || isEmptyOrPlaceholder(cleanVal)) return;

                        if (cleanKey in extracted) {
                            const existing = extracted[cleanKey].split(' | ');
                            if (!existing.includes(cleanVal)) {
                                extracted[cleanKey] = `${extracted[cleanKey]} | ${cleanVal}`;
                            }
                        } else {
                            extracted[cleanKey] = cleanVal;
                        }
                    };

                    const formatCardLines = (card) => {
                        // Space out a standalone "at" using the DOM, never by guessing inside words
                        const walker = document.createTreeWalker(card, NodeFilter.SHOW_TEXT);
                        while (walker.nextNode()) {
                            const node = walker.currentNode;
                            if (node.nodeValue.trim() === 'at') node.nodeValue = ' at ';
                        }
                        const rawLines = card.innerText
                            .split('\n')
                            .map((s) => s.replace(/\s+/g, ' ').trim())
                            .filter(Boolean);

                        const formattedParts = [];
                        for (let i = 0; i < rawLines.length; i++) {
                            const line = rawLines[i];

                            if (line.endsWith(':') && i + 1 < rawLines.length) {
                                formattedParts.push(`${line} ${rawLines[i + 1]}`);
                                i++;
                            } else if (line.toLowerCase() === 'at' && formattedParts.length > 0 && i + 1 < rawLines.length) {
                                formattedParts[formattedParts.length - 1] += ` at ${rawLines[i + 1]}`;
                                i++;
                            } else {
                                formattedParts.push(line);
                            }
                        }
                        return formattedParts.join('; ');
                    };

                    const extractCardBlock = (blockSelector, iconSelector, targetField) => {
                        const block = root.querySelector(blockSelector);
                        if (!block) return;

                        const summaries = [];
                        const seenCards = new Set();

                        block.querySelectorAll(iconSelector).forEach((svg) => {
                            let card = svg.parentElement;
                            while (card && card !== block && card.innerText.trim().length === 0) {
                                card = card.parentElement;
                            }
                            if (!card || card === block || seenCards.has(card)) return;
                            seenCards.add(card);

                            const formatted = formatCardLines(card);
                            if (formatted) {
                                summaries.push(formatted);
                            }
                        });

                        if (summaries.length > 0) {
                            addValue(targetField, summaries.join(' | '));
                        }
                    };

                    const h1 = root.querySelector('h1');
                    if (h1 && h1.innerText.trim()) {
                        addValue('display_name', h1.innerText);
                    }

                    const avatar = root.querySelector('img[data-testid="user-profile-avatar"]');
                    if (avatar) {
                        const src = avatar.getAttribute('src') || avatar.currentSrc || '';
                        if (src && !src.startsWith('data:') && !src.includes('/images/missing/')) {
                            addValue('avatar_url', src);
                        }
                    }

                    const header = root.querySelector('[data-testid="profile-header"]');
                    if (header) {
                        header.querySelectorAll('svg').forEach((svg) => {
                            const iconWrapper = svg.parentElement;
                            const labelEl = iconWrapper && iconWrapper.nextElementSibling;
                            const valueEl = labelEl && labelEl.nextElementSibling;
                            if (labelEl && valueEl) {
                                const label = labelEl.innerText.trim();
                                const val = valueEl.innerText.trim();
                                if (label && val && label.length < 40) {
                                    addValue(label, val);
                                }
                            }
                        });
                    }

                    const extractSectionItems = (block) => {
                        if (!block) return;

                        const headingEl = block.querySelector('[data-testid="block-name"] h2, h2');
                        const sectionKey = headingEl ? headingEl.innerText.trim() : '';
                        if (!sectionKey) return;

                        const items = [];
                        const seen = new Set();

                        block.querySelectorAll('[data-testid^="display-attribute-"]').forEach((attrEl) => {
                            if (seen.has(attrEl)) return;
                            seen.add(attrEl);

                            const row = attrEl.parentElement;
                            let label = '';
                            if (row) {
                                const labelDiv = Array.from(row.querySelectorAll('div')).find((d) => {
                                    const t = d.innerText.trim();
return d.tagName === 'DIV' && d.children.length === 0 && /:\s*$/.test(t) && t.length < 60;                                });
                                if (labelDiv) {
                                    label = labelDiv.innerText.trim().replace(/\s*:\s*$/, ':');
                                }
                            }

                            const val = attrEl.innerText.replace(/\s+/g, ' ').trim();
                            if (isEmptyOrPlaceholder(val)) return;

                            items.push(label ? `${label} ${val}` : val);
                        });

                        if (items.length > 0) {
                            addValue(sectionKey, items.join(' | '));
                        }
                    };
                    
                    extractCardBlock('#block-experiences-experience', 'svg[data-icon="briefcase"]', 'experience');
                    extractCardBlock('#block-educations-education', 'svg[data-icon="graduation-cap"]', 'education');

                    const handledBlocks = new Set([
                        root.querySelector('#block-experiences-experience'),
                        root.querySelector('#block-educations-education'),
                    ].filter(Boolean));

                    root.querySelectorAll('[data-testid^="block-"]').forEach((block) => {
                        const title = block.querySelector('[data-testid="block-name"] h2, h2')?.innerText?.trim().toLowerCase() || '';
                        if (title.includes('alumni') && title.includes('activit')) {
                            extractSectionItems(block);
                            handledBlocks.add(block);
                        }
                    });

                    root.querySelectorAll('[data-testid^="display-attribute-"]').forEach((attrEl) => {
                        const parentBlock = attrEl.closest('[data-testid^="block-"]');
                        if (
                            attrEl.matches('[data-testid="display-attribute-email"]') ||
                            attrEl.matches('[data-testid="display-attribute-map"]') ||
                            (parentBlock && handledBlocks.has(parentBlock))
                        ) {
                            return;
                        }

                        const blockBoundary = attrEl.closest('[data-testid^="block-"]');
                        const isLeafColonLabel = (el) => {
                            const t = el.innerText.trim();
                            return el.tagName === 'DIV' && el.children.length === 0 && t.endsWith(':') && t.length < 60;
                        };

                        let labelText = '';

                        // 1. Check the attribute's own immediate row first
                        const immediateRow = attrEl.parentElement;
                        if (immediateRow) {
                            const localLabels = Array.from(immediateRow.querySelectorAll('div')).filter(isLeafColonLabel);
                            if (localLabels.length === 1) {
                                labelText = localLabels[0].innerText.trim();
                            }
                        }

                        // 2. Otherwise walk up only within the same block/row wrapper, stopping before crossing into sibling rows
                        if (!labelText) {
                            let ancestor = immediateRow ? immediateRow.parentElement : attrEl.parentElement;
                            for (let depth = 0; depth < 3 && ancestor; depth++) {
                                if (blockBoundary && ancestor === blockBoundary) {
                                    break;
                                }
                                const candidates = Array.from(ancestor.querySelectorAll('div')).filter(isLeafColonLabel);
                                if (candidates.length === 1) {
                                    labelText = candidates[0].innerText.trim();
                                    break;
                                }
                                if (candidates.length > 1) {
                                    break;
                                }
                                ancestor = ancestor.parentElement;
                            }
                        }

                        const heading = parentBlock
                            ?.querySelector('[data-testid="block-name"] h2, h2')
                            ?.innerText.trim() || '';
                        const name = labelText ||
                            attrEl.getAttribute('data-testid').replace('display-attribute-', '');
                        addValue(`${heading} ${name}`.trim(), attrEl.innerText);
                    });

                    // Sections made of free text, with no display-attribute elements
                    root.querySelectorAll('[data-testid^="block-"]:not([data-testid="block-name"])').forEach((block) => {
                        if ([...handledBlocks].some((h) => h.contains(block))) return;
                        if (block.querySelector('[data-testid^="display-attribute-"]')) return;
                        const headingEl = block.querySelector('[data-testid="block-name"] h2, h2');
                        if (!headingEl) return;
                        const heading = headingEl.innerText.trim();
                        addValue(heading, block.innerText.replace(headingEl.innerText, ''));
                    });

                    const emailRows = Array.from(root.querySelectorAll('[data-testid="display-attribute-email"]'));
                    const emails = [];
                    emailRows.forEach((el) => {
                        const link = el.querySelector('a[href^="mailto:"]');
                        const email = link
                            ? link.getAttribute('href').replace(/^mailto:/i, '').split('?')[0].trim()
                            : el.innerText.trim();
                        if (email) {
                            emails.push(email);
                            const rowContainer = el.parentElement;
                            if (rowContainer && rowContainer.querySelector('svg[data-icon="circle-star"]')) {
                                addValue('primary_email', email);
                            }
                        }
                    });
                    if (emails.length > 0) {
                        addValue('emails', Array.from(new Set(emails)).join(' | '));
                    }

                    return extracted;
                }"""
    )

    if not raw_data.get("display_name"):
        raise RuntimeError("No name on page; profile probably had not finished loading")

    profile_dict: dict[str, object] = {
        "profile_url": url,
        "scraped_index": idx,
    }

    for key, val in raw_data.items():
        norm_key = _normalize_key(key)
        if not norm_key or norm_key in {"profile_url", "scraped_index"}:
            continue

        cleaned_val = "" if val is None else re.sub(r"\s+", " ", str(val)).strip()

        if cleaned_val and _normalize_key(cleaned_val) == norm_key:
            continue

        if norm_key in profile_dict and profile_dict[norm_key] != cleaned_val:
            if cleaned_val and cleaned_val not in str(profile_dict[norm_key]):
                profile_dict[norm_key] = f"{profile_dict[norm_key]} | {cleaned_val}"
        else:
            profile_dict[norm_key] = cleaned_val

    time.sleep(random.uniform(1.0, 2.5))
    return profile_dict

def _natural_sort_key(col_name: str) -> list[int | str]:
    parts = re.split(r"(\d+)", col_name)
    return [int(part) if part.isdigit() else part.lower() for part in parts]

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

def _csv_safe(value: str) -> str:
    """Prevent spreadsheet apps from treating text as a formula."""
    return "'" + value if value.startswith(_FORMULA_PREFIXES) else value

def scrape_profiles_data(
    page: Page,
    profile_urls: list[str],
    output_path: str,
    checkpoint_interval: int = 50,
) -> None:
    """
    Phase 2: Visit each profile URL, checkpoint every `checkpoint_interval` profiles,
    retry failed profiles, export `Inaccessible_Profiles.csv` if any still fail,
    and write the unified UTF-8 CSV.
    """
    print("[*] Starting Phase 2: Extracting deep profile details...")

    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_path = output_file.parent / "checkpoint_profiles.jsonl"

    _, already_scraped_urls = load_checkpoint_items(checkpoint_path)
    if already_scraped_urls:
        print(
            f"[*] Resuming from checkpoint: {len(already_scraped_urls)} profiles already saved."
        )

    pending_batch: list[dict] = []
    failed_attempts: list[tuple[str, int, str]] = []
    newly_saved_count = 0
    consecutive_failures = 0

    try:
        for idx, url in enumerate(profile_urls, 1):
            if url in already_scraped_urls:
                continue

            try:
                profile_dict = _scrape_single_profile(page, url, idx)
                pending_batch.append(profile_dict)
                already_scraped_urls.add(url)
                newly_saved_count += 1
                consecutive_failures = 0

                flush_if_due(
                    checkpoint_path,
                    pending_batch,
                    interval=checkpoint_interval,
                    on_flush=lambda n: print(
                        f"[+] Phase 2 checkpoint saved (+{n} profiles; {newly_saved_count} new this run)."
                    ),
                )

            except SessionExpiredError:
                raise
            except Exception as e:
                print(f"[!] Error scraping profile {url}: {e}")
                failed_attempts.append((url, idx, str(e)))
                consecutive_failures += 1
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    raise RuntimeError(
                        f"{MAX_CONSECUTIVE_FAILURES} consecutive failures; stopping. "
                        "Progress is saved. Re-run with --resume."
                    ) from e
                time.sleep(min(60, 5 * 2 ** (consecutive_failures - 1)))
    finally:
        # Runs on normal exit, errors and Ctrl+C, so no batch is ever lost.
        flush_remaining(
            checkpoint_path,
            pending_batch,
            on_flush=lambda n: print(
                f"[+] Phase 2 final checkpoint flushed (+{n} profiles; {newly_saved_count} new this run)."
            ),
        )

    still_failed: list[dict] = []
    if failed_attempts:
        print(
            f"\n[!] Encountered {len(failed_attempts)} failed profiles. Initiating retry pass..."
        )
        retry_batch: list[dict] = []

        try:
            for url, idx, original_error in failed_attempts:
                if url in already_scraped_urls:
                    continue
                print(f"[*] Retrying profile: {url}...")
                try:
                    time.sleep(2.0)
                    profile_dict = _scrape_single_profile(page, url, idx)
                    retry_batch.append(profile_dict)
                    already_scraped_urls.add(url)
                    print(f"[+] Retry successful for: {url}")

                    flush_if_due(
                        checkpoint_path,
                        retry_batch,
                        interval=checkpoint_interval,
                        on_flush=lambda n: print(f"[+] Retry checkpoint saved (+{n} profiles)."),
                    )

                except SessionExpiredError:
                    raise
                except Exception as retry_error:
                    print(f"[!] Retry failed for {url}: {retry_error}")
                    still_failed.append(
                        {
                            "profile_url": url,
                            "scraped_index": idx,
                            "initial_error": original_error,
                            "retry_error": str(retry_error),
                        }
                    )
        finally:
            # Always persist successful retries, even on Ctrl+C or a session expiry.
            flush_remaining(
                checkpoint_path,
                retry_batch,
                on_flush=lambda n: print(f"[+] Retry final checkpoint flushed (+{n} profiles)."),
            )
    else:
        print("[+] First pass completed with 0 errors!")

    all_profiles_data, _ = load_checkpoint_items(checkpoint_path)
    all_profiles_data = list(
        {row.get("profile_url"): row for row in all_profiles_data}.values()
    )

    own_url = profile_urls[0]
    all_profiles_data = [r for r in all_profiles_data if r.get("profile_url") != own_url]

    all_keys: set[str] = {"profile_url", "scraped_index"}
    for row in all_profiles_data:
        row.pop("contact_map", None)  # map copyright text, not profile data
        all_keys.update(row.keys())

    pinned_cols = ("display_name", "profile_url")
    priority_cols = [c for c in pinned_cols if c in all_keys]
    remaining_cols = sorted(
        (c for c in all_keys if c not in pinned_cols),
        key=_natural_sort_key,
    )
    fieldnames = priority_cols + remaining_cols
    print(f"\n[*] Writing {len(all_profiles_data)} profiles to {output_path}...")

    with open(output_file, mode="w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in all_profiles_data:
            cleaned_row = {
                k: _csv_safe("" if row.get(k) is None else str(row.get(k)))
                for k in fieldnames
            }
            writer.writerow(cleaned_row)

    print(f"[+] Successfully exported valid profiles to {output_path}")

    if still_failed:
        inaccessible_path = output_file.parent / "Inaccessible_Profiles.csv"
        print(
            f"[!] Exporting {len(still_failed)} permanently inaccessible profiles to {inaccessible_path}..."
        )
        with open(inaccessible_path, mode="w", encoding="utf-8", newline="") as f:
            err_fields = ["profile_url", "scraped_index", "initial_error", "retry_error"]
            writer = csv.DictWriter(f, fieldnames=err_fields)
            writer.writeheader()
            for row in still_failed:
                writer.writerow(row)
        print(f"[+] Inaccessible profiles log saved to {inaccessible_path}")
    else:
        print("[+] Zero inaccessible profiles! All retries succeeded.")

