"""Set every kept cover at once, after the owner has verified the channel by phone (owner 28.11).

    python automation/covers.py          # all videos whose cover is waiting (episodes/<slug>/thumbnail.jpg)
    python automation/covers.py --all    # also the videos listed in upload.keep_auto_thumbnail (the pilot)
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from automation import release  # noqa: E402
from core import ytguard  # noqa: E402
from pipeline import youtube  # noqa: E402


def main(everything):
    import os
    rows = release.rows()
    yt = youtube.service()
    ytguard.check_channel(yt, os.environ.get("YT_CHANNEL_ID"))
    keep = [] if everything else release.CFG["upload"].get("keep_auto_thumbnail", [])
    failed = 0
    for r in rows:
        f = ROOT / "episodes" / r["slug"] / "thumbnail.jpg"
        if not r.get("youtube_id") or r.get("thumbnail") == "ok" or r["slug"] in keep:
            continue
        if not f.exists():
            print(f"{r['slug']}: no kept cover")
            continue
        try:
            youtube.set_thumbnail(r["youtube_id"], f, yt=yt)
            r["thumbnail"] = "ok"
            print(f"{r['slug']}: cover set")
        except Exception as e:                                       # noqa: BLE001
            failed += 1
            print(f"{r['slug']}: {str(e)[:160]}")
    release.save(rows)
    release.persist("state: covers set")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main("--all" in sys.argv))
