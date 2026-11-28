"""Take a scheduled video back so a corrected build can replace it. Nothing is deleted.

    python automation/withdraw.py <slug>

The video stays on the channel as private without a date, its title marked "[alt]"; its state row is kept under
"<slug>-alt" (state "withdrawn"), so the corrected build of <slug> may upload.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from automation import release  # noqa: E402
from core import ytguard  # noqa: E402
from pipeline import youtube  # noqa: E402


def main(slug):
    rows = release.rows()
    row = next(r for r in rows if r["slug"] == slug and r.get("youtube_id"))
    if row.get("publish_at", "") <= release._now_z():
        raise SystemExit(f"{slug} is already public; it is not withdrawn")
    yt = youtube.service()
    ytguard.check_channel(yt, os.environ.get("YT_CHANNEL_ID"))
    v = yt.videos().list(part="snippet,status", id=row["youtube_id"]).execute()["items"][0]
    sn = v["snippet"]
    snippet = {k: sn[k] for k in ("title", "description", "tags", "categoryId", "defaultLanguage",
                                  "defaultAudioLanguage") if k in sn}
    snippet["title"] = ("[alt] " + sn["title"])[:100]
    snippet["description"] = sn["description"].replace(youtube.REF.format(slug=slug), "")
    status = {"privacyStatus": "private", "selfDeclaredMadeForKids": False}
    yt.videos().update(part="snippet,status",
                       body={"id": row["youtube_id"], "snippet": snippet, "status": status}).execute()
    row.update(slug=slug + "-alt", state="withdrawn", title=snippet["title"])
    row.pop("publish_at", None)
    release.save(rows)
    release.persist(f"state: {slug} withdrawn ({row['youtube_id']}) for a corrected build")
    print(f"withdrawn {row['youtube_id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
