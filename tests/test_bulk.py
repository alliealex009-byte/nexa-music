"""Needs a real Redis: REDIS_TEST_URL=redis://:pw@127.0.0.1:6399/0 (skipped otherwise). Uses a throw-away database number."""
import asyncio, json, os, sys, time
sys.path.insert(0, "/tmp")
import pre  # noqa
import config

URL = os.getenv("REDIS_TEST_URL", "")
config.REDIS_URL = URL
from services import bulk, rstore  # noqa: E402


def run(c): return asyncio.run(c)


def rec(i, t=None, a="Arijit Singh", d=240, y=2024):
    return {"id": f"vid{i:08d}"[:11].ljust(11, "x"), "t": t or f"Song number {i}", "a": a, "d": d, "y": y, "th": "", "al": ""}


async def clean():
    await rstore.call("FLUSHDB")


def test_parse_track_official_only():
    ok = {"videoId": "abcdefghijk", "title": "Kesariya", "artists": [{"name": "Arijit Singh", "id": "UC1"}], "duration_seconds": 268, "videoType": "MUSIC_VIDEO_TYPE_ATV"}
    assert bulk.parse_track(ok)["a"] == "Arijit Singh"
    assert bulk.parse_track({**ok, "videoType": "MUSIC_VIDEO_TYPE_UGC"}) is None
    assert bulk.parse_track({**ok, "duration_seconds": 30}) is None
    assert bulk.parse_track({**ok, "duration_seconds": 1801}) is None and bulk.parse_track({**ok, "duration_seconds": 1800}) is not None
    assert bulk.parse_track({**ok, "title": "Kesariya (Karaoke)"}) is None and bulk.parse_track({**ok, "isAvailable": False}) is None
    for bad in ("Best Hindi Love Songs | Latest Romantic Songs Playlist", "Tum Hi Ho (Lofi Remix)", "Channa Mereya (Live)", "Top 50 Hits", "Kesariya - Slowed + Reverb"):
        assert bulk.parse_track({**ok, "title": bad}) is None, bad
    assert bulk.parse_track({**ok, "videoType": None, "duration": "4:28"})["d"] == 268


def test_same_song_hash_ignores_album_and_brackets():
    assert bulk.song_hash('Kesariya (From "Brahmastra")', "Arijit Singh, Pritam") == bulk.song_hash("Kesariya", "Arijit Singh")
    # one-word titles are too common to merge across singers; longer titles are the same song whoever sings them
    assert bulk.song_hash("Dil", "A") != bulk.song_hash("Dil", "B")
    assert bulk.song_hash("Tum Hi Ho", "Arijit Singh") == bulk.song_hash("Tum Hi Ho (Unplugged)", "Someone Else")


def test_enqueue_never_repeats_and_orders_newest_first():
    async def go():
        await clean()
        assert await bulk.enqueue(rec(1, y=2020)) == 1
        assert await bulk.enqueue(rec(1, y=2020)) == 0                      # same video id
        other = {**rec(2, y=2020), "t": "Song number 1 (Remix)"}            # same title words + artist, other video
        assert await bulk.enqueue(other) == 2
        assert await bulk.enqueue(rec(3, y=2026)) == 1 and await bulk.enqueue(rec(4, y=1995)) == 1
        order = [(await bulk.claim())["y"] for _ in range(3)]
        assert order == [2026, 2020, 1995], order
        assert await bulk.claim() is None
    run(go())


def test_three_workers_never_get_the_same_song():
    async def go():
        await clean()
        for i in range(60):
            await bulk.enqueue(rec(i, t=f"Unique title {i}", a=f"Artist {i}"))
        got = []
        async def worker():
            while (r := await bulk.claim()):
                got.append(r["id"]); await asyncio.sleep(0)
        await asyncio.gather(*[worker() for _ in range(3)])
        assert len(got) == 60 and len(set(got)) == 60
    run(go())


