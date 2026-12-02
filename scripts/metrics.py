#!/usr/bin/env python3
"""Denní snapshot výkonu publikovaných reels (IG insights + YouTube statistiky) do metrics/metrics.json."""
import datetime as dt
import json
import os
import pathlib
import sys

import requests

ROOT = pathlib.Path(__file__).resolve().parent.parent
PLAN = ROOT / "plan" / "schedule.json"
OUT = ROOT / "metrics" / "metrics.json"
IG = "https://graph.instagram.com/v21.0"
IG_METRICS = "reach,views,likes,comments,shares,saved,total_interactions,ig_reels_avg_watch_time,ig_reels_video_view_total_time"


def ig_stats(mid, token):
    out = {}
    r = requests.get(f"{IG}/{mid}", params={"fields": "like_count,comments_count,permalink,timestamp", "access_token": token}, timeout=60)
    if r.ok:
        out.update(r.json())
    i = requests.get(f"{IG}/{mid}/insights", params={"metric": IG_METRICS, "access_token": token}, timeout=60)
    if i.ok:
        for m in i.json().get("data", []):
            out[m["name"]] = m["values"][0]["value"]
    else:
        out["insights_error"] = i.text[:200]
    return out


def ig_manual_reels(known_ids, token):
    """Reels na účtu, které nejsou ve frontě autopostu (tj. dávané ručně)."""
    out = {}
    url = f"{IG}/me/media"
    params = {"fields": "id,media_product_type,caption,permalink,timestamp", "limit": 50, "access_token": token}
    pages = 0
    while url and pages < 20:
        r = requests.get(url, params=params, timeout=60)
        if not r.ok:
            print("Seznam IG médií selhal:", r.text[:200])
            break
        j = r.json()
        for m in j.get("data", []):
            if m.get("media_product_type") != "REELS" or m["id"] in known_ids:
                continue
            e = ig_stats(m["id"], token)
            e["caption"] = (m.get("caption") or "")[:120]
            e.setdefault("permalink", m.get("permalink"))
            e.setdefault("timestamp", m.get("timestamp"))
            out[f"manual-ig-{m['id']}"] = {"manual": True, "ig": e}
        url = j.get("paging", {}).get("next")
        params = None
        pages += 1
    return out


def yt_manual_shorts(known_ids, token):
    """Videa kanálu mimo autopost (best effort; vyžaduje právo číst kanál)."""
    out = {}
    try:
        h = {"Authorization": f"Bearer {token}"}
        c = requests.get("https://www.googleapis.com/youtube/v3/channels", params={"part": "contentDetails", "mine": "true"}, headers=h, timeout=60)
        c.raise_for_status()
        up = c.json()["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        ids, tok = [], None
        for _ in range(10):
            p = {"part": "contentDetails", "playlistId": up, "maxResults": 50}
            if tok:
                p["pageToken"] = tok
            r = requests.get("https://www.googleapis.com/youtube/v3/playlistItems", params=p, headers=h, timeout=60)
            r.raise_for_status()
            j = r.json()
            ids += [i["contentDetails"]["videoId"] for i in j.get("items", [])]
            tok = j.get("nextPageToken")
            if not tok:
                break
        ids = [i for i in ids if i not in known_ids]
        for k in range(0, len(ids), 50):
            r = requests.get(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"part": "statistics,snippet,contentDetails", "id": ",".join(ids[k : k + 50])},
                headers=h,
                timeout=60,
            )
            r.raise_for_status()
            for v in r.json().get("items", []):
                # Shorts: do ~3 minut; delší videa (celé epizody) vynechat
                d = v["contentDetails"]["duration"]
                if "H" in d or ("M" in d and int(d.split("PT")[1].split("M")[0]) >= 3):
                    continue
                st = dict(v["statistics"])
                st["title"] = v["snippet"]["title"]
                st["publishedAt"] = v["snippet"]["publishedAt"]
                out[f"manual-yt-{v['id']}"] = {"manual": True, "yt": st}
    except Exception as ex:  # noqa: BLE001
        print("YT ruční videa přeskočena:", ex)
    return out


def yt_token():
    r = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id": os.environ["YT_CLIENT_ID"],
            "client_secret": os.environ["YT_CLIENT_SECRET"],
            "refresh_token": os.environ["YT_REFRESH_TOKEN"],
            "grant_type": "refresh_token",
        },
        timeout=60,
    )
    r.raise_for_status()
    return r.json()["access_token"]


def yt_stats(ids, token):
    out = {}
    for k in range(0, len(ids), 50):
        r = requests.get(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "statistics", "id": ",".join(ids[k : k + 50])},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        r.raise_for_status()
        for v in r.json().get("items", []):
            out[v["id"]] = v["statistics"]
    return out


def main():
    plan = json.loads(PLAN.read_text())
    posted = [i for i in plan["items"] if i.get("status") == "posted"]
    snap = {"at": dt.datetime.now(dt.timezone.utc).isoformat(), "items": {}}
    ig_token = os.environ.get("IG_ACCESS_TOKEN")
    yt_ids = [i["yt_video_id"] for i in posted if i.get("yt_video_id")]
    yts = {}
    ytok = yt_token() if os.environ.get("YT_REFRESH_TOKEN") else None
    if yt_ids and ytok:
        yts = yt_stats(yt_ids, ytok)
    for it in posted:
        e = {}
        if it.get("ig_media_id") and ig_token:
            e["ig"] = ig_stats(it["ig_media_id"], ig_token)
        if it.get("yt_video_id") in yts:
            e["yt"] = yts[it["yt_video_id"]]
        snap["items"][it["id"]] = e
    # ruční reels (mimo autopost) kvůli srovnání manuální vs. auto
    if ig_token:
        known = {str(i["ig_media_id"]) for i in plan["items"] if i.get("ig_media_id")}
        snap["items"].update(ig_manual_reels(known, ig_token))
    if ytok:
        known = {i["yt_video_id"] for i in plan["items"] if i.get("yt_video_id")}
        snap["items"].update(yt_manual_shorts(known, ytok))
    if not snap["items"]:
        print("Nic ke sběru.")
        return 0
    data = json.loads(OUT.read_text()) if OUT.exists() else {"snapshots": []}
    data["snapshots"].append(snap)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    n = sum(1 for k in snap["items"] if k.startswith("manual-"))
    print(f"Snapshot: {len(snap['items'])} položek (z toho ruční: {n})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
