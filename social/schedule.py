"""Keeps EVOGENCY's carousel posts booked in Buffer (Instagram, Facebook, TikTok, YouTube).

Usage:
  python social/schedule.py channels        list connected Buffer channels and plan limits (no changes)
  python social/schedule.py inspect <id>    read one Buffer post (no changes)
  python social/schedule.py sync            book the soonest posts from every social/<week>.json
  python social/schedule.py failed          list posts Buffer failed to send (no changes, exits 1 if any)
  python social/schedule.py cleanup         delete the slides and reels of posts that already went out
  python social/schedule.py metrics         save the numbers of every sent post to social/metrics/<today>.json

Buffer's free plan only holds a few scheduled posts at once (10 on this account), so sync is a refill:
it books the soonest upcoming posts until the plan's cap is reached, and runs again every day to top up
as posts go out. Posts further out wait for a later sync.

Every post this script books is recorded in social/state/<week>.json, keyed by "<date> <time>|<channel>".
- A post deleted by hand in Buffer stays recorded, so it is never booked again (that's how Moe kills one).
- If a slot's post was rewritten (new "id") or moved (new time), the old Buffer post is deleted and the new
  one booked. An old post that already went out is left alone.
- To make room for a sooner post, a later post this script booked can be unbooked; it gets rebooked later.

Instagram and TikTok get each post as a reel with motion (social/reel.js renders public/social/<post id>/reel.mp4),
narrated since 2026-10-11 (social/voice.py, Kokoro). A narrated reel books as "reel_vo" plus its voice (plain "reel_vo"
for the first voice, am_onyx; since 2026-10-12 the voice includes its speed, like "reel_vo_bf_lily@1.15"), so a silent
reel, or one in an old voice or speed, gets swapped once the new one is live.
A post whose reel isn't rendered yet waits for a later run, unless it's due within FALLBACK_HOURS, when it goes out
as the image carousel instead. A booked carousel is swapped for the reel once the reel exists ("fmt" in the state).
If Buffer refuses a reel, the carousel is booked in its place and the run fails, so GitHub emails Moe.
Every sync also lists posts Buffer failed to send (a channel that lost its login, say) and fails the run while any are
left, so GitHub emails Moe the same day. Retry or delete them in Buffer to clear it.
Reel formats (social/config/abtest.json): in the A/B test (2026-10-26 to 2026-11-01) half the posts carry a 3D stick figure
reel made on Moe's laptop by the Content Crew (reel.json "engine": "stickman"), and from 2026-11-02 a third of them carry
the stick figure and a third the two character mascot reel ("engine": "mascot"). They book as "reel_stickman" and
"reel_mascot", so metrics can compare them with the slides. From 2026-11-02 it's slides and Moe's avatar Reel
("engine": "avatar", booked as "reel_avatar") only.
YouTube (since 2026-10-18) takes the same reel as a Short. It only takes video, so it never gets the carousel: a YouTube
slot waits until the reel exists. Its description is the Instagram caption with the asks rewritten for YouTube, which
has no DMs (keyword posts send people to DM us on Instagram, and "Follow" becomes "Subscribe").

Weekly cleanup: once a post is published, Instagram, Facebook, and TikTok keep their own copy of the media, so its
folder in public/social is dead weight. cleanup deletes every post folder dated 2 or more days ago (folders are named
<date>-<slug>). Git history still holds the old files, but the site, the deploys, and every checkout stay small.

Weekly metrics (for the Performance Bot): Sundays, metrics reads every sent post with Buffer's post metrics (likes,
reach, views, whatever Buffer reports per channel) and saves one snapshot file, tying each post back to its week file
post id through social/state. Nothing in Buffer changes.

Needs BUFFER_API_KEY for channels, inspect, sync, and metrics (a GitHub Actions secret, never printed). Slides must be live at
https://evogencyglobal.com/social/<post id>/slide-N.png (and reels at .../reel.mp4) before a post is booked.
"""
import glob
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

