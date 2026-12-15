"""Sync books.json with Goodreads shelves.

Goodreads removed the shelf RSS feeds (404 since Nov 2026) and put the shelf,
review and profile pages behind sign-in or a bot challenge. The embeddable
widgets are still public (they have to load on other people's sites), so
this reads only those:

  grid_widget         up to 200 books: full title, cover, review id
  custom_widget       up to 100 books: the same plus author and star rating
  user_update_widget  recent activity, with the day each book was rated

The shelf widgets carry no read date or page count and cannot page past
their limit, so books.json is the store of record and this script adds to
it rather than rebuilding it:

  * a book already in books.json keeps its saved date and page count, and
    stays even when the widgets no longer reach it;
  * a new book gets its page count from Goodreads' public title search and
    its read date from the activity widget. If it is not there, the date is
    a stand-in and the entry records the day it was first seen ("firstSeen")
    until the activity widget supplies the real one;
  * a saved book is dropped only when the widgets show it is gone: it is
    missing although books that sort after it are still listed.
"""

import bisect
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime

USER_ID = "154870940"
BASE = "https://www.goodreads.com"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
GRID_MAX = 200
CUSTOM_MAX = 100
# More removals than this in one run means the widgets changed, not the shelf.
MAX_REMOVALS = 5

# Goodreads caches a widget response per widget_id and then ignores the other
# parameters, so every request needs an id of its own.
_widget_id = int(time.time())


def http_get(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                # 202 with an empty body is the bot challenge, not content.
                if resp.status != 200 or not body:
                    raise RuntimeError(f"HTTP {resp.status}, {len(body)} bytes")
                return body
        except Exception:
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))


def fetch_widget(kind, shelf, **params):
    """Return the HTML a shelf widget would write into the page."""
    global _widget_id
    _widget_id += 1
    params.update(shelf=shelf, widget_id=_widget_id)
    url = f"{BASE}/review/{kind}/{USER_ID}?{urllib.parse.urlencode(params)}"
    js = http_get(url).decode("utf-8")
    # A whole response ends by writing the widget into the page, and its
    # heading links to the shelf it lists.
    if "var widget_code" not in js or "document.write(widget_code)" not in js:
        raise RuntimeError(f"{kind} for {shelf}: response is not a complete widget")
    if f"shelf={shelf}&amp;" not in js:
        raise RuntimeError(f"{kind}: response is not for the {shelf} shelf")
    # The HTML sits in a JS string literal: undo its backslash escapes.
    return re.sub(r"\\(.)", lambda m: "\n" if m.group(1) == "n" else m.group(1), js)


BOOK_ANCHOR = re.compile(
    r'<a title="([^"]*)"[^>]*href="https://www\.goodreads\.com/review/show/(\d+)[^"]*">'
    r'\s*<img[^>]*src="([^"]*)"'
)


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


def check_parse(books, code, marker, what):
    """Every book the widget lists must have parsed, each exactly once.

    A book that fails to parse would look like one removed from the shelf,
    so count the books three other ways: by their container's class name,
    by the distinct review links and by the distinct cover images.
    """
    listed = max(code.count(marker),
                 len(set(re.findall(r"/review/show/(\d+)", code))),
                 len(set(re.findall(r"goodreads\.com/books/[^\"']+", code))))
    if len(books) != listed or len({b["id"] for b in books}) != len(books):
        sys.exit(f"{what}: widget lists {listed} books but {len(books)} parsed "
                 f"({len({b['id'] for b in books})} distinct); leaving books.json alone.")


def fetch_grid(shelf, order):
    code = fetch_widget("grid_widget", shelf, sort="date_read", order=order,
                        num_books=GRID_MAX, cover_size="medium")
    books = [parse_anchor(m) for m in BOOK_ANCHOR.finditer(code)]
    check_parse(books, code, "gr_grid_book_container", f"{shelf} grid ({order})")
    return books