def test_failed_goes_back_then_is_dropped_and_stale_work_returns():
    async def go():
        await clean()
        r = rec(7); await bulk.enqueue(r)
        c = await bulk.claim()
        await bulk.finish(c, "failed"); assert int(await rstore.call("ZCARD", bulk.QUEUE)) == 1
        c = await bulk.claim(); await bulk.finish(c, "failed")
        c = await bulk.claim(); await bulk.finish(c, "failed")             # third failure: dropped for good
        assert int(await rstore.call("ZCARD", bulk.QUEUE)) == 0 and int(await rstore.call("HLEN", bulk.WORK)) == 0
        r2 = rec(8, t="Another one", a="Other Artist"); await bulk.enqueue(r2)
        await bulk.claim()                                                   # taken, never finished
        await rstore.call("HSET", bulk.WORK, r2["id"], f"{int(time.time()) - 4000}|{bulk._member(r2)}")
        await bulk.reap()
        assert int(await rstore.call("ZCARD", bulk.QUEUE)) == 1
    run(go())


def test_process_download_store_and_delete_after_5s():
    async def go():
        await clean()
        calls = {}
        async def fetch(t): calls["t"] = t; return "/nonexistent/file.mp3"
        async def store(k, t, src): calls["key"] = k; return {"key": k}
        assert (await bulk.process(rec(9), fetch=fetch, store=store))[0] == "stored" and calls["key"].startswith("yt:") and calls["t"].ytdlp_only
        async def nofetch(t): return None
        assert (await bulk.process(rec(9), fetch=nofetch, store=store))[0] == "failed"
        assert (await bulk.process(rec(9, d=1900), fetch=fetch, store=store))[0] == "skipped"
    run(go())


def test_crawl_step_artist_albums_tracks():
    calls = []
    async def ytm(fn, *a, **kw):
        calls.append(fn)
        if fn == "get_artist":
            return {"name": "X", "albums": {"results": [{"browseId": "MPREb_1"}], "browseId": "UC", "params": "p"}, "singles": {"results": []}}
        if fn == "get_artist_albums":
            return [{"browseId": "MPREb_1"}, {"browseId": "MPREb_2"}]
        if fn == "get_album":
            n = 1 if a[0] == "MPREb_1" else 2
            return {"title": "Alb", "year": "2024", "thumbnails": [{"url": "http://img/x"}],
                    "tracks": [{"videoId": f"alb{n}trk{j:04d}"[:11], "title": f"T{n}{j}", "artists": [{"name": "X", "id": f"UCc{n}"}], "duration_seconds": 200,
                                "videoType": "MUSIC_VIDEO_TYPE_ATV"} for j in range(3)]}
    async def go():
        await clean()
        await rstore.call("RPUSH", bulk.artists_key(1), "UCart")
        note = await bulk.crawl_step(ytm, gap=0)
        assert "6 queued" in note, note
        assert int(await rstore.call("ZCARD", bulk.QUEUE)) == 6 and int(await rstore.call("LLEN", bulk.artists_key(1))) == 2  # collaborators stay in phase 1
        note2 = await bulk.crawl_step(ytm, gap=0); assert "0 queued" in note2 or "already" in note2
    run(go())


def test_mailbox_ingest_and_report():
    async def go():
        await clean()
        await bulk.push_mailbox({"key": "yt:abc", "title": "T"}); await bulk.push_mailbox({"key": "yt:def", "title": "U"})
        got = []
        async def put(r): got.append(r["key"])
        last, n = await bulk.ingest_once("0-0", put=put)
        assert got == ["yt:abc", "yt:def"] and n == 2
        last2, n2 = await bulk.ingest_once(last, put=put); assert n2 == 0
        assert "BULK CATALOGUE" in await bulk.report()
    run(go())


def test_vault_redis_lock_and_worker_bitrate():
    from services import vault
    async def go():
        await clean()
        assert await vault._claim("n:abc") is True and await vault._claim("n:abc") is False   # second machine: refused
        await vault._release("n:abc"); assert await vault._claim("n:abc") is True
    run(go())
    config.WORKER_MODE = True
    try:
        for secs in (200, 900, 1800):
            kbps = int(vault._bitrate(secs)[:-1])
            assert kbps * 1000 / 8 * secs <= 19 * 1048576, (secs, kbps)
        assert vault._bitrate(200) == config.VAULT_BITRATE
    finally:
        config.WORKER_MODE = False