API = "https://api.buffer.com"
SITE = "https://evogencyglobal.com"
ET = ZoneInfo("America/New_York")
SERVICES = ("instagram", "facebook", "tiktok", "youtube")
SOCIAL = os.path.dirname(os.path.abspath(__file__))
# Facebook pages get hidden when they post too often, so Facebook only takes each day's first post.
FIRST_OF_DAY_ONLY = ("facebook",)
# Channels that get the reel with motion instead of the still carousel.
REEL_SERVICES = ("instagram", "tiktok", "youtube")
# Channels that only take video, so a post waits for its reel instead of falling back to the carousel.
VIDEO_ONLY = ("youtube",)
# Most posts a channel may send in any rolling 24 hours. Buffer's free plan lets a YouTube channel send 2 per 24 hours
# (paid plans with a verified email get 100, Buffer's YouTube error library, checked 2026-12-02). It counts a rolling
# window, not a calendar day: 11-28 8 AM and 7 PM went out, then 11-29 8 AM failed with "The daily posting limit for
# this channel has been reached". Instagram's 25 per 24 hours is far above our 3 a day, so it needs no cap here.
ROLLING_CAPS = {"youtube": 2}
# Buffer sends a few minutes after the due time, so the window carries a margin.
ROLLING_WINDOW = timedelta(hours=24, minutes=30)
FALLBACK_HOURS = 12
# The tagline changes to "AI skills and people skills" from this date (Moe, 2026-10-24). Keep in step with style.js and voice.py.
PEOPLE_FROM = "2026-11-02"


