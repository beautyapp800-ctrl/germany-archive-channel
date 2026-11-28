"""The watchdog of "Als Oma jung war": keeps one video a week going with nobody watching (watchdog.yml).

Each pass (every 15 minutes inside a ~5.5 h run that starts its successor):
  1. a failed episode run: no retry when it stopped on a quota / 429 / deliberate stop; otherwise its failed jobs
     are rerun, and a topic whose builds fail twice is skipped (queue "skipped"); at most ONE attempt per topic
     per day (state/watchdog.json "attempts"); exit 3 of the build (not enough pictures) skips the topic at once
  2. stock: videos waiting (scheduled in the future + built) must be 2, plus 1-2 emergency reserve (uploaded private,
     no date). Below that, and with no run going, the next topic is built (its script is written ahead by
     scripts-de.yml; a topic without one is written first). Nothing starts without both LLM keys
  3. EMERGENCY: when the next Sunday 17:00 slot is less than 24 h away and no video of the channel holds it, a reserve
     video is scheduled into it (private -> publishAt). Nothing empty goes unanswered if a reserve exists
  4. a built episode that could not be uploaded (doubt, no token yet) is uploaded again, once a day
  5. state/heartbeat.json is committed once a day, so GitHub never turns the schedule off
No mail is ever sent (owner 21.11): what needs a person stays in state/watchdog.json and the run log.
"""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from automation import quota_hold  # noqa: E402

CFG = json.loads((ROOT / "config" / "channel.json").read_text(encoding="utf-8"))
REPO = os.environ.get("GITHUB_REPOSITORY", "beautyapp800-ctrl/germany-archive-channel")
STATE, QUEUE = ROOT / "state" / "episodes.json", ROOT / "topics" / "queue.json"
MEM, BEAT = ROOT / "state" / "watchdog.json", ROOT / "state" / "heartbeat.json"
AHEAD = CFG["schedule"]["ahead"]
RESERVE_MIN, RESERVE_MAX = CFG["schedule"]["emergency_reserve"]
TOPIC_FAILS = 2
SCRIPTS_PER_DAY = 8


def now():
    return datetime.now(timezone.utc)


def z(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def gh(*args, parse=True):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:300])
    return json.loads(r.stdout) if parse and r.stdout.strip() else r.stdout


def load(p, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(p, obj, indent=1):
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps(obj, indent=indent, ensure_ascii=False) + "\n", encoding="utf-8")


def runs(wf):
    return gh("api", f"repos/{REPO}/actions/workflows/{wf}/runs?per_page=10")["workflow_runs"]


def run_slug(run):
    t = (run.get("display_title") or "").split()
    return t[-1] if len(t) > 1 else ""


def log_of(run_id, failed=True):
    r = subprocess.run(["gh", "run", "view", str(run_id), "-R", REPO, "--log-failed" if failed else "--log"],
                       capture_output=True, text=True)
    return r.stdout or ""


def attempt_allowed(mem, slug):
    """One attempt per topic per day (a quota stop does not count: it waits for the quota day)."""
    return not any(a.startswith(f"{now():%Y-%m-%d}") for a in mem.setdefault("attempts", {}).get(slug, []))


def record_attempt(mem, slug):
    mem.setdefault("attempts", {}).setdefault(slug, []).append(z(now()))


def set_topic(slug, **kw):
    q = load(QUEUE, {"topics": []})
    for t in q["topics"]:
        if t["slug"] == slug:
            t.update(kw)
    save(QUEUE, q)