def test_hindi_phase_drains_before_punjabi_and_same_title_never_twice():
    async def go():
        await clean()
        pj = {**rec(1, t="Punjabi hit one", a="Diljit", y=2026), "p": 2}
        hi = {**rec(2, t="Hindi old one", a="Kumar Sanu", y=1995), "p": 1}
        other = {**rec(3, t="Tamil one", a="X", y=2026), "p": 4}
        for r in (other, pj, hi):
            assert await bulk.enqueue(r) == 1
        assert [(await bulk.claim())["p"] for _ in range(3)] == [1, 2, 4]   # Hindi (even 1995) before Punjabi before the rest
        # same title, other singer / other video: refused
        assert await bulk.enqueue({**rec(5, t="Tum Hi Ho", a="Arijit Singh"), "p": 1}) == 1
        assert await bulk.enqueue({**rec(6, t="Tum Hi Ho", a="Mohit Chauhan"), "p": 1}) == 2
    run(go())

def test_other_language_is_skipped_but_unknown_and_hindi_pass():
    rec = {"id": "abcdefghijk", "t": "Kannale", "a": "Sonu Nigam", "d": 240, "p": 1}

    async def fetch(t):
        return "/tmp/x.mp3"

    async def store(k, t, s):
        return {"ok": 1}

    async def lang_kn(r):
        return "kannada"

    async def lang_bh(r):
        return "bhojpuri"

    async def lang_hi(r):
        return "hindi"

    async def lang_none(r):
        return ""

    async def lang_en(r):
        return "english"
    out = asyncio.get_event_loop().run_until_complete if False else None
    assert asyncio.run(bulk.process(rec, fetch, store, lang_kn))[0] == "skipped"
    assert asyncio.run(bulk.process(rec, fetch, store, lang_hi))[0] == "stored"
    assert asyncio.run(bulk.process({**rec, "p": 2}, fetch, store, lang_bh))[0] == "stored"
    assert asyncio.run(bulk.process(rec, fetch, store, lang_none))[0] == "skipped"  # Hindi/Punjabi phases: unconfirmed = not downloaded
    assert asyncio.run(bulk.process({**rec, "p": 3}, fetch, store, lang_none))[0] == "stored"  # global hits: JioSaavn may not list them

    async def lang_err(r):
        return None
    assert asyncio.run(bulk.process(rec, fetch, store, lang_err))[0] == "later"
    assert asyncio.run(bulk.process(rec, fetch, store, lang_en))[0] == "skipped"  # english only in the global-hits phase
    assert asyncio.run(bulk.process({**rec, "p": 3}, fetch, store, lang_en))[0] == "stored"

def test_global_phase_takes_only_top_songs_of_the_artist():
    async def go():
        await clean()
        await rstore.call("RPUSH", bulk.artists_key(3), "UCartist")

        async def ytm(fn, *a, **kw):
            if fn == "get_artist":
                return {"name": "Queen"}
            songs = [{"videoId": f"q{n:010d}", "title": f"Song Number {n}", "artists": [{"name": "Queen", "id": "UCartist"}], "duration": "3:30",
                      "videoType": "MUSIC_VIDEO_TYPE_ATV"} for n in range(30)]
            songs.insert(0, {"videoId": "other000000", "title": "Queen Cover Thing", "artists": [{"name": "Someone", "id": "UCother"}],
                             "duration": "3:30", "videoType": "MUSIC_VIDEO_TYPE_ATV"})
            return songs
        note = await bulk.crawl_step(ytm, gap=0)
        assert "top songs 20 queued" in note, note
        assert int(await rstore.call("ZCARD", bulk.QUEUE)) == 20
    run(go())