def gql(query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(API, data=body, method="POST", headers={
        "Authorization": "Bearer " + os.environ["BUFFER_API_KEY"],
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            out = json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"Buffer API HTTP {e.code}: {e.read(300).decode(errors='replace')}")
    if out.get("errors"):
        sys.exit(f"Buffer API error: {out['errors'][0].get('message')}")
    return out["data"]


def organizations():
    return gql("{ account { organizations { id name limits { channels scheduledPosts } } } }")["account"]["organizations"]


def channels(orgs=None):
    found = []
    for org in orgs or organizations():
        print(f"{org['name']} | plan limits: {org['limits']['channels']} channels, {org['limits']['scheduledPosts']} scheduled posts")
        q = "query($id: OrganizationId!) { channels(input: {organizationId: $id}) { id name service isQueuePaused } }"
        for c in gql(q, {"id": org["id"]})["channels"]:
            c["org"] = org["id"]
            found.append(c)
            print(f"{org['name']} | {c['service']} | {c['name']} | {c['id']}{' | QUEUE PAUSED' if c['isQueuePaused'] else ''}")
    return found


def scheduled_ids(org_id):
    q = """query($id: OrganizationId!, $after: String) {
      posts(first: 100, after: $after, input: {organizationId: $id, filter: {status: [scheduled]}}) {
        edges { node { id } } pageInfo { hasNextPage endCursor } } }"""
    ids, after = set(), None
    while True:
        page = gql(q, {"id": org_id, "after": after})["posts"]
        ids |= {e["node"]["id"] for e in page["edges"]}
        if not page["pageInfo"]["hasNextPage"]:
            return ids
        after = page["pageInfo"]["endCursor"]


def failed_posts(org_id):
    """Posts Buffer tried to send and couldn't, such as when a channel lost its login."""
    q = """query($id: OrganizationId!, $after: String) {
      posts(first: 100, after: $after, input: {organizationId: $id, filter: {status: [error]}}) {
        edges { node { id channelId dueAt text error { message } } } pageInfo { hasNextPage endCursor } } }"""
    found, after = [], None
    while True:
        page = gql(q, {"id": org_id, "after": after})["posts"]
        found += [e["node"] for e in page["edges"]]
        if not page["pageInfo"]["hasNextPage"]:
            return found
        after = page["pageInfo"]["endCursor"]


def report_failed(orgs, chans):
    """Print every failed post and return how many there are, so the run can fail and GitHub emails Moe.

    Booking only proves Buffer accepted a post, not that it went out. el2khe lost its Instagram
    login on 2026-11-21 and 19 posts failed quietly for 5 days before anyone noticed.
    """
    names = {c["id"]: f"{c['service']} {c['name']}" for c in chans}
    total = 0
    for org in orgs:
        for n in failed_posts(org["id"]):
            first = (n["text"] or "").strip().splitlines()[0][:80] if (n["text"] or "").strip() else ""
            why = ((n.get("error") or {}).get("message") or "no reason given").strip()
            print(f"FAILED IN BUFFER: {names.get(n['channelId'], n['channelId'])} | due {n['dueAt']} | {first} | {why}")
            total += 1
    if total:
        print(f"{total} post(s) failed in Buffer. Open Buffer, refresh the channel if it asks, then retry or delete them.")
    return total

def pid(p):
    return p.get("id") or p["date"]


def live(url, size=None):
    """The file is served. With size, it must be this exact file, not an older one still at the same URL."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="HEAD"), timeout=30) as r:
            return (r.status == 200 and r.headers.get("Content-Type", "").startswith(("image/", "video/"))
                    and (size is None or r.headers.get("Content-Length") == str(size)))
    except Exception:
        return False


def has_reel(p):
    """The reel is in this checkout (rendered by reel.js), so it's live once the site deploys."""
    return os.path.exists(os.path.join(SOCIAL, "..", "public", "social", pid(p), "reel.mp4"))


def reel_info(p):
    with open(os.path.join(SOCIAL, "..", "public", "social", pid(p), "reel.json"), encoding="utf-8") as f:
        return json.load(f)


def wait_for_slides(posts, reels=()):
    urls = [(url, None) for p in posts for url in image_urls(p)]
    # A re-rendered reel replaces one at the same URL, so wait for this exact file, or Buffer gets the old video.
    urls += [(f"{SITE}/social/{pid(p)}/reel.mp4",
              os.path.getsize(os.path.join(SOCIAL, "..", "public", "social", pid(p), "reel.mp4"))) for p in reels]
    for _ in range(40):  # up to 20 minutes for the Vercel deploy
        missing = [u for u, size in urls if not live(u, size)]
        if not missing:
            return
        print(f"waiting for {len(missing)} slides to go live, e.g. {missing[0]}")
        time.sleep(30)
    sys.exit("Slides never went live, nothing booked.")


def image_urls(p):
    """A post with its own finished picture ("image", from social/images.json) posts that one image, not 6 slides."""
    if p.get("image"):
        return [f"{SITE}/social/{pid(p)}/{p['image']}"]
    return [f"{SITE}/social/{pid(p)}/slide-{k}.png" for k in range(1, 7)]


def alt(p, k):
    if p.get("image"):
        return p["alt"]
    return [p["hook"], p["why"], *p["steps"], p["take"] + " Free audit at evogencyglobal.com/contact"][k - 1]


CREATE = """mutation($input: CreatePostInput!) { createPost(input: $input) {
  __typename ... on PostActionSuccess { post { id dueAt } } ... on MutationError { message } } }"""
DELETE = """mutation($input: DeletePostInput!) { deletePost(input: $input) {
  __typename ... on DeletePostSuccess { id } ... on VoidMutationError { message } } }"""
META = {
    "instagram": lambda p: {"instagram": {"type": "post", "shouldShareToFeed": True}},
    "instagram_reel": lambda p: {"instagram": {"type": "reel", "shouldShareToFeed": True}},
    "facebook": lambda p: {"facebook": {"type": "post"}},
    "tiktok": lambda p: {"tiktok": {"title": (p.get("title") or p["hook"])[:90]}},
    "youtube_reel": lambda p: {"youtube": {
        "title": (p.get("title") or p["hook"])[:90] + " #Shorts", "categoryId": "28", "privacy": "public",
        "madeForKids": False, "notifySubscribers": True, "isAiGenerated": False}},
}


def caption(p, service):
    """The post's caption for a channel. YouTube gets the Instagram one with the asks rewritten, since it has no DMs.
    An avatar Reel's post carries an Egyptian Arabic "title" (TikTok and YouTube) and captions, written by the crew."""
    if service != "youtube":
        return p["captions"][service]
    if "youtube" in p["captions"]:  # an ad from social/ads.json carries its own (the page link instead of a DM ask)
        return p["captions"]["youtube"]
    lines = []
    for line in p["captions"]["instagram"].split("\n"):
        kw = re.search(r"DM us the word (\w+)", line)
        if kw:
            line = f"Want the exact prompt? DM us the word {kw.group(1)} on Instagram @evogencyglobal. We'll send it to you."
        elif line.startswith("Follow @evogencyglobal"):
            line = (f"Subscribe for daily {'AI skills and people skills' if p['date'] >= PEOPLE_FROM else 'AI news and tools'}."
                    " Save this so you have it when you need it.")
        lines.append(line)
    return "\n".join(lines)


def save(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def delete(buffer_id):
    res = gql(DELETE, {"input": {"id": buffer_id}})["deletePost"]
    return res["__typename"] == "DeletePostSuccess", res.get("message")


def sync():
    orgs = organizations()
    targets = [c for c in channels(orgs) if c["service"] in SERVICES]
    if not targets:
        sys.exit("No Instagram, Facebook, TikTok, or YouTube channel is connected in Buffer.")
    now = datetime.now(ET)
    failed = 0

    # Every post in every week file, with its state file.
    weeks = {}
    for path in sorted(glob.glob(os.path.join(SOCIAL, "*.json"))):
        state_path = os.path.join(SOCIAL, "state", os.path.basename(path))
        week = json.load(open(path, encoding="utf-8"))
        state = json.load(open(state_path, encoding="utf-8")) if os.path.exists(state_path) else {}
        weeks[path] = (week, state, state_path)

    for org in orgs:
        cap = org["limits"]["scheduledPosts"]
        org_targets = [c for c in targets if c["org"] == org["id"]]
        booked = scheduled_ids(org["id"])
        mine = {e["buffer"] for _, st, _ in weeks.values() for e in st.values() if isinstance(e, dict)}
        mine |= {e for _, st, _ in weeks.values() for e in st.values() if isinstance(e, str)}
        others = len(booked - mine)  # posts Moe scheduled by hand count against the cap too

        # Every upcoming (post, channel) slot, soonest first.
        slots = []
        for path, (week, state, state_path) in weeks.items():
            firsts = {}
            for p in week["posts"]:
                t = p.get("time") or week.get("time", "11:15")
                firsts.setdefault(p["date"], t)
                firsts[p["date"]] = min(firsts[p["date"]], t)
            for p in week["posts"]:
                t = p.get("time") or week.get("time", "11:15")
                due = datetime.fromisoformat(f"{p['date']}T{t}").replace(tzinfo=ET)
                if due <= now + timedelta(minutes=10):
                    continue
                for c in org_targets:
                    if c["service"] in FIRST_OF_DAY_ONLY and t != firsts[p["date"]]:
                        continue
                    if "channels" in p and c["service"] not in p["channels"] and c["name"] not in p["channels"]:
                        continue  # the post names its channels, by service or by channel name (ads skip YouTube, a rerun in social/reruns.json targets the one channel that failed)
                    slots.append((due, p, c, path, f"{p['date']} {t}|{c['id']}"))
        slots.sort(key=lambda s: s[0])

        # Reel channels get the reel once it exists. Until then a post waits, unless it's due soon or already
        # booked as a carousel, in which case the carousel stands.
        # A narrated reel is its own format per voice, so a silent reel, or one in an old voice, gets swapped.
        # Reels from motion engine 2 on carry the engine ("_m2"), so a re-rendered reel replaces its booked older one.
        def fmt(p, c):
            if c["service"] in REEL_SERVICES and has_reel(p):
                info = reel_info(p)
                if info.get("engine") in ("stickman", "mascot", "avatar"):
                    return f"reel_{info['engine']}"  # the stick figure, mascot, or avatar Reel from the Content Crew
                voice, engine = info.get("voice"), info.get("engine", 1)
                base = "reel" if not voice else "reel_vo" if voice == "am_onyx" else f"reel_vo_{voice}"
                return base if engine < 2 else f"{base}_m{engine}"
            return "image"
        slots = [
            s for s in slots
            if s[2]["service"] not in REEL_SERVICES or fmt(s[1], s[2]).startswith("reel")
            or s[1].get("image")  # a finished picture never waits for a reel
            or (s[2]["service"] not in VIDEO_ONLY
                and (s[0] <= now + timedelta(hours=FALLBACK_HOURS) or s[4] in weeks[s[3]][1]))]

        slots = within_rolling_caps(slots, weeks, now)

        # Stale entries: old key format, or a slot whose post was rewritten, moved, or now has a reel.
        # Delete if still booked.
        wanted = {key: (pid(p), due.isoformat(), fmt(p, c)) for due, p, c, path, key in slots}
        for path, (week, state, state_path) in weeks.items():
            for key, entry in list(state.items()):
                bid = entry if isinstance(entry, str) else entry["buffer"]
                fresh = isinstance(entry, dict) and wanted.get(key) == (
                    entry.get("post"), entry.get("due"), entry.get("fmt", "image"))
                if fresh or bid not in booked:
                    continue  # current, or already sent, or killed by hand (kept so it's never rebooked)
                ok, msg = delete(bid)
                if not ok:
                    failed += 1
                    print(f"{key}: could not delete outdated post {bid} ({msg})")
                    continue
                print(f"{key}: deleted outdated post {bid}")
                booked.discard(bid)
                del state[key]
                save(state_path, state)

        # The soonest slots that fit under the cap should be booked; later ones booked by us get unbooked.
        room = cap - others
        keep = []
        for slot in slots:
            due, p, c, path, key = slot
            entry = weeks[path][1].get(key)
            if entry and entry["buffer"] not in booked:
                continue  # sent or killed by hand: never rebook
            keep.append(slot)
        keep, extra = keep[:max(room, 0)], keep[max(room, 0):]
        for due, p, c, path, key in extra:
            week, state, state_path = weeks[path]
            entry = state.get(key)
            if entry and entry["buffer"] in booked:
                ok, msg = delete(entry["buffer"])
                if ok:
                    print(f"{key}: unbooked to make room for sooner posts (rebooked later)")
                    booked.discard(entry["buffer"])
                    del state[key]
                    save(state_path, state)
                else:
                    failed += 1
                    print(f"{key}: could not unbook {entry['buffer']} ({msg})")

        todo = [s for s in keep if s[4] not in weeks[s[3]][1]]
        if todo:
            wait_for_slides([p for _, p, _, _, _ in todo], [p for _, p, c, _, _ in todo if fmt(p, c).startswith("reel")])
        for due, p, c, path, key in todo:
            week, state, state_path = weeks[path]
            if len(booked) >= cap:
                print(f"{key}: Buffer is full ({cap}), waiting for the next sync")
                continue
            carousel = [{"image": {"url": url, "metadata": {"altText": alt(p, k)}}}
                        for k, url in enumerate(image_urls(p), 1)]
            tries = [] if c["service"] in VIDEO_ONLY else [("image", carousel, META[c["service"]](p))]
            if fmt(p, c).startswith("reel"):
                reel = [{"video": {"url": f"{SITE}/social/{pid(p)}/reel.mp4",
                                   "metadata": {"thumbnailOffset": reel_info(p)["cover_ms"]}}}]
                tries.insert(0, (fmt(p, c), reel, (META.get(c["service"] + "_reel") or META[c["service"]])(p)))
            for kind, assets, meta in tries:
                inp = {"channelId": c["id"], "text": caption(p, c["service"]), "assets": assets,
                       "metadata": meta, "schedulingType": "automatic",
                       "mode": "customScheduled", "dueAt": due.isoformat()}
                res = gql(CREATE, {"input": inp})["createPost"]
                if res["__typename"] == "PostActionSuccess":
                    booked.add(res["post"]["id"])
                    state[key] = {"buffer": res["post"]["id"], "post": pid(p), "due": due.isoformat(), "fmt": kind}
                    save(state_path, state)
                    print(f"{key} {c['service']}: booked {pid(p)} as {kind} (post {res['post']['id']})")
                    break
                failed += 1
                print(f"{key} {c['service']}: {kind} FAILED, {res.get('message')}")
        print(f"{org['name']}: {len(booked)} of {cap} scheduled posts in use")
    failed += report_failed(orgs, targets)
    return 1 if failed else 0


def within_rolling_caps(slots, weeks, now):
    """Drop the slots that would push a channel in ROLLING_CAPS past its limit in any rolling 24 hours.

    Posts already due (sent, or failed, which counts the safe way) come from the state files. Reruns (posts with
    "rerun_of", from social/reruns.json) claim their place first, since they exist because a post failed once already
    (Moe, 2026-12-03). The other upcoming slots are then taken soonest first, so the post that loses its place on the
    capped channel is the later one (or the one a rerun bumps), and it still goes out on every other channel. A dropped
    slot that was already booked gets unbooked by the stale entry step after this.
    """
    channel_ids = {c["id"] for _, _, c, _, _ in slots if c["service"] in ROLLING_CAPS}
    if not channel_ids:
        return slots
    taken = {cid: [] for cid in channel_ids}
    for _, state, _ in weeks.values():
        for key, entry in state.items():
            cid = key.rsplit("|", 1)[-1]
            if cid in taken and isinstance(entry, dict) and entry.get("due"):
                due = datetime.fromisoformat(entry["due"])
                if due <= now + timedelta(minutes=10):
                    taken[cid].append(due)

    def fits(times, new, cap):
        """Every rolling window that holds the new post (one ending on it or on a later post) stays within the cap."""
        allt = times + [new]
        return all(sum(1 for t in allt if x - ROLLING_WINDOW < t <= x) <= cap
                   for x in allt if new <= x < new + ROLLING_WINDOW)

    keep = set()
    order = sorted(range(len(slots)), key=lambda i: (not slots[i][1].get("rerun_of"), slots[i][0]))
    for i in order:
        due, p, c, path, key = slots[i]
        if c["id"] in taken:
            if not fits(taken[c["id"]], due, ROLLING_CAPS[c["service"]]):
                near = [t for t in taken[c["id"]] if abs(t - due) < ROLLING_WINDOW]
                print(f"{key} {c['service']}: skipped, {len(near)} posts already within 24 hours of {due:%m-%d %H:%M}")
                continue
            taken[c["id"]].append(due)
        keep.add(i)
    return [s for i, s in enumerate(slots) if i in keep]


def cleanup():
    media = os.path.join(SOCIAL, "..", "public", "social")
    cutoff = (datetime.now(ET) - timedelta(days=2)).date().isoformat()
    gone = 0
    for name in sorted(os.listdir(media)):
        if os.path.isdir(os.path.join(media, name)) and name[:10] < cutoff:
            shutil.rmtree(os.path.join(media, name))
            gone += 1
    print(f"cleanup: removed {gone} post folders dated before {cutoff}")


def metrics():
    posts_by_buffer = {}
    for path in glob.glob(os.path.join(SOCIAL, "state", "*.json")):
        for key, entry in json.load(open(path, encoding="utf-8")).items():
            if isinstance(entry, dict):
                posts_by_buffer[entry["buffer"]] = {"post": entry.get("post"), "fmt": entry.get("fmt", "image"), "slot": key}
    q = """query($id: OrganizationId!, $after: String) {
      posts(first: 50, after: $after, input: {organizationId: $id, filter: {status: [sent]}}) {
        edges { node { id text channelId dueAt sentAt metrics { type name value unit } metricsUpdatedAt } }
        pageInfo { hasNextPage endCursor } } }"""
    orgs = organizations()
    chans = {c["id"]: c for c in channels(orgs)}
    out = []
    for org in orgs:
        after = None
        while True:
            page = gql(q, {"id": org["id"], "after": after})["posts"]
            for e in page["edges"]:
                n = e["node"]
                ours = posts_by_buffer.get(n["id"], {})
                out.append({
                    "buffer": n["id"], "post": ours.get("post"), "fmt": ours.get("fmt"),
                    "service": chans.get(n["channelId"], {}).get("service"), "channel": n["channelId"],
                    "due": n["dueAt"], "sent": n["sentAt"],
                    "first_line": (n["text"] or "").strip().splitlines()[0][:160] if (n["text"] or "").strip() else "",
                    "metrics": {m["name"]: m["value"] for m in n.get("metrics") or []},
                    "metric_units": {m["name"]: m["unit"] for m in n.get("metrics") or []},
                    "metrics_updated": n.get("metricsUpdatedAt"),
                })
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
    today = datetime.now(ET).date().isoformat()
    path = os.path.join(SOCIAL, "metrics", today + ".json")
    save(path, {"taken": datetime.now(ET).isoformat(timespec="minutes"), "posts": out})
    with_numbers = sum(1 for p in out if p["metrics"])
    print(f"metrics: {len(out)} sent posts, {with_numbers} with numbers, saved to social/metrics/{today}.json")
    if out and not with_numbers:
        sys.exit("Buffer returned sent posts but no metrics (plan limit or not collected yet).")


if __name__ == "__main__":
    if sys.argv[1:2] == ["channels"]:
        channels()
    elif sys.argv[1:2] == ["inspect"] and len(sys.argv) == 3:
        q = "query($id: PostId!) { post(input: {id: $id}) { id status dueAt sentAt via allowedActions } }"
        print(json.dumps(gql(q, {"id": sys.argv[2]})["post"], indent=2))
    elif sys.argv[1:2] == ["failed"]:
        orgs = organizations()
        sys.exit(1 if report_failed(orgs, channels(orgs)) else 0)
    elif sys.argv[1:2] == ["cleanup"]:
        cleanup()
    elif sys.argv[1:2] == ["metrics"]:
        metrics()
    elif sys.argv[1:2] == ["sync"]:
        sys.exit(sync())
    else:
        sys.exit(__doc__)
