"""Sync books.json with Goodreads shelves.

Goodreads removed the shelf RSS feeds (404 since Nov 2026) and put the shelf
pages behind sign-in. The embeddable shelf widgets are still public, so this
reads those instead:

  grid_widget    up to 200 books: full title, cover, review id (no author)
  custom_widget  up to 100 books: the same plus author and star rating

Neither widget carries the date read or the page count, so books.json is now
the store of record and this script merges into it rather than rewriting it:

  * a book already in books.json keeps its saved date and page count;
  * a new book gets its page count from Goodreads' public title search, and
    its read date is the day this script first saw it on the read shelf
    (marked "readAtApprox": true), since the real date is no longer public.
"""

import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import format_datetime

USER_ID = "154870940"
BASE = "https://www.goodreads.com"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
GRID_MAX = 200
CUSTOM_MAX = 100

# Goodreads caches a widget response per widget_id and then ignores the other
# parameters, so every request needs an id of its own.
_widget_id = int(time.time())


def http_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def fetch_widget(kind, **params):
    """Return the HTML a shelf widget would write into the page."""
    global _widget_id
    _widget_id += 1
    params["widget_id"] = _widget_id
    url = f"{BASE}/review/{kind}/{USER_ID}?{urllib.parse.urlencode(params)}"
    js = http_get(url).decode("utf-8")
    if "widget_code" not in js:
        raise RuntimeError(f"{kind} did not return widget code")
    # The HTML sits in a JS string literal: undo its backslash escapes.
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) == "n" else m.group(1), js)


BOOK_ANCHOR = re.compile(
    r'<a title="([^"]*)"[^>]*href="https://www\.goodreads\.com/review/show/(\d+)[^"]*">'
    r'\s*<img[^>]*src="([^"]*)"'
)


def fetch_shelf_counts():
    """Shelf sizes from the public profile page, e.g. {"read": 201}.

    The widgets say nothing about how many books a shelf holds, so this is
    what tells a complete response from a truncated one.
    """
    page = http_get(f"{BASE}/user/show/{USER_ID}").decode("utf-8", "replace")
    counts = {}
    for m in re.finditer(r'shelf=([\w-]+)[^"]*"[^>]*>\s*[\w-]+\s*(?:&lrm;|\u200e)?\s*\((\d+)\)', page):
        counts[m.group(1)] = int(m.group(2))
    for shelf in ("read", "currently-reading"):
        if shelf not in counts:
            sys.exit(f"No '{shelf}' count on the Goodreads profile page; leaving books.json alone.")
    return counts


def expect_books(books, expected, what):
    """Stop before books.json is touched if a widget came back short."""
    ids = {b["id"] for b in books}
    if len(books) != expected or len(ids) != len(books):
        sys.exit(f"{what}: expected {expected} books, got {len(books)} "
                 f"({len(ids)} distinct); leaving books.json alone.")


def parse_anchor(m):
    cover = m.group(3)
    book_id = re.search(r"/(\d+)\.[^/]*$", cover)
    return {
        "id": m.group(2),
        "title": html.unescape(m.group(1)).strip(),
        # Drop the size suffix (._SX98_) to get the full-size cover.
        "coverUrl": re.sub(r"\._[A-Z]{2}\d+_(?=\.\w+$)", "", cover) if "nophoto" not in cover else "",
        "bookId": book_id.group(1) if book_id and "nophoto" not in cover else None,
    }


def fetch_grid(shelf, order):
    code = fetch_widget("grid_widget", shelf=shelf, sort="date_read", order=order,
                        num_books=GRID_MAX, cover_size="medium")
    return [parse_anchor(m) for m in BOOK_ANCHOR.finditer(code)]


def fetch_custom(shelf, sort, order):
    code = fetch_widget("custom_widget", shelf=shelf, sort=sort, order=order,
                        num_books=CUSTOM_MAX, show_author=1, show_cover=1,
                        show_rating=1, show_title=1)
    books = []
    for chunk in re.split(r'<div class="gr_custom_each_container_\d+">', code)[1:]:
        m = BOOK_ANCHOR.search(chunk)
        if not m:
            continue
        book = parse_anchor(m)
        author = re.search(r'gr_custom_author_\d+">\s*by\s*<a[^>]*>(.*?)</a>', chunk, re.S)
        book["author"] = html.unescape(author.group(1)).strip() if author else ""
        book["rating"] = chunk.count("star_active.png")
        books.append(book)
    return books


def lookup_book(title, author, book_id):
    """Page count (and author) from Goodreads' public title search."""
    bare = re.sub(r"\s*\([^)]*\)\s*$", "", title)
    query = urllib.parse.urlencode({"format": "json", "q": f"{bare} {author}".strip()})
    try:
        results = json.loads(http_get(f"{BASE}/book/auto_complete?{query}"))
    except Exception as e:
        print(f"  Lookup failed for {title}: {e}")
        return {}
    match = next((r for r in results if r.get("bookId") == book_id), None) or next(
        (r for r in results if r.get("bookTitleBare", "").lower() == bare.lower()), None)
    if not match:
        return {}
    return {"pages": match.get("numPages") or 0,
            "author": (match.get("author") or {}).get("name", "")}


def entry_id(book):
    if book.get("id"):
        return book["id"]
    m = re.search(r"/review/show/(\d+)", book.get("link", "")) or re.search(
        r"covers/(\d+)\.", book.get("cover", ""))
    return m.group(1) if m else None