def fetch_custom(shelf, sort, order):
    code = fetch_widget("custom_widget", shelf, sort=sort, order=order,
                        num_books=CUSTOM_MAX, show_author=1, show_cover=1,
                        show_rating=1, show_title=1)
    chunks = re.split(r'<div class="gr_custom_each_container_\d+">', code)[1:]
    books = []
    for chunk in chunks:
        m = BOOK_ANCHOR.search(chunk)
        if not m:
            continue
        book = parse_anchor(m)
        author = re.search(r'gr_custom_author_\d+">\s*by\s*<a[^>]*>(.*?)</a>', chunk, re.S)
        book["author"] = html.unescape(author.group(1)).strip() if author else ""
        book["rating"] = chunk.count("star_active.png")
        books.append(book)
    check_parse(books, code, "gr_custom_each_container_", f"{shelf} list ({order})")
    return books


def fetch_finish_dates():
    """Map Goodreads book id -> day it was rated or finished, from recent activity.

    Best effort: the shelf sync works without it, so any failure here just
    means new books are dated the day they are first seen.
    """
    try:
        page = http_get(f"{BASE}/widgets/user_update_widget?"
                        f"num_updates=30&user={USER_ID}&width=250&height=400").decode("utf-8")
    except Exception as e:
        print(f"  No activity widget ({e}); dating new books by first sight.")
        return {}
    now = datetime.now(timezone.utc)
    dates, day = {}, None
    for update in re.split(r'<div class="update\b', page)[1:]:
        # Updates on the same day as the one above carry no date of their own.
        stamp = re.search(r"<p>\s*([A-Z][a-z]+ \d{1,2})\s*</p>", update)
        if stamp:
            try:
                day = datetime.strptime(f"{stamp.group(1)} {now.year}", "%B %d %Y").replace(tzinfo=timezone.utc)
            except ValueError:
                day = None
            # The widget gives no year: take the latest such day not in the future.
            if day and day > now + timedelta(days=1):
                day = day.replace(year=day.year - 1)
        # A rating or a finish, followed directly by markup: "has read 50%"
        # and other progress notes do not count.
        action = re.search(r'class="updateAction">\s*(rated a book|finished reading|has read|read)\s*<', update)
        book = re.search(r'class="bookTitle"[^>]*href="/book/show/(\d+)', update)
        if day and action and book:
            dates.setdefault(book.group(1), format_datetime(day))
    return dates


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


def book_id_of(book):
    m = re.search(r"/book/show/(\d+)", book.get("link", ""))
    return m.group(1) if m else None


def read_day(book):
    """Sort key for the read shelf: undated books sort before every date."""
    if not book.get("readAt"):
        return float("-inf")
    return parsedate_to_datetime(book["readAt"]).timestamp()


def in_saved_order(ids, position):
    """The largest subset of `ids` still in the order books.json has them.

    A book whose read date was edited on Goodreads jumps to a new place on
    the shelf while its saved date stays as it was; such a book says nothing
    reliable about its new neighbours, so it is left out.
    """
    seq = [i for i in ids if i in position]
    tails, prev = [], {}
    for i in seq:
        k = bisect.bisect_left([position[t] for t in tails], position[i])
        prev[i] = tails[k - 1] if k else None
        tails[k:k + 1] = [i]
    kept, i = set(), tails[-1] if tails else None
    while i is not None:
        kept.add(i)
        i = prev[i]
    return kept


def find_removed(saved_read, newest, oldest):
    """Ids of saved books that have left the read shelf.

    `newest` is the top of the shelf and `oldest` the bottom, both listed
    newest first and each at most 200 books, so a saved book in neither may
    simply sit between them. It is gone only if a book that was below it,
    with a strictly earlier date, is still in `newest` (the top of the shelf
    has no gaps), or one that was above it, with a strictly later date, is
    still in `oldest`. Asking for both position and date keeps a reshuffle
    of same-day books, or a response cut short, from looking like a removal.
    """
    order = list(saved_read)
    position = {i: n for n, i in enumerate(order)}
    keys = [read_day(saved_read[i]) for i in order]
    top = in_saved_order([b["id"] for b in newest], position)
    bottom = in_saved_order([b["id"] for b in oldest], position)
    listed = {b["id"] for b in newest} | {b["id"] for b in oldest}
    removed = set()
    for n, book in enumerate(order):
        if book in listed:
            continue
        below = any(order[k] in top and keys[k] < keys[n] for k in range(n + 1, len(order)))
        above = any(order[k] in bottom and keys[k] > keys[n] for k in range(n))
        if below or above:
            removed.add(book)
    return removed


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