def handle_failed_run(last, mem, actions):
    """True ONLY when this pass started a rerun. A failed or stopped run never blocks the other topics
    (28.11: a "429" found anywhere in a log was read as a quota stop and nothing was started for six days)."""
    slug = run_slug(last)
    key = f"run-{last['id']}-{last.get('run_attempt', 1)}"
    if key in mem.setdefault("noted", []):
        return False
    if last["conclusion"] == "cancelled":
        mem["noted"].append(key)
        actions.append(f"{slug}: run {last['id']} was cancelled on purpose; not retried")
        return False
    text = log_of(last["id"])
    if "NOT_ENOUGH_PICTURES" in text:
        mem["noted"].append(key)
        set_topic(slug, status="skipped", skipped_why="not enough fresh pictures for its length")
        actions.append(f"{slug} skipped: not enough fresh pictures; the next topic follows")
        return False
    if re.search(r"HTTP Error 429|HTTP 429|TEXT_DAY_SPENT", text):
        mem["noted"].append(key)
        record_attempt(mem, slug)
        actions.append(f"{slug}: run {last['id']} stopped on a 429/quota; not retried today")
        return False
    # a rerun keeps the run's OLD commit: only for a hiccup of the machine minutes ago, never for a fault of our own
    fresh = now() - datetime.fromisoformat(last["updated_at"].replace("Z", "+00:00")) < timedelta(hours=2)
    ours = re.search(r"Traceback|RuntimeError|QA FAILED", text)
    if fresh and not ours and last.get("run_attempt", 1) < 2 and attempt_allowed(mem, slug):
        try:
            gh("run", "rerun", str(last["id"]), "-R", REPO, "--failed", parse=False)
        except RuntimeError:
            gh("run", "rerun", str(last["id"]), "-R", REPO, parse=False)
        record_attempt(mem, slug)
        actions.append(f"{slug}: failed jobs of run {last['id']} rerun")
        return True
    mem["noted"].append(key)
    fails = mem.setdefault("topic_fails", {})
    fails[slug] = fails.get(slug, 0) + 1
    if fails[slug] >= TOPIC_FAILS:
        set_topic(slug, status="skipped", skipped_why=f"its build failed {fails[slug]} times, last run {last['id']}")
        actions.append(f"{slug} skipped after {fails[slug]} failed builds")
    else:
        actions.append(f"{slug}: build failed (run {last['id']}); the next topic goes first")
    return False


def stock(rows):
    t = z(now())
    waiting = [r for r in rows if r.get("state") == "built" or
               (r.get("state") == "scheduled" and (r.get("publish_at") or "") > t)]
    reserve = [r for r in rows if r.get("state") == "reserve"]
    return waiting, reserve


def next_sunday_slot():
    """The next Sunday 17:00 Berlin, whatever the lead time."""
    tz = ZoneInfo(CFG["schedule"]["timezone"])
    hh, mm = (int(x) for x in CFG["schedule"]["local_time"].split(":"))
    d = now().astimezone(tz).date()
    for _ in range(14):
        s = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
        if s.weekday() in CFG["schedule"]["weekdays"] and s.astimezone(timezone.utc) > now():
            return s.astimezone(timezone.utc)
        d += timedelta(days=1)


def emergency(rows, actions):
    """A slot under 24 h away that no video holds gets a reserve video."""
    if not os.environ.get("YT_TOKEN_JSON"):
        return
    from core import ytguard
    from pipeline import youtube
    slot = next_sunday_slot()
    if slot - now() > timedelta(hours=24):
        return
    try:
        yt = youtube.service()
        ytguard.check_channel(yt, os.environ.get("YT_CHANNEL_ID") or CFG.get("youtube_channel_id"))
        videos = youtube.all_uploads(yt, [r["youtube_id"] for r in rows if r.get("youtube_id")])
    except Exception as e:                                           # noqa: BLE001
        actions.append(f"slot {z(slot)} not checked, not sure about the channel: {str(e)[:120]}")
        return
    held = [d for d in youtube.channel_dates(videos)
            if abs((datetime.fromisoformat(d.replace("Z", "+00:00")) - slot).total_seconds()) < 12 * 3600]
    if held:
        return
    reserve = [r for r in rows if r.get("state") == "reserve" and r.get("youtube_id")]
    if not reserve:
        actions.append(f"EMPTY SLOT {z(slot)} and no reserve video; nothing to post")
        return
    r = reserve[0]
    youtube.schedule(r["youtube_id"], slot, yt=yt)
    r.update(state="scheduled", publish_at=z(slot), emergency=True)
    save(STATE, rows)
    actions.append(f"EMERGENCY: reserve {r['slug']} ({r['youtube_id']}) scheduled into the empty slot {z(slot)}")