def test_year_sweep_order_and_clear_queue():
    plan = bulk.sweep_plan(2026)
    assert plan[0][:2] == (1, 2026) and (1, 2025, "Bollywood", "playlist") in plan
    ph1 = [x for x in plan if x[0] == 1]
    assert [x[1] for x in ph1] == sorted([x[1] for x in ph1], reverse=True) and ph1[-1][1] == 1990
    assert plan.index((2, 2026, "Punjabi", "playlist")) > plan.index((1, 1990, "Hindi", "new songs"))   # all Hindi years before Punjabi
    calls = []

    async def ytm(fn, *a, **kw):
        calls.append((fn, a))
        if fn == "search" and kw.get("filter") == "playlists":
            return [{"browseId": "VLPL123"}]
        if fn == "get_playlist":
            return {"tracks": [{"videoId": "pl000000001", "title": "Kesariya", "artists": [{"name": "Arijit Singh", "id": "U1"}], "duration_seconds": 268,
                                "videoType": "MUSIC_VIDEO_TYPE_ATV"}, {"videoId": "pl000000002", "title": "Clip", "artists": [{"name": "A", "id": "U2"}],
                                                                      "duration_seconds": 100, "videoType": "MUSIC_VIDEO_TYPE_ATV"}]}
        return [{"videoId": "sg000000001", "title": "Apna Bana Le", "artists": [{"name": "Arijit Singh", "id": "U1"}], "duration_seconds": 260, "year": "2026",
                 "videoType": "MUSIC_VIDEO_TYPE_ATV"},
                {"videoId": "sg000000002", "title": "Old Song", "artists": [{"name": "Z", "id": "U3"}], "duration_seconds": 250, "year": "2019",
                 "videoType": "MUSIC_VIDEO_TYPE_ATV"}]

    async def go():
        await clean()
        small = plan[:3]                        # playlist, top songs, superhit songs of 2026
        n1 = await bulk.sweep_step(ytm, gap=0, plan=small)
        assert "1 new" in n1, n1                # the 100-second clip is not queued
        n2 = await bulk.sweep_step(ytm, gap=0, plan=small)
        assert "1 new" in n2, n2                # the 2019 song of a 2026 search is dropped
        assert await bulk.sweep_step(ytm, gap=0, plan=small[:2]) is None
        got = await bulk.claim()
        assert got["y"] == 2026 and got["p"] == 1
        assert await bulk.clear_queue() == 1 and int(await rstore.call("ZCARD", bulk.QUEUE)) == 0
        assert await bulk.enqueue({"id": "sg000000001", "t": "Apna Bana Le", "a": "Arijit Singh", "d": 260, "y": 2026, "th": "", "al": ""}) == 1  # forgotten: can be queued again
    run(go())

CHART_CSV = """Rank,Previous Rank,Track Name,Artist Names,Periods on Chart,Views,Growth,YouTube URL
1,2,Pachtaoge,Arijit Singh & B Praak,3,62570325,0.07%,https://www.youtube.com/watch?v=PVxc5mIHVuQ
2,4,Psycho Saiyaan,Tanishk Bagchi & Dhvani Bhanushali & Sachet & Parmpara,10,28780289,0.1%,https://www.youtube.com/watch?v=G81Ospnlctw
46,60,Dhagala Lagali (Meet Bros Mika Singh & Jyotica Tangri),Meet Bros. & Mika Singh,3,4214210,0.04%,n/a
"""


def test_chart_csv_parse_year_and_import():
    rows = bulk.parse_chart_csv(CHART_CSV)
    assert [r["title"] for r in rows] == ["Pachtaoge", "Psycho Saiyaan", "Dhagala Lagali (Meet Bros Mika Singh & Jyotica Tangri)"]
    assert rows[0]["artists"] == ["Arijit Singh", "B Praak"] and rows[0]["vid"] == "PVxc5mIHVuQ" and rows[2]["vid"] == ""
    assert bulk.chart_year("youtube-charts-top-songs-in-weekly-20190912.csv") == 2019 and bulk.chart_year("x.csv", 2024) == 2024 and bulk.chart_year("x.csv") == 0

    async def ytm(fn, q, **kw):
        if "Pachtaoge" in q:
            return [{"videoId": "PVxc5mIHVu1", "title": "Pachtaoge", "artists": [{"name": "Arijit Singh"}, {"name": "B Praak"}], "duration_seconds": 270,
                     "videoType": "MUSIC_VIDEO_TYPE_ATV", "year": "2019"}]
        if "Psycho" in q:
            return [{"videoId": "PSYCHOSAIY1", "title": "Psycho Saiyaan", "artists": [{"name": "Tanishk Bagchi"}], "duration_seconds": 140,
                     "videoType": "MUSIC_VIDEO_TYPE_ATV"}]   # too short: not queued
        return []

    async def go():
        await clean()
        r = await bulk.import_chart(rows, 2019, ytm, gap=0)
        assert r["queued"] == 1 and r["skipped"] == 1 and r["unresolved"] == 1, r
        got = await bulk.claim()
        assert got["id"] == "PVxc5mIHVu1" and got["y"] == 2019 and got["p"] == 0
        r2 = await bulk.import_chart(rows, 2019, ytm, gap=0)          # the same week again: nothing new
        assert r2["queued"] == 0
    run(go())


