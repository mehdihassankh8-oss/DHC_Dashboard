"""Collect Booking.com rates for FUTURE check-in dates (the hourly collector only does tomorrow).

For each date in data/future-config.json ("offsets": days from today) it prices 1 room,
2 adults, 1 night, in PKR, for every hotel in data/contract-hotels.json plus any hotel in
data/future-extra-hotels.json (hotels on the discounthotels.pk Hotels page that have no rate
letter yet). It uses the Booking.com page URLs already saved in those files, so it does not
search, which means about one page load per hotel per date.

Writes (never touches data/snapshots, data/status.json or the hourly feed):
  docs/data/future/index.json         dates tracked and when each was last refreshed
  docs/data/future/<checkin>.json     per date: contract hotels (same shape as contracts.json,
                                      Booking.com side only) and "others" (every room seen)
  data/future-status.json             ok / blocked / layout, for the run log

Only the latest rate per date is kept (files are overwritten), so the repository does not grow.
A hotel that fails in one run keeps its previous entry with its own "checked_at", so readers
must check that time. Dates in the past are deleted.

Usage: python collector/future.py [--offsets 2,4,7,14] [--only reserve,marriott]
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collect as C           # reuses the browser helpers and parsers of the hourly collector
from build import best_match, net

ROOT = C.ROOT
OUT = ROOT / "docs" / "data" / "future"
CONFIG = ROOT / "data" / "future-config.json"
EXTRA = ROOT / "data" / "future-extra-hotels.json"
FSTATUS = ROOT / "data" / "future-status.json"
DEFAULT_OFFSETS = [2, 4, 7, 14, 30]
PAUSE = 2.5          # seconds between page loads, to stay polite and look less like a bot
STOP_AFTER_BLOCKS = 3  # this many bot checks in a row: stop and try again next run


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def room_row(r):
    return {"name": r["name"], "meal": r.get("meal"), "price": r["price"], "value": net(r),
            "free_cancel": r.get("free_cancel")}


def hotel_entry(h, rooms, now):
    """One hotel's record for one date. 'rooms' are Booking.com's rows from collect_rooms."""
    mapped = []
    for room in h.get("rooms", []):
        m = best_match({"rooms": rooms}, room)
        mapped.append({"id": room["id"], "name": room["name"], "match": m, "site": None})
    return {"id": h["id"], "name": h["name"], "dhc_site_id": h.get("dhc_site_id"),
            "found": bool(rooms), "checked_at": now.isoformat(timespec="minutes"),
            "rooms": mapped, "booking_rooms": [room_row(r) for r in rooms]}


def merge_date(prev, entries, checkin, now, nights=1):
    """New entries replace old ones; a hotel that failed this run keeps its old entry."""
    old = {h["id"]: h for h in (prev or {}).get("hotels", [])}
    for e in entries:
        if e["found"] or e["id"] not in old:
            old[e["id"]] = e
    hotels = sorted(old.values(), key=lambda h: h["name"])
    return {"updated": now.isoformat(timespec="minutes"), "checkin": checkin, "nights": nights,
            "adults": 2, "currency": "PKR", "source": "booking.com", "hotels": hotels}


def write_index(now):
    dates = []
    for f in sorted(OUT.glob("20*.json")):
        d = load_json(f, None)
        if d:
            dates.append({"checkin": d["checkin"], "updated": d["updated"], "file": f.name,
                          "hotels": len(d["hotels"]), "with_rates": sum(1 for h in d["hotels"] if h["found"])})
    (OUT / "index.json").write_text(json.dumps({"updated": now.isoformat(timespec="minutes"),
                                                "nights": 1, "adults": 2, "currency": "PKR",
                                                "dates": dates}, indent=1), encoding="utf-8")


def prune(today):
    for f in OUT.glob("20*.json"):
        if f.stem < today.isoformat():
            f.unlink()


def write_status(now, state, message):
    FSTATUS.write_text(json.dumps({"state": state, "message": message,
                                   "checked_at": now.isoformat(timespec="minutes")}, indent=1), encoding="utf-8")
    print(f"status: {state} - {message}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offsets", help="comma separated days from today, e.g. 2,4,7,14")
    ap.add_argument("--only", help="comma separated hotel ids, for testing")
    args = ap.parse_args()

    cfg = load_json(CONFIG, {})
    offsets = [int(x) for x in (args.offsets or os.environ.get("FUTURE_OFFSETS")
                                or ",".join(map(str, cfg.get("offsets", DEFAULT_OFFSETS)))).split(",") if x.strip()]
    hotels = [dict(h, kind="contract") for h in load_json(C.CONTRACTS, {"hotels": []})["hotels"]]
    hotels += [dict(h, kind="other", rooms=h.get("rooms", [])) for h in load_json(EXTRA, {"hotels": []})["hotels"]]
    hotels = [h for h in hotels if h.get("booking_url")]
    if args.only:
        keep = set(args.only.split(","))
        hotels = [h for h in hotels if h["id"] in keep]
    if not hotels:
        raise SystemExit("No hotels with a booking_url to track.")

    now = datetime.now(C.PKT)
    today = now.date()
    OUT.mkdir(parents=True, exist_ok=True)
    prune(today)
    results, blocks_in_row, ok_pages, layout_pages, total = {}, 0, 0, 0, 0
    stopped = False

    with C.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(user_agent=C.UA, locale="en-GB", timezone_id="Asia/Karachi",
                                  viewport={"width": 1366, "height": 900})
        ctx.add_init_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
        page = ctx.new_page()
        for off in offsets:
            ci = (today + timedelta(days=off)).isoformat()
            co = (today + timedelta(days=off + 1)).isoformat()
            entries = []
            for h in hotels:
                if stopped:
                    break
                total += 1
                try:
                    rooms, prob = C.collect_rooms(page, {"url": h["booking_url"], "price": 1}, ci, co)
                except Exception as e:
                    print(f"  {h['id']} {ci}: failed ({e})")
                    rooms, prob = [], None
                if prob == "blocked":
                    blocks_in_row += 1
                    C.save_debug(page, f"future-{h['id']}-{ci}")
                    if blocks_in_row >= STOP_AFTER_BLOCKS:
                        stopped = True
                elif prob == "layout":
                    layout_pages += 1
                    blocks_in_row = 0
                    C.save_debug(page, f"future-{h['id']}-{ci}")
                else:
                    blocks_in_row = 0
                if rooms:
                    ok_pages += 1
                print(f"  {ci} {h['id']}: {len(rooms)} room rates" + (f" ({prob})" if prob else ""))
                entries.append(hotel_entry(h, rooms, now))
                time.sleep(PAUSE)
            if entries:
                f = OUT / f"{ci}.json"
                merged = merge_date(load_json(f, None), entries, ci, now)
                f.write_text(json.dumps(merged, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            if stopped:
                break
        browser.close()

    write_index(now)
    if stopped:
        write_status(now, "blocked", f"Booking.com showed bot checks; stopped after {ok_pages} of {total} pages. "
                                     "Old rates were kept and will be ignored once they are too old.")
        sys.exit(1)
    if ok_pages == 0 or layout_pages > max(2, total * 0.4):
        write_status(now, "layout", f"Room tables could not be read on {layout_pages} of {total} pages.")
        sys.exit(1)
    write_status(now, "ok", f"{ok_pages} of {total} hotel pages priced for {len(offsets)} dates.")


if __name__ == "__main__":
    main()