def date_books(read, known_ids, finished):
    """Give books new to the read shelf a read date.

    The day Goodreads' activity widget shows the book rated or finished is
    used when there is one. Otherwise the date is a stand-in: the shelf is
    sorted newest first, so a new book above every book we already knew was
    finished since the last run and gets today; one that lands among known
    books gets the date of the one just above it; one among the undated
    books stays undated. A stand-in is marked by "firstSeen", the day the
    book turned up, and is replaced once the activity widget shows a day
    for it that fits: no earlier than the book below, no later than
    firstSeen (a rating added afterwards is not the finish).
    """
    today = format_datetime(datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0))
    day = parsedate_to_datetime
    newer = None  # nearest dated known book above
    for i, book in enumerate(read):
        known = book["id"] in known_ids
        older = next((b for b in read[i + 1:] if b["id"] in known_ids), None)
        floor = older["readAt"] if older else None
        shown = finished.get(book_id_of(book))
        if shown and floor and day(shown) < day(floor):
            shown = None
        if known:
            if shown and book.get("firstSeen") and day(shown) <= day(book["firstSeen"]):
                book["readAt"] = shown
                del book["firstSeen"]
            newer = book["readAt"] or newer
        elif shown:
            book["readAt"] = shown
        elif floor:
            book["readAt"] = newer or today
            book["firstSeen"] = today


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

    # The read shelf from both ends: newest first, and oldest first.
    newest = fetch_grid("read", "d")
    if not newest:
        sys.exit("Goodreads returned an empty read shelf; leaving books.json alone.")
    oldest = fetch_grid("read", "a")
    newest_ids = {b["id"] for b in newest}
    oldest_ids = {b["id"] for b in oldest}

    reading_now = fetch_custom("currently-reading", "date_added", "d")
    # If Goodreads shows a book on both shelves mid-update, it counts as read.
    reading_now = [b for b in reading_now if b["id"] not in newest_ids | oldest_ids]

    removed = find_removed(saved_read, newest, list(reversed(oldest)))
    # A saved book the read widgets do not reach has moved back if it is
    # now listed as being read.
    removed |= {b["id"] for b in reading_now if b["id"] in saved_read}
    if len(removed) > MAX_REMOVALS:
        sys.exit(f"{len(removed)} saved books look removed from the read shelf, "
                 f"more than {MAX_REMOVALS} at once; leaving books.json alone.")

    details = {b["id"]: b for b in fetch_custom("read", "date_read", "d")}
    for b in fetch_custom("read", "date_read", "a"):
        details.setdefault(b["id"], b)
    details.update({b["id"]: b for b in reading_now})

    # Newest first: the top of the shelf, then saved books the widgets do
    # not reach, then the bottom of the shelf.
    read = [merge(b, saved_any.get(b["id"]), details) for b in newest]
    read += [dict(b, id=i) for i, b in saved_read.items()
             if i not in newest_ids | oldest_ids | removed]
    read += [merge(b, saved_any.get(b["id"]), details)
             for b in reversed(oldest) if b["id"] not in newest_ids]
    date_books(read, set(saved_read), fetch_finish_dates())

    currently_reading = [merge(b, saved_any.get(b["id"]), details) for b in reading_now]
    for book in currently_reading:
        book["readAt"] = None
        book.pop("firstSeen", None)

    new = [b["title"] for b in read if b["id"] not in saved_read]
    gone = [saved_read[i]["title"] for i in removed]
    print(f"{len(currently_reading)} currently reading, {len(read)} read "
          f"({len(new)} new: {', '.join(new) or 'none'}; "
          f"{len(gone)} removed: {', '.join(gone) or 'none'})")
    download_covers(currently_reading + read)
    with open("books.json.tmp", "w", encoding="utf-8") as f:
        json.dump({"currentlyReading": currently_reading, "read": read}, f,
                  indent=2, ensure_ascii=False)
    os.replace("books.json.tmp", "books.json")


if __name__ == "__main__":
    main()
