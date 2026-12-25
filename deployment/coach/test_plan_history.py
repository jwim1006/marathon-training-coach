"""Offline checks for the Notion plan store, the training history and the post-run check-in."""
from datetime import date, datetime, timedelta, timezone
import email.message
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp())
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import activity_message
import coach_bot
import coach_check
import garmin_fetcher
import history
import marathon_pages
import notion_api
import notion_plan
import plan_store
import utils
import workout_analysis
import workout_notes
from notion_api import NotionError

PAGE = "0123456789abcdef0123456789abcdef"


class FakeNotion(notion_api.Notion):
    """In-memory Notion behind the real client's request(), so payload shapes are exercised."""

    def __init__(self):
        super().__init__("token")
        self.blocks, self.sources, self.pages, self.markdowns = [], {}, {}, {}
        self.down, self.calls = False, []

    def request(self, method, path, body=None, query=None, repeatable=None):
        self.calls.append((method, path))
        if self.down:
            raise NotionError("Notion unreachable")
        kind, _, rest = path.partition("/")
        if method == "GET" and kind == "blocks":
            return {"results": self.blocks, "has_more": False, "next_cursor": None}
        if method == "GET" and path.endswith("/markdown"):
            return {"markdown": self.markdowns.get(rest.split("/")[0], "")}
        if method == "GET" and kind == "databases":
            return {"data_sources": [{"id": "ds-" + rest}]}
        if method == "POST" and path == "databases":
            title = body["title"][0]["text"]["content"]
            self.blocks.append({"id": title, "type": "child_database", "child_database": {"title": title}})
            self.sources["ds-" + title] = body["initial_data_source"]["properties"]
            return {"id": title}            # the partial response the API may give
        if method == "POST" and path.endswith("/query"):
            source = path.split("/")[1]
            if source not in self.sources:
                raise NotionError("not found", 404)
            wanted = {v for _, v in query}
            return {"results": [{"id": i, "in_trash": p["trash"], "properties":
                                 {k: v for k, v in p["props"].items() if k in wanted}}
                                for i, p in self.pages.items() if p["source"] == source], "has_more": False}
        if method == "POST" and path == "pages":
            new = f"page{len(self.pages) + len(self.markdowns)}"
            if "page_id" in body["parent"]:
                self.markdowns[new] = body["markdown"]
                title = body["properties"]["title"]["title"][0]["text"]["content"]
                self.blocks.append({"id": new, "type": "child_page", "child_page": {"title": title}})
            else:
                source = body["parent"]["data_source_id"]
                blank = {k: self.typed(source, k, None) for k in self.sources[source]}
                self.pages[new] = {"source": source, "trash": False, "props": {
                    **blank, **{k: self.typed(source, k, v) for k, v in body["properties"].items()}}}
            return {"id": new}
        if method == "PATCH" and kind == "blocks":
            self.blocks += [{"id": f"b{len(self.blocks)}", **b} for b in body["children"]]
            return {}
        if method == "PATCH" and path.endswith("/markdown"):
            self.markdowns[rest.split("/")[0]] = body["replace_content"]["new_str"]
            return {}
        if method == "PATCH" and kind == "pages":
            page = self.pages[rest]
            page["trash"] = body.get("in_trash", page["trash"])
            page["props"].update({k: self.typed(page["source"], k, v) for k, v in body.get("properties", {}).items()})
            return {}
        raise AssertionError((method, path))

    def typed(self, source, name, value):
        kind = next(iter(self.sources[source][name]))       # KeyError = a column the schema lacks
        if value is not None:
            assert list(value) == [kind], (name, value, kind)
        return {"type": kind, kind: value[kind] if value else ([] if kind in ("title", "rich_text") else None)}


