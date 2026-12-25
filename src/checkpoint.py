import json
from pathlib import Path
from typing import Callable, Iterable, TypeVar
from datetime import datetime

T = TypeVar("T")


def prepare_checkpoint(checkpoint_path: Path, resume: bool, label: str = "checkpoint") -> None:
    """
    Deletes an existing checkpoint file on a fresh run (default),
    or preserves it when `resume=True`.
    """
    if resume:
        if checkpoint_path.exists():
            print(f"[*] --resume specified: keeping {label} at {checkpoint_path}")
        else:
            print(
                f"[*] --resume specified: no {label} found at {checkpoint_path}; starting fresh."
            )
        return

    if checkpoint_path.exists():
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup = checkpoint_path.with_name(
            f"{checkpoint_path.stem}.{stamp}.bak{checkpoint_path.suffix}"
        )
        checkpoint_path.replace(backup)
        print(f"[*] Fresh run (default): moved existing {label} to {backup}")
    else:
        print(f"[*] Fresh run (default): no existing {label} at {checkpoint_path}")

def _ensure_trailing_newline(path: Path) -> None:
    """If a previous run died mid-write, terminate the partial line first."""
    if path.exists() and path.stat().st_size > 0:
        with open(path, mode="rb+") as f:
            f.seek(-1, 2)
            if f.read(1) != b"\n":
                f.write(b"\n")

def append_checkpoint_batch(checkpoint_path: Path, batch: list[T]) -> None:
    """Appends a batch of items (one JSON object per line) to `checkpoint_path` and clears `batch`."""
    if not batch:
        return
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_trailing_newline(checkpoint_path)
    with open(checkpoint_path, mode="a", encoding="utf-8") as f:
        for item in batch:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    batch.clear()


def load_checkpoint_items(
    checkpoint_path: Path,
    key_fn: Callable[[T], str | None] | None = None,
) -> tuple[list[T], set[str]]:
    """
    Loads previously checkpointed items from a JSONL file.
    Returns `(items, seen_keys)` where `seen_keys` tracks unique identifiers
    (defaulting to `item["profile_url"]` if present and `key_fn` is None).
    """
    items: list[T] = []
    seen_keys: set[str] = set()

    if not checkpoint_path.exists():
        return items, seen_keys

    with open(checkpoint_path, mode="r", encoding="utf-8", errors="replace") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                record: T = json.loads(line)
            except json.JSONDecodeError:
                print(f"[!] Skipping malformed line {line_no} in {checkpoint_path}")
                continue
            items.append(record)

            if key_fn is not None:
                k = key_fn(record)
            elif isinstance(record, dict) and record.get("profile_url"):
                k = str(record["profile_url"])
            else:
                k = None

            if k:
                seen_keys.add(k)

    return items, seen_keys


def flush_if_due(
    checkpoint_path: Path,
    pending_batch: list[T],
    interval: int,
    on_flush: Callable[[int], None] | None = None,
) -> None:
    """Flushes `pending_batch` to disk once it reaches `interval` items."""
    if len(pending_batch) >= interval:
        flushed_count = len(pending_batch)
        append_checkpoint_batch(checkpoint_path, pending_batch)
        if on_flush is not None:
            on_flush(flushed_count)


def flush_remaining(
    checkpoint_path: Path,
    pending_batch: list[T],
    on_flush: Callable[[int], None] | None = None,
) -> None:
    """Flushes any leftover items in `pending_batch` at the end of a phase."""
    if pending_batch:
        flushed_count = len(pending_batch)
        append_checkpoint_batch(checkpoint_path, pending_batch)
        if on_flush is not None:
            on_flush(flushed_count)


def iter_unseen(items: Iterable[T], seen_keys: set[str], key_fn: Callable[[T], str]):
    """Yields items whose key has not yet been recorded in `seen_keys`."""
    for item in items:
        k = key_fn(item)
        if k not in seen_keys:
            yield item