def test_charts_first_fetch_relay_fallback_and_order():
    from services import charts
    import os
    os.environ["CF_PROXY_URLS"] = "https://a.workers.dev/,https://b.workers.dev/"
    os.environ["CF_PROXY_SECRET"] = "s"
    os.environ["YTM_CHARTS_URLS"] = "https://charts.youtube.com/charts/TopSongs/in/weekly/20261217,https://charts.youtube.com/charts/TopSongs/in/,https://charts.youtube.com/charts/TopSongs/"
    assert charts.parse_url("https://charts.youtube.com/charts/TopSongs/")["country"] == "global"
    assert charts.parse_url("https://charts.youtube.com/charts/TopSongs/in/weekly/20261217") == {"type": "TRACKS", "country": "in", "period": "WEEKLY"}
    answer = {"contents": [{"x": {"trackViews": [
        {"encryptedVideoId": "AAAAAAAAAA1", "name": "Kesariya", "artists": [{"name": "Arijit Singh"}], "rank": 1},
        {"encryptedVideoId": "AAAAAAAAAA2", "name": {"runs": [{"text": "Apna Bana Le"}]}, "artists": [{"name": "Arijit Singh"}, {"name": "Sachin-Jigar"}]},
        {"encryptedVideoId": "AAAAAAAAAA1", "name": "Kesariya", "artists": [{"name": "Arijit Singh"}]},
        {"name": "no id here", "artists": [{"name": "X"}]}]}}]}
    rows = charts.harvest(answer)
    assert [r["id"] for r in rows] == ["AAAAAAAAAA1", "AAAAAAAAAA2"] and rows[1]["t"] == "Apna Bana Le" and rows[1]["a"] == ["Arijit Singh", "Sachin-Jigar"]
    calls = []

    async def post(url, headers, payload):
        calls.append(url)
        if "workers.dev" in url:
            raise RuntimeError("HTTP 403")          # both relays down -> direct request
        assert payload["browseId"] and "selected_chart=TRACKS" in payload["query"] and "chart_params_id=weekly:0:0" in payload["query"] and "key=" in url
        return answer

    async def ytm(fn, vid):
        return {"videoDetails": {"lengthSeconds": "250", "thumbnail": {"thumbnails": [{"url": "http://t/x.jpg"}]}}}

    async def go():
        await clean()
        note = await charts.step(ytm, post, gap=0, year=2027)
        assert "2 queued" in note, note
        assert sum("workers.dev" in c for c in calls) == 4 and calls[-1].startswith("https://charts.youtube.com")
        await bulk.enqueue({"id": "SWEEPSONG01", "t": "Old Hit", "a": "Lata Mangeshkar", "d": 300, "y": 2027, "p": 1})
        first = await bulk.claim()
        assert first["id"] == "AAAAAAAAAA1" and first["p"] == 0          # charts come before the year sweep
        assert (await bulk.claim())["id"] == "AAAAAAAAAA2"
        n2 = await charts.step(ytm, post, gap=0, year=2027)              # next chart (in, weekly is the same key -> global next)
        assert n2 and "global" in n2, n2
        assert await charts.step(ytm, post, gap=0, year=2027) is None     # all fetched: the normal catalogue goes on
    run(go())