class Isolated(unittest.TestCase):
    """A fresh config directory, with Notion connected to a fake."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.dir.cleanup)
        self.config = Path(self.dir.name) / "marathon-training-coach"
        self.config.mkdir()
        env = {"XDG_CONFIG_HOME": self.dir.name, "NOTION_TOKEN": "t", "NOTION_PAGE_ID": PAGE}
        for patch in (mock.patch.dict(os.environ, env), mock.patch.object(history, "CONFIG_DIR", str(self.config)),
                      mock.patch.object(history, "DB_FILE", str(self.config / "history.db"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.notion = FakeNotion()
        self.new_process()
        self.addCleanup(setattr, plan_store, "_store", None)

    def new_process(self):
        plan_store._store = plan_store.PlanStore(self.notion)
        return plan_store._store

    def seed(self, **tables):
        path = self.config / "seed.json"
        path.write_text(json.dumps({"plan_markdown": "# Plan", **tables}), encoding="utf-8")
        return str(path)

    def write(self, name, data):
        (self.config / name).write_text(json.dumps(data), encoding="utf-8")


class NotionClientTests(unittest.TestCase):
    def call(self, answers, *args, **kwargs):
        def respond(*_, **__):
            answer = answers.pop(0)
            if isinstance(answer, int):
                headers = email.message.Message()
                headers["Retry-After"] = "1"
                raise urllib.error.HTTPError("u", answer, "x", headers, io.BytesIO(b'{"code":"c","message":"m"}'))
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(json.dumps(answer).encode())
        with mock.patch("urllib.request.urlopen", respond), mock.patch("time.sleep"):
            return notion_api.Notion("secret").request(*args, **kwargs)

    def test_rate_limit_is_retried_even_for_creates(self):
        self.assertEqual(self.call([429, 529, {"id": "x"}], "POST", "pages", {}), {"id": "x"})

    def test_uncertain_create_is_not_repeated(self):
        for failure in (503, urllib.error.URLError("reset")):
            answers = [failure, {"id": "duplicate"}]
            with self.assertRaises(NotionError):
                self.call(answers, "POST", "pages", {})
            self.assertEqual(len(answers), 1)

    def test_reads_survive_a_blip_and_errors_hide_the_token(self):
        self.assertEqual(self.call([503, {"ok": 1}], "GET", "x"), {"ok": 1})
        with self.assertRaises(NotionError) as caught:
            self.call([401], "GET", "x")
        self.assertNotIn("secret", str(caught.exception))

    def test_page_id_from_links(self):
        want = "01234567-89ab-cdef-0123-456789abcdef"
        for link in (PAGE, want, f"https://www.notion.so/me/Marathon-{PAGE}?pvs=4", f"https://app.notion.com/p/{PAGE}",
                     f"https://app.notion.com/p/Race-{PAGE}?pvs=12"):
            self.assertEqual(notion_api.parse_id(link), want)
        with self.assertRaises(NotionError):
            notion_api.parse_id("https://www.notion.so/marathon")

    def test_long_text_is_split_and_rejoined(self):
        text = "x" * 4500
        value = notion_api.to_property("rich_text", text)
        self.assertEqual([len(t["text"]["content"]) for t in value["rich_text"]], [2000, 2000, 500])
        self.assertEqual(notion_api.from_property({"type": "rich_text", **value}), text)


class PlanStoreTests(Isolated):
    RACE = {"Race": "Test Marathon", "Date": "2030-12-01", "Distance km": 42.195, "Status": "Planned", "Target": "3:00:00"}

    def test_setup_is_a_dry_run_first_then_idempotent_and_keeps_edits(self):
        self.write("marathons.json", [{"race_name": "Old Race", "race_date": "2020-04-05", "distance_km": 42.195,
                                       "finish_time": "3:30:00", "status": "completed"}])
        seed = self.seed(Races=[self.RACE], Weeks=[{"Week": "2030-11-25", "Start": "2030-11-25", "Target km": "50"}])
        self.assertTrue(notion_plan.setup(seed, False)["dry_run"])
        self.assertEqual(self.notion.blocks, [])
        self.assertEqual(notion_plan.setup(seed, True)["rows_added"], {"Races": 2, "Weeks": 1})
        page = [(b.get(b["type"]) or {}).get("title") or b["type"] for b in self.notion.blocks]
        self.assertEqual(page, ["heading_2", "paragraph", "Weeks", "Checkpoints", "Races", "heading_2", "paragraph",
                                "Training plan", "heading_2", "paragraph", "Marathon comparison", "Training blocks", "Months"])
        plan_store.store().upsert("Weeks", "2030-11-25", {"Target km": "60"})
        self.new_process()
        self.assertEqual(notion_plan.setup(seed, True), {"created": [], "rows_added": {}})
        self.assertEqual(len(self.notion.blocks), len(page))
        self.assertEqual(plan_store.store().read("Weeks")[0]["Target km"], "60")
        self.assertEqual(notion_plan.retire_local(True)["status"], "moved aside")
        self.assertFalse((self.config / "marathons.json").exists())
        self.assertEqual([r["race_name"] for r in plan_store.load_races()], ["Old Race", "Test Marathon"])

    def test_retire_refuses_while_a_race_is_missing(self):
        notion_plan.setup(self.seed(), True)
        self.write("marathons.json", [{"race_name": "Late addition", "race_date": "2031-01-01"}])
        with self.assertRaises(NotionError):
            notion_plan.retire_local(True)
        self.assertTrue((self.config / "marathons.json").exists())

    def test_edit_in_notion_is_seen_next_time_and_outage_uses_last_copy(self):
        notion_plan.setup(self.seed(Races=[self.RACE]), True)
        row = next(p for p in self.notion.pages.values() if p["source"] == "ds-Races")
        row["props"]["Date"]["date"] = {"start": "2030-12-08"}      # the athlete moves the race on a phone
        self.new_process()
        self.assertEqual(utils.load_marathons()[0]["race_date"], "2030-12-08")
        self.notion.down = True
        self.new_process()
        shown = notion_plan.show(today=date(2030, 12, 2))
        self.assertEqual(shown["upcoming_races"][0]["race_date"], "2030-12-08")
        self.assertIn("warning", shown)
        with self.assertRaises(NotionError):        # and nothing is written on the side
            plan_store.save_race({"race_name": "New", "race_date": "2031-01-01"})
        self.assertFalse((self.config / "marathons.json").exists())

    def test_recreated_table_is_found_again(self):
        notion_plan.setup(self.seed(Races=[self.RACE]), True)
        ids = plan_store.store()._ids()
        plan_store.store()._save_ids({**ids, "Races": "ds-gone"})
        self.new_process()
        self.assertEqual(len(plan_store.load_races()), 1)

    def test_phase_counts_down_to_the_marathon_not_the_triathlon(self):
        soon = {"race_name": "Tri", "race_date": "2090-08-01", "distance_km": 21.1}
        off = {"race_name": "Off", "race_date": "2090-07-01", "distance_km": 42.195, "status": "cancelled"}
        main = {"race_name": "Main", "race_date": "2090-12-01", "distance_km": 42.195}
        self.assertEqual(utils.get_next_marathon([main, off, soon])["race_name"], "Main")
        self.assertEqual(utils.get_next_marathon([soon])["race_name"], "Tri")

    def test_checkpoints_fall_due_and_close(self):
        notion_plan.setup(self.seed(Checkpoints=[{"Checkpoint": "10K", "Date": "2030-05-01", "Status": "Planned"}]), True)
        self.assertEqual(notion_plan.show(today=date(2030, 4, 30))["checkpoints_due"], [])
        self.assertEqual(len(notion_plan.show(today=date(2030, 5, 1))["checkpoints_due"]), 1)
        with self.assertRaises(NotionError):
            notion_plan.checkpoint("5K", "Passed", "typo in the name")
        notion_plan.checkpoint("10K", "Passed", "38:20")
        self.new_process()
        shown = notion_plan.show(today=date(2030, 5, 2))
        self.assertEqual((shown["checkpoints_due"], shown["checkpoints_done"][0]["Result"]), ([], "38:20"))

    def test_without_notion_races_stay_in_the_local_file(self):
        with mock.patch.dict(os.environ, {"NOTION_TOKEN": ""}):
            plan_store.save_race({"race_name": "Local", "race_date": "2090-01-01"})
            self.assertEqual(utils.load_marathons()[0]["race_name"], "Local")
            self.assertTrue(plan_store.remove_race("local"))
        self.assertEqual(self.notion.calls, [])


def activity(i, start, km=10.0, minutes=60.0, hr=140, kind="Run", local=None):
    a = {"id": i, "type": kind, "name": f"a{i}", "start_date": start, "distance": km * 1000,
         "moving_time": minutes * 60, "average_heartrate": hr}
    return {**a, "start_date_local": local} if local else a


class HistoryTests(Isolated):
    def test_strava_copy_in_another_time_zone_is_not_counted_twice(self):
        db = history.connect()
        history.upsert(db, "garmin", [activity(1, "2026-07-05T09:00:10Z")])
        history.upsert(db, "strava", [activity(2, "2026-07-05T08:00:00Z", local="2026-07-05T09:00:00Z"),
                                      activity(3, "2026-07-05T17:00:00Z", local="2026-07-05T18:00:00Z")])
        self.assertEqual([r["id"] for r in history.load(db)], ["1", "3"])

    def test_duplicate_across_midnight(self):
        db = history.connect()
        history.upsert(db, "garmin", [activity(1, "2026-07-06T00:01:00Z")])
        history.upsert(db, "strava", [activity(2, "x", local="2026-07-05T23:59:00Z")])
        self.assertEqual(history.load(db, date(2026, 7, 5), date(2026, 7, 5)), [])

    def test_week_numbers(self):
        db = history.connect()
        history.upsert(db, "garmin", [
            activity(1, "2026-07-06T07:00:00Z", 10, 62, 138), activity(2, "2026-07-09T07:00:00Z", 16, 72, 175),
            activity(3, "2026-07-12T07:00:00Z", 30, 150, 168), activity(4, "2026-07-07T18:00:00Z", 0, 25, 100, "WeightTraining"),
            activity(5, "2026-07-08T18:00:00Z", 0, 5, 100, "WeightTraining"), activity(6, "2026-07-13T07:00:00Z")])
        n = history.week(db, date(2026, 7, 8))
        self.assertEqual((n["week"], n["km"], n["longest_km"], n["easy_run_hr"], n["strength_sessions"]),
                         ("2026-07-06", 56.0, 30.0, 138, 1))
        self.assertIsNone(n["fitness"])     # under six weeks of data

    def test_steady_load_converges(self):
        first = date(2025, 1, 1)
        acts = [{"day": (first + timedelta(days=i)).isoformat(), "type": "Run", "km": 10, "minutes": 60, "hr": utils.VT1_HR}
                for i in range(400)]
        fit = history.fitness(acts, first + timedelta(days=399))
        self.assertAlmostEqual(fit["fitness_ctl"], 100, delta=0.1)
        self.assertAlmostEqual(fit["form_tsb"], 0, delta=0.1)

    def test_block_leaves_out_race_week_and_compare_lines_up(self):
        db = history.connect()
        races = [{"race_name": "Past", "race_date": "2026-04-12", "distance_km": 42.195, "finish_time": "3:10:00"},
                 {"race_name": "Next", "race_date": "2026-12-06", "distance_km": 42.195}]
        acts, n = [], 0
        for race, km in (("2026-04-12", 20), ("2026-12-06", 25)):
            week_one = history.monday(date.fromisoformat(race)) - timedelta(weeks=15)
            for w in range(16):
                n += 1
                acts.append(activity(n, f"{week_one + timedelta(weeks=w, days=6)}T09:00:00Z", 42.2 if w == 15 else km + w, 200))
        history.upsert(db, "garmin", acts)
        block = history.blocks(db, races, date(2026, 5, 1))[0]
        self.assertEqual((block["weeks"], block["peak_week_km"], block["longest_run_km"], block["average_week_km"]),
                         (15, 34, 34, 27))
        start = date(2026, 8, 17)           # Monday, 16 weeks before Next
        self.assertEqual(history.compare(db, races, start)["status"], "block not under way")
        for today, weeks in ((start + timedelta(days=6), 1), (start + timedelta(days=7), 1), (start + timedelta(weeks=5, days=2), 5)):
            c = history.compare(db, races, today)
            self.assertEqual((c["weeks_completed"], len(c["current"]["weekly_km"]), len(c["previous"][0]["weekly_km"])),
                             (weeks,) * 3)
            self.assertEqual(c["current"]["weekly_km"][0] - c["previous"][0]["weekly_km"][0], 5)

    def test_import_stops_on_first_error_and_resumes(self):
        db = history.connect()
        total = [{"activityId": i} for i in range(1, 251)]
        convert = lambda a: activity(a["activityId"], f"2020-01-01T{a['activityId'] % 24:02d}:00:00Z")

        class Client:
            fail_at, asked = 100, []

            def get_activities(self, start, limit):
                self.asked.append(start)
                if start == self.fail_at:
                    raise RuntimeError("429")
                return total[start:start + limit]

        client = Client()
        first = history.import_garmin(db, client, convert, pause=0)
        self.assertEqual((first["status"], first["next_offset"], client.asked), ("stopped", 100, [0, 100]))
        client.fail_at = None
        self.assertEqual(history.import_garmin(db, client, convert, pause=0)["status"], "complete")
        self.assertEqual(client.asked, [0, 100, 100, 200])
        self.assertEqual(history.status(db)["sources"][0]["activities"], 250)

    LAPS = [{"distance": 1000, "moving_time": 240, "elapsed_time": 250, "average_heartrate": 170, "max_heartrate": 180}]

    def test_sync_without_the_extra_fields_does_not_blank_them(self):
        db = history.connect()
        run = activity(1, "2030-07-06T07:00:00Z")
        history.upsert(db, "garmin", [{**run, "elapsed_time": 3660, "max_heartrate": 181, "event": "race"}])
        history.upsert(db, "garmin", [run])
        self.assertEqual(tuple(db.execute("SELECT elapsed_minutes, max_hr, event FROM activity_extras").fetchone()),
                         (61, 181, "race"))

    def test_lap_import_respects_the_limit_stops_on_error_and_resumes(self):
        db = history.connect()
        history.upsert(db, "garmin", [activity(i, f"2030-07-0{i}T07:00:00Z") for i in range(1, 5)])
        history.queue_sessions(db, [{"id": i, "kind": "race"} for i in range(1, 5)])

        class Client:
            fail, asked = None, []

            def get_activity_splits(self, i):
                self.asked.append(i)
                if i == self.fail:
                    raise RuntimeError("429")
                return {"lapDTOs": [{}] if i != "4" else []}

        client, convert = Client(), lambda lap: self.LAPS[0]
        self.assertEqual(history.import_laps(db, client, convert, 1, pause=0)["still_queued"], 3)
        client.fail = "2"
        stopped = history.import_laps(db, client, convert, 9, pause=0)
        self.assertEqual((stopped["status"], stopped["still_queued"]), ("stopped", 3))
        client.fail = None
        self.assertEqual(history.import_laps(db, client, convert, 9, pause=0)["still_queued"], 0)
        history.import_laps(db, client, convert, 9, pause=0)
        self.assertEqual(client.asked, ["1", "2", "2", "3", "4"])       # nothing stored is asked for again

    def test_bad_session_list_queues_nothing(self):
        db = history.connect()
        history.upsert(db, "garmin", [activity(1, "2030-07-01T07:00:00Z")])
        for bad in ({"id": 99, "kind": "race"}, {"id": 1, "kind": "nonsense"}):
            with self.assertRaises(ValueError):
                history.queue_sessions(db, [{"id": 1, "kind": "race"}, bad])
        self.assertEqual(history.status(db)["laps_still_queued"], 0)

    def test_analysed_runs_are_folded_in_and_the_chosen_kind_is_kept(self):
        run = activity(1, "2030-07-01T07:00:00Z", 30, 150)
        copy = activity(2, "2030-07-01T07:01:00Z", 30, 150)
        self.write("activities_cache_garmin.json", [run])
        self.write("activities_cache.json", [copy])
        self.write("activity_details_cache_garmin.json", {"1": {**run, "laps": self.LAPS * 30}})
        self.write("activity_details_cache.json", {"2": {**copy, "laps": self.LAPS * 30}})
        db = history.connect()
        history.sync_caches(db)
        shown = history.sessions(db)
        self.assertEqual([(s["source"], s["kind"], s["laps"], s["pace"]) for s in shown], [("garmin", "long_run", 30, "5:00")])
        self.assertEqual(history.session_laps(db, "1")["laps"][0]["pace"], "4:00")
        history.queue_sessions(db, [{"id": 1, "kind": "race"}])
        history.sync_caches(db)
        self.assertEqual([len(history.sessions(db, k)) for k in ("race", "long_run")], [1, 0])

    def test_session_kinds(self):
        def reps(n, metres, pace=240):
            rest = {"distance": 200, "moving_time": 90, "average_heartrate": 120}
            rep = {"distance": metres, "moving_time": metres / 1000 * pace, "average_heartrate": utils.VT1_HR + 10}
            return [dict(x) for _ in range(n) for x in (rep, rest)]
        for laps, km, kind in ((reps(12, 400), 7, "short_reps"), (reps(6, 1000), 8, "km_reps"),
                               (reps(3, 4000), 13, "long_reps"), (reps(1, 8000), 9, "tempo")):
            self.assertEqual(history.session_kind(laps, km), kind)
        self.assertEqual(history.session_kind([], 10, "race"), "race")
        slow_start = reps(3, 4000)
        slow_start[0]["average_heartrate"] = utils.VT1_HR - 5
        self.assertEqual(history.session_kind(slow_start, 13), "long_reps")
        self.assertEqual(history.session_kind(reps(3, 4000)[::2], 12), "tempo")      # one continuous run

    def test_cached_laps_take_the_race_flag_from_the_activity_list(self):
        run = activity(1, "2030-07-01T07:00:00Z", 42.2, 200)
        self.write("activity_details_cache_garmin.json", {"1": {**run, "laps": self.LAPS * 42}})
        db = history.connect()
        history.upsert(db, "garmin", [{**run, "event": "race"}])
        history.sync_caches(db)
        self.assertEqual(history.sessions(db)[0]["kind"], "race")

    def test_garmin_payload_keeps_elapsed_time_max_hr_and_event(self):
        from garmin_fetcher import GarminProvider
        got = GarminProvider._convert_activity({"activityId": 1, "elapsedDuration": 100.5, "maxHR": 188.0,
                                                "eventType": {"typeKey": "race"}})
        self.assertEqual((got["elapsed_time"], got["max_heartrate"], got["event"]), (100.5, 188, "race"))
        self.assertEqual(GarminProvider._convert_activity({"activityId": 1})["event"], "")

    def test_weekly_review_saves_numbers_and_republishing_keeps_words(self):
        self.write("activities_cache_garmin.json", [activity(1, "2026-07-06T07:00:00Z", 12, 72, 139)])
        notion_plan.setup(self.seed(Weeks=[{"Week": "2026-07-06", "Start": "2026-07-06", "Target km": "50"}]), True)
        notion_plan.review(date(2026, 7, 12), "none", "Good week")
        notion_plan.month_review("2026-07", "Solid")
        notion_plan.publish_history()
        self.new_process()
        week = plan_store.store().read("Weeks")
        self.assertEqual((len(week), week[0]["Target km"], week[0]["Actual km"], week[0]["Review"]), (1, "50", 12, "Good week"))
        self.assertEqual(plan_store.store().read("Months")[0]["Review"], "Solid")


def lap(metres, seconds, hr):
    return {"distance": metres, "moving_time": seconds, "average_heartrate": hr, "max_heartrate": hr + 5,
            "average_speed": metres / seconds}


class MarathonPageTests(Isolated):
    RACE = {"Race": "City Marathon", "Date": "2026-10-18", "Distance km": 42.195, "Status": "Completed", "Finish": "3:10:00"}

    def fill(self):
        """Three days in the week of 14 September 2026: reps, a named easy run with gym, a long run."""
        db = history.connect()
        history.upsert(db, "garmin", [
            {**activity(1, "2026-09-15T07:00:00Z", 12, 60, 170), "name": "Town Running"},
            {**activity(2, "2026-09-16T07:00:00Z", 8, 50, 135), "name": "Easy | with *friends*"},
            {**activity(3, "2026-09-16T18:00:00Z", 0, 9, 90, "WeightTraining"), "elapsed_time": 20 * 60},
            {**activity(4, "2026-09-20T07:00:00Z", 30, 150, 165), "name": "Town Running"},
            {**activity(5, "2026-10-18T09:00:00Z", 42.5, 190, 182), "name": "Town Running"}])
        reps = [lap(2000, 720, 140)] + [x for _ in range(5) for x in (lap(1000, 245, 188), lap(400, 180, 150))]
        history.save_laps(db, "garmin", 1, reps, "km_reps")
        return db

    def test_page_shows_the_week_like_a_training_sheet(self):
        notion_plan.setup(self.seed(Races=[self.RACE]), True)
        page = marathon_pages.block_page(self.fill(), plan_store.load_races()[0], plan_store.load_races(),
                                         marathon_pages.key_sessions(history.connect()))
        rows = [l for l in page.splitlines() if l.startswith("| **")]
        self.assertEqual(len(rows), 16)
        week = next(l for l in rows if "14 Sep" in l)
        cells = [c.strip() for c in week.replace("\\|", "/").strip("|").split(" | ")]
        self.assertEqual(cells[1], "Rest")
        self.assertIn("5 × 1000 m @ 4:05", cells[2])
        self.assertIn("Easy / with \\*friends\\*", cells[3])    # titles cannot break the table
        self.assertIn("Gym 20 min", cells[3])
        self.assertIn("**30.0 km @ 5:00**", cells[7])
        self.assertEqual(cells[8], "**50**")
        self.assertIn("City Marathon, 3:10:00", rows[-1])
        self.assertIn("**0**", rows[-1])                          # the race is not training distance

    def test_the_athletes_session_name_beats_the_detected_reps(self):
        lap = lambda m, s, hr: {"distance": m, "moving_time": s, "average_heartrate": hr, "max_heartrate": hr,
                                "average_speed": m / s}
        laps = [lap(2000, 720, 140)] + [x for _ in range(5) for x in (lap(1000, 245, 188), lap(400, 180, 150))]
        cell = lambda name: marathon_pages.day_cell(
            [{"id": "1", "type": "Run", "name": name, "km": 7, "minutes": 35, "hr": 170}],
            {"1": {"kind": "km_reps", "laps": laps}})
        self.assertIn("1k + 400m jog x 5 (reps @ 4:05)", cell("1k + 400m jog x 5"))
        self.assertIn("400m x 16<br />", cell("400m x 16"))      # count disagrees: no guessed pace
        self.assertIn("5 × 1000 m @ 4:05", cell("Town Running"))

    def test_notes_survive_a_rebuild(self):
        notion_plan.setup(self.seed(Races=[self.RACE]), True)
        self.fill()
        notion_plan.publish_history()
        row = plan_store.store().read("Training blocks")[0]["_id"]
        self.assertIn(marathon_pages.NOTES_START, self.notion.markdowns[row])
        self.notion.markdowns[row] += "\n\nFelt great.\n\n## My heading\n\nMore."
        self.new_process()
        notion_plan.publish_history()
        text = self.notion.markdowns[row]
        self.assertTrue(text.endswith("Felt great.\n\n## My heading\n\nMore."))
        self.assertEqual((text.count("## Week by week"), text.count("\n## Notes")), (1, 1))
        compare = self.notion.markdowns[plan_store.store().page_id(plan_store.COMPARE_PAGE)]
        self.assertIn("City Marathon 2026", compare)

    def test_only_the_block_under_way_is_refreshed_each_week(self):
        later = {"Race": "Next Marathon", "Date": "2027-12-05", "Distance km": 42.195, "Status": "Planned"}
        notion_plan.setup(self.seed(Races=[self.RACE, later], Weeks=[
            {"Week": "2027-08-16", "Start": "2027-08-16", "Target km": "65"}]), True)
        db, store, races = self.fill(), plan_store.store(), plan_store.load_races()
        run = lambda day: marathon_pages.publish(db, store, races, current_only=True, today=day)
        self.assertEqual(run(date(2027, 3, 1)), [])
        self.assertEqual(run(date(2027, 8, 22)), ["Next Marathon"])
        row = plan_store.find_row(store.read("Training blocks"), "Race", "Next Marathon")
        self.assertIn("Plan km", self.notion.markdowns[row["_id"]])
        self.assertIn("| 65 |", self.notion.markdowns[row["_id"]])
        compare = self.notion.markdowns[store.page_id(plan_store.COMPARE_PAGE)]
        self.assertIn("Next Marathon 2027 | City Marathon 2026", compare)     # side by side, same week


class CacheTests(Isolated):
    def test_two_processes_can_save_at_the_same_moment(self):
        real, nested = os.chmod, []

        def other_process_saves_first(path, mode):
            if not nested:
                nested.append(path)
                with mock.patch("os.getpid", return_value=-1):
                    plan_store._write_json("shared.json", {"from": "other"})
            real(path, mode)

        with mock.patch("os.chmod", other_process_saves_first):
            plan_store._write_json("shared.json", {"from": "me"})
        self.assertEqual(plan_store._read_json("shared.json", None), {"from": "me"})
        folder = Path(plan_store._path("shared.json")).parent
        self.assertEqual(list(folder.glob("shared.json*.tmp")), [])


class CountingTests(Isolated):
    def test_strava_is_ignored_once_garmin_covers_the_past(self):
        db = history.connect()
        history.upsert(db, "garmin", [activity(1, "2026-08-08T11:02:00Z", 8)])
        history.upsert(db, "strava", [activity(2, "x", 8, local="2026-08-08T18:02:00Z", kind="VirtualRun")])
        self.assertEqual(len(history.load(db)), 2)
        history._meta(db, "garmin_import_done", "2026-12-24")
        self.assertEqual([r["id"] for r in history.load(db)], ["1"])

    def test_strength_uses_total_time(self):
        gym = {**activity(1, "2026-08-04T18:00:00Z", 0, 9, 90, "WeightTraining"), "elapsed_time": 16 * 60}
        db = history.connect()
        history.upsert(db, "garmin", [gym])
        self.assertEqual(history.week(db, date(2026, 8, 4))["strength_sessions"], 1)
        self.assertTrue(utils.qualifies_as_strength(gym, 15))
        self.assertFalse(utils.qualifies_as_strength({**gym, "elapsed_time": 0}, 15))

    def test_rides_and_hikes_are_not_long_runs(self):
        db = history.connect()
        history.upsert(db, "garmin", [activity(1, "2026-08-04T07:00:00Z", 46, 150), activity(2, "2026-08-05T07:00:00Z", 40, 500),
                                      activity(3, "2026-08-06T07:00:00Z", 12, 60)])
        n = history.week(db, date(2026, 8, 4))
        self.assertEqual((n["km"], n["longest_km"]), (52, 12))


class ScoreTests(unittest.TestCase):
    def detail(self, **summary):
        provider = garmin_fetcher.GarminProvider(logging.getLogger("test"))
        provider._client = mock.Mock(**{
            "get_activity.return_value": {"activityId": 1, "summaryDTO": {"distance": 5000, **summary}},
            "get_activity_splits.return_value": {"lapDTOs": []}})
        return workout_analysis.analyze_activity(provider.fetch_detail(1))["athlete_scores"]

    def test_scores_from_the_watch(self):
        self.assertEqual(self.detail(directWorkoutFeel=75, directWorkoutRpe=30),
                         {"feel": "Strong", "feel_for_notes": 8, "effort_out_of_10": 3})
        self.assertEqual(self.detail(directWorkoutFeel=0, directWorkoutRpe=100),   # 0 is a score, not a gap
                         {"feel": "Very weak", "feel_for_notes": 2, "effort_out_of_10": 10})

    def test_unscored_run(self):
        empty = {"feel": None, "feel_for_notes": None, "effort_out_of_10": None}
        self.assertEqual(self.detail(), empty)
        self.assertEqual(workout_analysis.athlete_scores({"id": 1}), empty)     # cached before scores were read

    def test_note_without_a_score(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(workout_notes, "WORKOUT_NOTES_FILE", os.path.join(d, "notes.json")):
            workout_notes.add_note("2030-01-01", "tempo", None, "unscored")
            for day in ("02", "03", "04", "05"):
                workout_notes.add_note(f"2030-01-{day}", "tempo", 4, "scored")
            self.assertEqual([n.get("feel") for n in workout_notes.load_notes()], [None, 4, 4, 4, 4])
            self.assertEqual(workout_notes.analyze_patterns()["avg_feel"], 4)


class CardTests(Isolated):
    """Made-up sessions."""

    def setUp(self):
        super().setUp()
        self.db = history.connect()
        self.addCleanup(self.db.close)
        self.details = {}
        patch = mock.patch.object(activity_message, "laps_of", lambda i: self.details.get(i, {}))
        patch.start()
        self.addCleanup(patch.stop)

    def add(self, i, day, km, minutes, kind="Run", name="Town Running", laps=None, hour=8, **extra):
        a = {"id": i, "type": kind, "name": name, "start_date": f"2030-01-{day:02}T{hour:02}:00:00Z",
             "distance": km * 1000, "moving_time": minutes * 60, "elapsed_time": minutes * 60, "average_heartrate": 150}
        history.upsert(self.db, "garmin", [a])
        self.details[str(i)] = {**a, "laps": laps or [], **extra}

    @staticmethod
    def lap(m, s, hr):
        return {"distance": m, "moving_time": s, "average_heartrate": hr, "max_heartrate": hr, "average_speed": m / s}

    def card(self, *ids):
        return activity_message.cards(self.db, list(ids))

    def test_week_counts_runs_and_hikes_against_the_target(self):
        notion_plan.setup(self.seed(Weeks=[{"Week": "2030-01-07", "Start": "2030-01-07", "Target km": "45–60 km"}]), True)
        self.add(1, 3, 10, 60)
        self.add(2, 7, 10, 60)
        self.add(3, 8, 6.5, 90, "Hike", "Hill Hiking")
        self.add(4, 8, 2, 40, "Swim", "Pool Swim", hour=12)
        self.add(5, 9, 9, 60)       # later than the card's day
        got = self.card("3")[0]["card"]
        self.assertIn("Hike</b> · 6.5 km · 90 min", got)
        self.assertIn("Week: 16.5 / 45–60 km (run 10.0 + hike 6.5) · last week 10.0", got)

    def test_intervals_show_each_rep_and_compare_with_the_last_similar_session(self):
        def reps(n, s):
            return [self.lap(2000, 720, 140)] + [x for _ in range(n) for x in (self.lap(1000, s, 188), self.lap(400, 180, 150))]
        self.add(1, 2, 7, 35, name="1k x 4", laps=reps(4, 250))
        history.save_laps(self.db, "garmin", "1", self.details["1"]["laps"], "km_reps")
        self.add(2, 9, 9, 45, name="1k <hard> x 5", laps=reps(5, 245), feel=50, effort=6)
        m = self.card("2")[0]
        self.assertIn("🔥 <b>1k &lt;hard&gt; x 5</b>", m["card"])
        self.assertIn("5    1.0  4:05  188", m["card"])
        self.assertIn("Feel: Normal · Effort 6/10", m["card"])
        self.assertEqual([(s["date"], s["rep_pace"]) for s in m["facts"]["similar_past_sessions"]], [("2030-01-02", "4:10")])

    def test_long_run_in_stretches_and_easy_run_without_a_table(self):
        self.add(1, 6, 18.2, 91, laps=[self.lap(1000, 300, 160)] * 15 + [self.lap(1000, 290, 170)] * 3 + [self.lap(200, 58, 171)])
        self.add(2, 7, 8, 52, laps=[self.lap(1000, 390, 140)] * 8)
        long, easy = (m["card"] for m in self.card("1", "2"))
        self.assertIn("🏃 <b>Long run</b>\n18.2 km · 5:00/km", long)
        self.assertIn("1-5    5:00  160", long)
        self.assertIn("16-18  4:50  170", long)
        self.assertIn("🟢 <b>Easy run</b>", easy)
        self.assertNotIn("<pre>", easy)

    def test_only_back_to_back_runs_are_one_session(self):
        self.add(1, 6, 2, 12)
        self.add(2, 6, 10, 60, hour=9)
        self.add(3, 6, 5, 30, hour=18)
        got = self.card("3", "2", "1")
        self.assertEqual([m["ids"] for m in got], [["1", "2"], ["3"]])
        self.assertIn("+ 2.0 km warm-up / cool-down", got[0]["card"])

    def test_daily_card_is_short_and_silent_on_an_empty_day(self):
        self.add(1, 8, 6.5, 90, "Hike")
        self.add(2, 8, 0, 34, "WeightTraining", "Strength")
        day = lambda d, **c: activity_message.daily(self.db, date(2030, 1, d), c)
        with mock.patch.object(plan_store, "configured", lambda: False), \
                mock.patch.object(plan_store, "load_races", lambda: []):
            self.assertIsNone(day(9))
            got = day(8)["card"]
            self.assertIn("Today: hike 6.5 km, strength 34 min", got)
            self.assertIn("✅ No alerts", got)
            got = day(9, alerts=[{"message": "Load is up"}])["card"]
        self.assertIn("Today: rest", got)
        self.assertIn("⚠️ Load is up", got)

    def test_swims_do_not_count_as_weekly_km(self):
        now = datetime.now(timezone.utc).isoformat()
        acts = [{"type": t, "start_date": now, "distance": 5000} for t in ("Run", "Hike", "Swim", "Ride")]
        self.assertEqual(coach_check.analyze_weekly_load(acts)[1], 10)


class NewActivityTests(unittest.TestCase):
    NOW = datetime(2026, 12, 24, 9, tzinfo=timezone.utc)

    def setUp(self):
        self.sent, self.prompts, self.reply = [], [], "Nice reps."
        cards = lambda *ids: [{"ids": list(ids), "card": f"<b>{' '.join(ids)}</b>", "facts": {}}]
        for name, value in (("send_text", lambda c, t: self.sent.append(t)), ("save_state", lambda s: None),
                            ("send_card", lambda c, card, comment="": self.sent.append((card, comment))),
                            ("activity_message", cards), ("ask_claude", self.ask)):
            patch = mock.patch.object(coach_bot, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, prompt, session):
        self.prompts.append(prompt)
        return self.reply, "s"

    def check(self, state, *acts, error=None, force=False):
        result = {"error": error} if error else {"activities": [
            {"id": i, "type": kind, "name": i, "start": "2026-12-24T08:00:00Z", "km": km} for i, kind, km in acts]}
        with mock.patch.object(coach_bot, "recent_activities", lambda: result):
            return coach_bot.check_activities(state, "1", self.NOW, force)[1] - self.NOW

    def test_first_check_is_silent_then_a_run_is_sent_once(self):
        state = {}
        self.check(state, ("old", "Run", 10))
        self.assertEqual(self.check(state, ("old", "Run", 10), ("warm", "Run", 3)), coach_bot.ACTIVITY_SETTLE)
        both = (("old", "Run", 10), ("warm", "Run", 3), ("main", "Run", 12))
        self.assertEqual(self.check(state, *both), coach_bot.ACTIVITY_SETTLE)   # still arriving
        self.assertEqual(self.sent, [])
        self.check(state, *both)
        self.check(state, *both)
        self.assertEqual(self.sent, [("<b>warm main</b>", "💬 Nice reps.")])
        self.assertIn("warm main", self.prompts[0])

    def test_strength_is_sent_at_once_and_a_short_jog_waits(self):
        state = {"seen_activities": []}
        for _ in range(3):
            self.check(state, ("gym", "WeightTraining", 0), ("jog", "Run", 1))
        self.assertEqual(self.sent, [("<b>gym</b>", "💬 Nice reps.")])
        self.assertEqual(state["seen_activities"], ["gym"])

    def test_numbers_still_go_out_when_claude_fails(self):
        self.reply = coach_bot.CLAUDE_ERRORS[0]
        self.check({"seen_activities": []}, ("r", "Run", 10), force=True)
        self.assertEqual(self.sent, [("<b>r</b>", "")])

    def test_an_activity_without_a_card_is_not_looked_up_forever(self):
        state = {"seen_activities": []}
        with mock.patch.object(coach_bot, "activity_message", lambda *ids: []):
            self.check(state, ("x", "Swim", 1))
        self.assertEqual((self.sent, state["seen_activities"]), ([], ["x"]))

    def test_done_checks_now_and_otherwise_reaches_the_coach(self):
        state = {"seen_activities": []}
        result = {"activities": [{"id": "r", "type": "Run", "name": "", "start": "2026", "km": 9}]}
        with mock.patch.object(coach_bot, "recent_activities", lambda: result), \
                mock.patch.object(coach_bot, "telegram", lambda *a, **k: None):
            coach_bot.handle_message(state, "1", "Done")
            coach_bot.handle_message(state, "1", "Done")
        self.assertEqual(self.sent, [("<b>r</b>", "💬 Nice reps."), "Nice reps."])
        self.assertIn("nothing new", self.prompts[-1])

    def test_daily_is_silent_without_a_card_and_drops_an_empty_comment(self):
        with mock.patch.object(coach_bot, "activity_message", lambda *a: None):
            coach_bot.run_job({}, "daily", "1")
        self.assertEqual((self.sent, self.prompts), ([], []))
        self.reply = "SKIP"
        with mock.patch.object(coach_bot, "activity_message", lambda *a: {"card": "<b>--daily</b>", "facts": {}}):
            coach_bot.run_job({}, "daily", "1")
        self.assertEqual(self.sent, [("<b>--daily</b>", "")])

    def test_expired_login_is_reported_once_a_day_after_three_failures(self):
        state = {}
        for _ in range(6):
            self.check(state, error="login")
        self.assertEqual(self.sent, [coach_bot.LOGIN_ALERT])
        self.check(state)
        self.assertNotIn("sync_failures", state)

    def test_monthly_job_runs_on_the_first_only(self):
        due = lambda d: coach_bot.due_jobs({}, datetime(2026, 12, d, 21, tzinfo=timezone.utc))
        self.assertIn("monthly", due(1))
        self.assertNotIn("monthly", due(2))


class SendCardTests(unittest.TestCase):
    def test_comment_is_escaped_and_a_refused_layout_goes_out_as_plain_text(self):
        calls = []

        def telegram(method, payload, timeout=30):
            calls.append(payload)
            if payload.get("parse_mode"):
                raise urllib.error.HTTPError("u", 400, "bad", email.message.Message(), io.BytesIO())
        with mock.patch.object(coach_bot, "telegram", telegram):
            coach_bot.send_card("1", "<b>5k &amp; hills</b>", "HR < 150")
        self.assertEqual(calls[0]["text"], "<b>5k &amp; hills</b>\n\nHR &lt; 150")
        self.assertEqual(calls[1]["text"], "5k & hills\n\nHR < 150")


if __name__ == "__main__":
    unittest.main()
