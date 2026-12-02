"""Record one edition of a book page by page with make_sample.py, stopping at the first failure.

Usage: python3 record_book.py <book> <ur|en> <tag> <first> <last> [make_sample options...]
    python3 record_book.py haraam-karobaar ur hk 17 564
    python3 record_book.py haraam-karobaar en hken 235 564 --model eleven_v4 --cast books/haraam-karobaar/cast.json

Pages that already have out/page_NNN_<tag>/player.html are skipped, and make_sample.py reuses every segment
already recorded, so a re-run after a stop never pays for anything twice. When ElevenLabs answers with a server
error (5xx) the page is tried again a few minutes later.
"""
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).parent


def main():
    book, edition, tag, first, last = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
    folder = Path("books") / book / ("en" if edition == "en" else "")
    done = failed = 0
    start = time.time()
    for n in range(first, last + 1):
        page = folder / f"page_{n:03d}.txt"
        if not (ROOT / page).exists():
            continue
        if (ROOT / "out" / f"page_{n:03d}_{tag}" / "player.html").exists():
            done += 1
            continue
        for attempt in range(4):
            r = subprocess.run(["python3", "make_sample.py", str(page), "--tag", tag, *sys.argv[6:]], cwd=ROOT, capture_output=True, text=True)
            if r.returncode == 0 or "error 5" not in r.stdout + r.stderr:
                break
            print(f"{time.strftime('%H:%M')} p{n}: ElevenLabs server error, retrying in {3 * (attempt + 1)} min", flush=True)
            time.sleep(180 * (attempt + 1))
        if r.returncode != 0:
            tail = "\n".join((r.stdout + r.stderr).strip().splitlines()[-6:])
            print(f"STOPPED at {page} (exit {r.returncode}):\n{tail}", flush=True)
            failed = 1
            break
        for line in r.stdout.splitlines():
            if line.startswith("  note:"):
                print(f"p{n}: {line.strip()}", flush=True)
        done += 1
        print(f"{time.strftime('%H:%M')} p{n} done ({done} pages, {(time.time() - start) / 60:.0f} min)", flush=True)
    print(f"FINISHED {book} {edition}: {done} pages recorded{' (stopped early)' if failed else ''}", flush=True)
    sys.exit(failed)


if __name__ == "__main__":
    main()