def test_catalogue_file_loads_once_queues_in_order_and_retries_failures():
    import csv, gzip, io, tempfile, os
    rows = [["p", "y", "t", "a", "v", "d"],
            ["1", "2026", "Kesariya", "Arijit Singh", "", "0"],
            ["1", "2026", "Unknown Song", "Nobody", "VIDEOIDAAA1", "0"],
            ["1", "2025", "Old Known", "Lata Mangeshkar", "", "0"],
            ["2", "2024", "Laembadgini", "Diljit Dosanjh", "", "200"],
            ["1", "2023", "Flaky", "Singer One", "", "0"]]
    buf = io.StringIO(); csv.writer(buf, lineterminator="\n").writerows(rows)
    path = os.path.join(tempfile.mkdtemp(), "c.csv.gz"); open(path, "wb").write(gzip.compress(buf.getvalue().encode()))
    flaky = {"n": 0}

    def item(vid, t, a, d=240):
        return {"videoId": vid, "title": t, "artists": [{"name": a}], "duration_seconds": d, "videoType": "MUSIC_VIDEO_TYPE_ATV"}

    async def ytm(fn, *a, **kw):
        if fn == "search":
            q = a[0]
            if "Kesariya" in q: return [item("KESARIYA001", "Kesariya", "Arijit Singh", 268)]
            if "Laembadgini" in q: return [item("LAEMBADGIN1", "Laembadgini", "Diljit Dosanjh", 201)]
            if "Flaky" in q:
                flaky["n"] += 1
                if flaky["n"] == 1: raise RuntimeError("429")
                return [item("FLAKYSONG01", "Flaky", "Singer One")]
            return []
        if fn == "get_song":
            return {"videoDetails": {"title": "Unknown Song (Official Video)", "lengthSeconds": "230", "musicVideoType": "MUSIC_VIDEO_TYPE_OMV",
                                     "thumbnail": {"thumbnails": [{"url": "http://t/x.jpg"}]}}}

    async def go():
        await clean()
        await bulk.mark_seen("yt:OLDKNOWN001", "Old Known", "Lata Mangeshkar")
        bulk.CATALOG_FILE = path
        assert await bulk.load_catalog(path) == 5 and await bulk.load_catalog(path) == 0           # loaded once
        note = await bulk.src_step(ytm, batch=10, par=2)
        assert "3 queued" in note and "1 known" in note, note                                      # Kesariya, Unknown (video fallback), Laembadgini
        assert int(await rstore.call("ZCARD", bulk.SRC)) == 1                                       # 'Flaky' failed once: back in the list, in place
        order = [(await bulk.claim())["id"] for _ in range(3)]
        assert order == ["KESARIYA001", "VIDEOIDAAA1", "LAEMBADGIN1"], order                       # Hindi 2026 first, Punjabi after
        assert "1 queued" in await bulk.src_step(ytm, batch=10, par=2)                              # second try works
        assert await bulk.src_step(ytm) is None                                                     # file used up: the normal crawl goes on
    run(go())


def test_language_check_down_puts_song_back_without_using_a_try():
    rec = {"id": "abcdefghijk", "t": "Kesariya", "a": "Arijit Singh", "d": 240, "p": 1}

    async def fetch(t):
        return "/tmp/x.mp3"

    async def store(k, t, s):
        return {"ok": 1}

    async def lang_err(r):
        return None

    async def go():
        await clean()
        out, _ = await bulk.process(rec, fetch, store, lang_err)
        assert out == "later"
        await bulk.finish(rec, out)
        assert int(await rstore.call("ZCARD", bulk.QUEUE)) == 1 and await rstore.call("HGET", bulk.TRIES, rec["id"]) is None
    run(go())