def merge(seen, old, details):
    """Saved entry if there is one, refreshed with what the widgets show."""
    book = dict(old) if old else {
        "title": seen["title"], "author": "", "cover": "", "pages": 0,
        "rating": 0, "link": "", "readAt": None,
    }
    book["id"] = seen["id"]
    info = details.get(seen["id"])
    if info:
        book["rating"] = info["rating"]
        book["author"] = book["author"] or info["author"]
    if not book["author"] or not book["pages"]:
        found = lookup_book(seen["title"], book["author"], seen["bookId"])
        book["author"] = book["author"] or found.get("author", "")
        book["pages"] = book["pages"] or found.get("pages", 0)
        time.sleep(0.5)
    # Review pages now need a Goodreads sign-in; book pages are public.
    if seen["bookId"]:
        book["link"] = f"{BASE}/book/show/{seen['bookId']}"
    elif not book["link"]:
        book["link"] = f"{BASE}/review/show/{seen['id']}"
    if not book["cover"].startswith("covers/"):
        book["cover"] = seen["coverUrl"]
    return book


def date_new_books(read, known_ids):
    """Give books new to the read shelf a read date.

    The shelf is sorted newest first, so a new book above every book we
    already knew was finished since the last run: stamp it today. One that
    lands among older books takes the date of the next older one, and one
    among the undated books stays undated.
    """
    today = format_datetime(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0))
    seen_known = False
    for i, book in enumerate(read):
        if book["id"] in known_ids:
            seen_known = True
            continue
        older = next((b for b in read[i + 1:] if b["id"] in known_ids), None)
        if older and older["readAt"]:
            book["readAt"] = older["readAt"] if seen_known else today
            book["readAtApprox"] = True


def download_covers(books):
    os.makedirs("covers", exist_ok=True)
    for book in books:
        if not book["cover"] or book["cover"].startswith("covers/"):
            continue
        local_path = f"covers/{book['id']}.jpg"
        if not os.path.exists(local_path):
            try:
                data = http_get(book["cover"])
                with open(local_path, "wb") as f:
                    f.write(data)
            except Exception as e:
                # Keep the remote Goodreads URL as a fallback
                print(f"  Failed to download cover for {book['title']}: {e}")
                continue
        book["cover"] = local_path


def main():
    with open("books.json", encoding="utf-8") as f:
        saved = json.load(f)
    saved_read = {entry_id(b): b for b in saved["read"]}
    # A book saved on both shelves keeps its read-shelf entry (it has the date).
    saved_any = {entry_id(b): b for b in saved["currentlyReading"]}
    saved_any.update(saved_read)

    counts = fetch_shelf_counts()
    n_read = counts["read"]
    if n_read < len(saved_read) / 2:
        sys.exit(f"Read shelf shrank from {len(saved_read)} to {n_read} books; "
                 "leaving books.json alone.")

    # Read shelf, newest first. The grid stops at 200 books, so a bigger
    # shelf is read from the other end as well.
    shelf = fetch_grid("read", "d")
    expect_books(shelf, min(n_read, GRID_MAX), "Read shelf, newest first")
    if n_read > GRID_MAX:
        oldest = fetch_grid("read", "a")
        expect_books(oldest, GRID_MAX, "Read shelf, oldest first")
        have = {b["id"] for b in shelf}
        tail = [b for b in reversed(oldest) if b["id"] not in have]
        have |= {b["id"] for b in tail}
        middle = []
        if len(have) < n_read:
            # Past 400 books the middle of the shelf is out of the widgets'
            # reach. Keep what books.json has for it, but only if that
            # accounts for the shelf exactly: otherwise a book was added to
            # or removed from the part we cannot see.
            middle = [{"id": i, "title": b["title"], "coverUrl": "", "bookId": None}
                      for i, b in saved_read.items() if i not in have]
        if len(have) + len(middle) != n_read:
            sys.exit(f"Read shelf has {n_read} books but the widgets and books.json "
                     f"account for {len(have) + len(middle)}; leaving books.json alone.")
        shelf += middle + tail

    details = {b["id"]: b for b in fetch_custom("read", "date_read", "d")}
    if len(shelf) > CUSTOM_MAX:
        for b in fetch_custom("read", "date_read", "a"):
            details.setdefault(b["id"], b)
    reading_now = fetch_custom("currently-reading", "date_added", "d")
    expect_books(reading_now, min(counts["currently-reading"], CUSTOM_MAX), "Currently-reading shelf")
    # If Goodreads shows a book on both shelves mid-update, it counts as read.
    on_read_shelf = {b["id"] for b in shelf}
    reading_now = [b for b in reading_now if b["id"] not in on_read_shelf]
    details.update({b["id"]: b for b in reading_now})

    read = [merge(b, saved_any.get(b["id"]), details) for b in shelf]
    date_new_books(read, set(saved_read))
    currently_reading = [merge(b, saved_any.get(b["id"]), details) for b in reading_now]
    for book in currently_reading:
        book["readAt"] = None
        book.pop("readAtApprox", None)

    new = [b["title"] for b in read if b["id"] not in saved_read]
    print(f"{len(currently_reading)} currently reading, {len(read)} read "
          f"({len(new)} new: {', '.join(new) or 'none'})")
    download_covers(currently_reading + read)
    with open("books.json.tmp", "w", encoding="utf-8") as f:
        json.dump({"currentlyReading": currently_reading, "read": read}, f,
                  indent=2, ensure_ascii=False)
    os.replace("books.json.tmp", "books.json")


if __name__ == "__main__":
    main()
