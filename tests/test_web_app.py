"""網頁介面的測試 (只用暫存資料夾與虛構資料)"""
import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import body_tracker as bs
import web_app

TODAY = date.today().isoformat()
TOMORROW = (date.today() + timedelta(days=1)).isoformat()


class TempData(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        for name, file in (("PROFILE_FILE", "body_profile.json"), ("RECORD_FILE", "body_records.json"),
                           ("WEIGHT_FILE", "body_weights.json"), ("CHEAT_FILE", "body_cheat_days.json"),
                           ("EXCEL_FILE", "body_records.xlsx")):
            patcher = mock.patch.object(bs, name, root / file)
            patcher.start()
            self.addCleanup(patcher.stop)

    def with_profile(self):
        bs.save_json(bs.PROFILE_FILE, bs.DEFAULT_PROFILE)

    def cli(self, function, answers, *args):
        with mock.patch("builtins.input", side_effect=answers), contextlib.redirect_stdout(io.StringIO()):
            return function(*args)


class SameAsMenuTest(TempData):
    def test_exercise_matches_menu(self):
        self.with_profile()
        records = []
        # 30 分慢跑、要重訓、胸和腿、4x12 與 3x15、儲存
        self.cli(bs.add_exercise, ["30", "1", "1", "1,4", "2", "1", "1"],
                 bs.BodySystem(bs.DEFAULT_PROFILE), records, TODAY)
        web_app.post_exercise({"minutes": "30", "cardio": "1", "lifting": {"1": "2", "4": "1"}})
        saved = bs.load_records()[0]
        self.assertEqual({**saved, "time": ""}, {**records[0], "time": ""})

    def test_goal_matches_menu(self):
        self.with_profile()
        # 增肌、目標肌肉量、骨骼肌重 (目前 28、目標 31)、結實均衡、體重體脂用推算值、盈餘 250、儲存
        by_menu = self.cli(bs.edit_goal, ["3", "3", "1", "28", "31", "2", "", "", "250", "1"], bs.DEFAULT_PROFILE)
        bs.save_json(bs.PROFILE_FILE, bs.DEFAULT_PROFILE)
        web_app.post_goal({"direction": "gain", "metric": "lean", "kind": "1", "muscle_now": "28",
                           "value": "31", "shape": "2", "pace": "250"})
        self.assertEqual(bs.load_json(bs.PROFILE_FILE, {}), by_menu)


class ActionTest(TempData):
    def test_writes_need_a_profile(self):
        with self.assertRaises(web_app.Invalid):
            web_app.post_food({"kcal": 100})
        self.assertFalse(bs.RECORD_FILE.exists())

    def test_food_fills_calories_and_delete_checks_the_entry(self):
        self.with_profile()
        web_app.post_food({"protein": "30", "fat": "10", "carbs": "50"})
        day = web_app.get_state("")["day"]
        self.assertEqual(day["total"]["kcal"], 410)
        with self.assertRaises(web_app.Invalid):
            web_app.post_delete({"index": 0, "entry": {**day["entries"][0], "kcal": 1}})
        web_app.post_delete({"index": 0, "entry": day["entries"][0]})
        self.assertEqual(bs.load_records(), [])

    def test_bad_numbers_and_future_dates_are_rejected(self):
        self.with_profile()
        for body in ({"kcal": "abc"}, {"kcal": "nan"}, {"kcal": -1}, {"kcal": 100, "date": TOMORROW}):
            with self.assertRaises(web_app.Invalid):
                web_app.post_food(body)
        self.assertFalse(bs.RECORD_FILE.exists())

    def test_cheat_day_can_be_planned_and_cancelled(self):
        self.with_profile()
        web_app.post_cheat({"date": TOMORROW, "marked": True})
        self.assertTrue(web_app.get_state(TOMORROW)["day"]["cheat"])
        web_app.post_cheat({"date": TOMORROW, "marked": False})
        self.assertEqual(bs.load_cheat_days(), set())

    def test_clear_needs_confirmation(self):
        self.with_profile()
        web_app.post_food({"kcal": 100})
        with self.assertRaises(web_app.Invalid):
            web_app.post_clear({})
        web_app.post_clear({"confirm": True})
        self.assertEqual(bs.load_records(), [])
        self.assertEqual(len(list(bs.RECORD_FILE.parent.glob("body_records_backup_*"))), 1)


class ServerTest(TempData):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), web_app.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def status(self, path, data=None, **headers):
        request = urllib.request.Request(self.url + path, data=data,
                                         headers={k.replace("_", "-"): v for k, v in headers.items()})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status
        except urllib.error.HTTPError as err:
            err.close()
            return err.code

    def test_page_and_state(self):
        self.assertEqual(self.status("/"), 200)
        self.assertEqual(self.status("/api/state"), 200)
        self.assertEqual(self.status("/body_profile.json"), 404)

    def test_other_sites_are_refused(self):
        self.with_profile()
        body = json.dumps({"kcal": 100}).encode()
        self.assertEqual(self.status("/api/state", Host="evil.example"), 403)
        self.assertEqual(self.status("/api/food", body, Content_Type="application/json",
                                     Origin="http://evil.example"), 403)
        self.assertEqual(self.status("/api/food", body, Content_Type="text/plain"), 415)
        self.assertFalse(bs.RECORD_FILE.exists())
        self.assertEqual(self.status("/api/food", body, Content_Type="application/json"), 200)


if __name__ == "__main__":
    unittest.main()