def test_dataset_link_is_tried_first_checked_and_falls_back_to_search():
    import csv, gzip, io, tempfile, os
    rows = [["p", "y", "t", "a", "v", "d"],
            ["1", "2026", "Good Link Song", "Singer A", "GOODLINK001", "0"],       # link valid -> no search needed
            ["1", "2025", "Wrong Video", "Singer B", "WRONGVID001", "0"],          # link is another song -> search
            ["1", "2024", "Dead Video", "Singer C", "DEADVIDEO01", "0"],           # link raises -> search
            ["1", "2023", "User Upload", "Singer D", "UGCUPLOAD01", "0"],          # not an official upload -> search
            ["1", "2022", "Long Cut", "Singer E", "LONGCUT0001", "200"],           # other length than the file says -> search
            ["3", "2021", "Global Hit", "Star F", "", "0"],
            ["1", "2020", "Known Already", "Singer G", "KNOWNID0001", "0"]]
    buf = io.StringIO(); csv.writer(buf, lineterminator="\n").writerows(rows)
    path = os.path.join(tempfile.mkdtemp(), "c.csv.gz"); open(path, "wb").write(gzip.compress(buf.getvalue().encode()))
    calls = {"search": [], "get_song": []}

    def item(vid, t, a, d=240):
        return {"videoId": vid, "title": t, "artists": [{"name": a}], "duration_seconds": d, "videoType": "MUSIC_VIDEO_TYPE_ATV"}

    def det(t, d, vt="MUSIC_VIDEO_TYPE_OMV"):
        return {"playabilityStatus": {"status": "OK"}, "videoDetails": {"title": t, "lengthSeconds": str(d), "musicVideoType": vt,
                                                                        "thumbnail": {"thumbnails": [{"url": "http://t/x.jpg"}]}}}

    async def ytm(fn, *a, **kw):
        if fn == "get_song":
            calls["get_song"].append(a[0])
            return {"GOODLINK001": det("Good Link Song (Official Video)", 250),
                    "WRONGVID001": det("Something Completely Different", 250),
                    "UGCUPLOAD01": det("User Upload", 250, "MUSIC_VIDEO_TYPE_UGC"),
                    "LONGCUT0001": det("Long Cut (Extended Mix)", 420)}.get(a[0]) if a[0] != "DEADVIDEO01" else (_ for _ in ()).throw(RuntimeError("gone"))
        calls["search"].append(a[0])
        q = a[0]
        for name, vid in (("Wrong Video", "SEARCHWRONG"), ("Dead Video", "SEARCHDEAD1"), ("User Upload", "SEARCHUGC01"), ("Long Cut", "SEARCHLONG1"), ("Global Hit", "SEARCHGLOB1")):
            if name in q:
                return [item(vid, name, q.split(name)[1].strip(), 200 if name == "Long Cut" else 240)]
        return []

    async def go():
        await clean()
        await bulk.mark_seen("yt:KNOWNID0001", "Known Already", "Singer G")
        bulk.CATALOG_FILE = path
        await bulk.load_catalog(path)
        note = await bulk.src_step(ytm, batch=12, par=2)
        assert "6 queued" in note and "1 known" in note, note
        ids = []
        while (r := await bulk.claim()):
            ids.append(r["id"])
        assert ids[0] == "GOODLINK001", ids                                        # newest, taken straight from its link
        assert set(ids) == {"GOODLINK001", "SEARCHWRONG", "SEARCHDEAD1", "SEARCHUGC01", "SEARCHLONG1", "SEARCHGLOB1"}, ids
        assert not any("Good Link Song" in q for q in calls["search"]), calls["search"]   # the valid link needed no search
        assert "KNOWNID0001" not in calls["get_song"]                                      # known songs cost no YouTube lookup at all
    run(go())


def test_new_catalogue_file_replaces_the_waiting_list_and_known_rows_are_skipped_fast():
    import csv, gzip, io, tempfile, os
    def mk(rows):
        buf = io.StringIO(); csv.writer(buf, lineterminator="\n").writerows([["p", "y", "t", "a", "v", "d"]] + rows)
        path = os.path.join(tempfile.mkdtemp(), "c.csv.gz"); open(path, "wb").write(gzip.compress(buf.getvalue().encode())); return path
    a = mk([["1", "2026", f"Old Song {i}", f"Old Artist {i}", "", "0"] for i in range(30)])
    b = mk([["1", "2026", f"Old Song {i}", f"Old Artist {i}", "", "0"] for i in range(30)] + [["1", "2026", "Brand New Tune", "New Artist", "", "0"]])
    async def ytm(fn, *x, **kw):
        if fn == "search":
            return [{"videoId": "NEWTUNE0001", "title": "Brand New Tune", "artists": [{"name": "New Artist"}], "duration_seconds": 200, "videoType": "MUSIC_VIDEO_TYPE_ATV"}] if "Brand New" in x[0] else []
    async def go():
        await clean()
        assert await bulk.load_catalog(a) == 30
        for i in range(30):
            await bulk.mark_seen(f"yt:OLD{i:08d}", f"Old Song {i}", f"Old Artist {i}")
        bulk.CATALOG_FILE = b
        assert await bulk.load_catalog(b) == 31                                    # new file: list rebuilt
        note = await bulk.src_step(ytm, batch=12, par=2)
        assert "1 queued" in note and "30 known" in note, note                     # 30 known rows skipped in one go
        assert (await bulk.claim())["id"] == "NEWTUNE0001"
    run(go())


if __name__ == "__main__":
    if not URL:
        print("skipped: set REDIS_TEST_URL"); sys.exit(0)
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f(); print("ok", n)