def thumbnails(rows, mem, actions):
    """A cover YouTube refused (new channel, not verified yet) is tried again once a day."""
    if not os.environ.get("YT_TOKEN_JSON") or not CFG["upload"].get("custom_covers"):
        return                              # owner 28.11: covers wait until the channel is verified
    for r in rows:
        f = ROOT / "episodes" / r["slug"] / "thumbnail.jpg"
        if r["slug"] in CFG["upload"].get("keep_auto_thumbnail", []):
            continue                      # owner 22.11: this video keeps YouTube's automatic frame
        if not (str(r.get("thumbnail", "")).startswith("failed") and r.get("youtube_id") and f.exists()):
            continue
        if not attempt_allowed(mem, "thumb-" + r["slug"]):
            continue
        record_attempt(mem, "thumb-" + r["slug"])
        try:
            from pipeline import youtube
            youtube.set_thumbnail(r["youtube_id"], f)
            r["thumbnail"] = "ok"
            save(STATE, rows)
            actions.append(f"{r['slug']}: thumbnail set")
        except Exception as e:                                       # noqa: BLE001
            r["thumbnail_note"] = str(e)[:120]
            save(STATE, rows)


def main():
    mem = load(MEM, {"attempts": {}, "noted": []})
    actions = []
    rows = load(STATE, [])
    keys = os.environ.get("KEYS_READY") == "true"
    ep = runs("episode-de.yml")
    sc = runs("scripts-de.yml")
    building = any(r["status"] != "completed" for r in ep)
    writing = any(r["status"] != "completed" for r in sc)
    last = next((r for r in ep if r["status"] == "completed" and r.get("head_branch") == "main"), None)
    if not building and last and last["conclusion"] in ("failure", "timed_out", "cancelled"):
        building = handle_failed_run(last, mem, actions)
    emergency(rows, actions)
    # uploads that did not happen in the release job
    if os.environ.get("YT_TOKEN_JSON"):
        for r in rows:
            if r.get("state") == "built" and not r.get("youtube_id") and r.get("run_id") and attempt_allowed(mem, "up-" + r["slug"]):
                gh("workflow", "run", "upload.yml", "-R", REPO, "-f", f"slug={r['slug']}", "-f", f"run_id={r['run_id']}",
                   parse=False)
                record_attempt(mem, "up-" + r["slug"])
                actions.append(f"{r['slug']}: built but not on YouTube; upload started again")
                building = True
    thumbnails(rows, mem, actions)
    waiting, reserve = stock(rows)
    missing = max(0, AHEAD - len(waiting)) + max(0, RESERVE_MIN - len(reserve))
    q = load(QUEUE, {"topics": []})
    done = {r["slug"] for r in rows if r.get("youtube_id") or r.get("state") in ("built", "scheduled", "reserve")}
    ready = [t for t in q["topics"] if t.get("status") == "ready" and t["slug"] not in done
             and (ROOT / "episodes" / t["slug"] / "script.json").exists()]
    if missing and not keys:
        actions.append("waiting for GROQ_API_KEY_AR and GEMINI_API_KEY_AR; no build started")
    elif missing:
        buildable = next((t for t in ready if attempt_allowed(mem, t["slug"])), None)
        if buildable and not building:
            gh("workflow", "run", "episode-de.yml", "-R", REPO, "--ref", "main", "-f", f"slug={buildable['slug']}", parse=False)
            record_attempt(mem, buildable["slug"])
            actions.append(f"stock {len(waiting)} waiting + {len(reserve)} reserve; build of {buildable['slug']} started")
        # scripts are written ahead, whether or not a build runs: as many ready topics as videos are missing, plus one
        today = sum(a.startswith(f"{now():%Y-%m-%d}") for a in mem.get("attempts", {}).get("scripts", []))
        if not writing and len(ready) < missing + 1 and today < SCRIPTS_PER_DAY and not quota_hold.active(now()):
            record_attempt(mem, "scripts")
            gh("workflow", "run", "scripts-de.yml", "-R", REPO, "--ref", "main", parse=False)
            actions.append(f"{len(ready)} scripts ready, {missing} videos missing; writing the next script")
    soon = next_sunday_slot()
    if soon - now() < timedelta(hours=72) and not any(
            r.get("state") == "scheduled" and (r.get("publish_at") or "")[:10] == f"{soon:%Y-%m-%d}" for r in rows):
        actions.append(f"WARNING: nothing scheduled yet for {z(soon)}")
    old = load(BEAT, {})
    beat = {"date": f"{now():%Y-%m-%d}", "checked_at": z(now()),
            "waiting": [[r["slug"], r.get("state"), r.get("publish_at")] for r in waiting],
            "reserve": [r["slug"] for r in reserve], "actions": actions}
    save(BEAT, beat)
    save(MEM, mem)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"commit={'true' if actions or old.get('date') != beat['date'] else 'false'}\n")
    print(json.dumps(beat, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
