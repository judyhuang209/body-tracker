"""身體記錄系統的網頁介面 (只用內建模組)。

執行 python web_app.py，瀏覽器會打開 http://127.0.0.1:8765 。
計算和資料檔案都沿用 body_tracker.py，只開放本機連線。
"""
import argparse
import contextlib
import io
import json
import math
import re
import sys
import threading
import traceback
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import body_tracker as bt

PAGE_FILE = Path(__file__).resolve().parent / "web" / "index.html"
LOCK = threading.Lock()   # 一次只處理一個請求，避免同時寫檔
MAX_BODY = 64 * 1024
ACTIVITIES = (1.2, 1.35, 1.5)


class Invalid(Exception):
    """使用者填的資料有問題，訊息直接顯示在網頁上"""


# ---------- 檢查輸入 ----------
def number(data: dict, key: str, label: str, low: float, high: float, default=None) -> float:
    value = data.get(key)
    if value is None or value == "":
        if default is None:
            raise Invalid(f"請填{label}")
        return default
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise Invalid(f"{label}要填數字")
    if not math.isfinite(value) or not low <= value <= high:
        raise Invalid(f"{label}請輸入 {low:g} 到 {high:g} 之間的數字")
    return value


def choice(data: dict, key: str, label: str, options) -> str:
    value = data.get(key)
    if not isinstance(value, str) or value not in options:
        raise Invalid(f"請選擇{label}")
    return value


def read_date(value, ahead: int = 0, planned=()) -> str:
    """和 bt.ask_date 相同的規則：ahead 是最多可選到幾天後，planned 裡的日期一律可選"""
    if not value:
        return date.today().isoformat()
    try:
        day = datetime.strptime(str(value), "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise Invalid("日期格式為 年-月-日")
    if bt.days_until(day) > ahead and day not in planned:
        raise Invalid(f"最多只能提前安排 {ahead} 天，請檢查年份" if ahead else "不能選未來的日期")
    return day


def printed(function, *args) -> str:
    """取得命令列版本印出的文字，讓網頁和命令列的說明一致"""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        function(*args)
    text = re.sub(r"可以用選單 12 ?", "可以到「目標」分頁", out.getvalue())
    return text.strip()


# ---------- 讀取 ----------
def current_profile() -> dict:
    return {**bt.DEFAULT_PROFILE, **bt.load_json(bt.PROFILE_FILE, {})}


def require_profile() -> dict:
    if not bt.PROFILE_FILE.exists():
        raise Invalid("請先到「個人資料」分頁填好並儲存")
    return current_profile()


def day_summary(profile: dict, records: list, weights: dict, day: str, cheat_days: set) -> dict:
    me = bt.BodySystem(profile, bt.weight_on(weights, day))
    entries = [r for r in records if r["date"] == day]
    total = bt.summarize(entries)
    result = {"date": day, "entries": entries, "weight": weights.get(day),
              "cheat": day in cheat_days, "future": bt.days_until(day) > 0}
    if result["future"]:
        result["text"] = (printed(bt.show_cheat_plan, profile, records, weights, day, cheat_days)
                          if day in cheat_days else "這一天還沒到。")
        return result
    lifted = bt.lift_days(records, day)
    finished = day < date.today().isoformat()
    _, verdict, warnings = me.judge(total, lifted, finished, day in cheat_days)
    result.update(
        total=total, target=me.daily_target(total["burn"]), verdict=verdict,
        warnings=warnings + me.coach_notes(total["burn"]), lift_days=lifted,
        expenditure=me.tdee + total["burn"],
        text=printed(bt.show_summary, profile, records, weights, day, cheat_days))
    return result


def get_state(day_text) -> dict:
    profile = current_profile()
    records = bt.load_records()
    weights = bt.load_json(bt.WEIGHT_FILE, {})
    cheat_days = bt.load_cheat_days()
    day = read_date(day_text, bt.CHEAT_AHEAD_DAYS, cheat_days)
    return {
        "today": date.today().isoformat(),
        "has_profile": bt.PROFILE_FILE.exists(),
        "profile": profile,
        "header": printed(bt.show_header, profile, weights),
        "day": day_summary(profile, records, weights, day, cheat_days),
        "cheat_days": sorted(cheat_days),
        "options": {
            "cardio": {key: name for key, (name, _) in bt.CARDIO.items()},
            "lifting": {key: name for key, (name, _) in bt.LIFTING.items()},
            "schemes": {key: f"{reps}下x{sets}組" for key, (sets, reps) in bt.SCHEMES.items()},
            "shapes": {key: name for key, (name, _) in bt.SHAPES.items()},
            "muscle_kinds": bt.MUSCLE_KINDS,
        },
    }


# ---------- 記錄 ----------
def post_food(data: dict) -> dict:
    profile = require_profile()
    day = read_date(data.get("date"))
    kcal, protein, fat, carbs = (number(data, key, label, 0, 100000, 0.0) for key, label, _ in bt.NUTRIENTS)
    if kcal == 0:  # 沒填熱量就用 4/4/9 換算
        kcal = protein * 4 + carbs * 4 + fat * 9
    if not kcal:
        raise Invalid("沒有輸入任何數值，未記錄")
    records = bt.load_records()
    records.append({"date": day, "time": bt.entry_time(day), "kcal": kcal, "protein": protein,
                    "fat": fat, "carbs": carbs, "burn": 0.0, "exercise": "", "did_lifting": False})
    bt.save_json(bt.RECORD_FILE, records)
    weights = bt.load_json(bt.WEIGHT_FILE, {})
    per_meal = bt.BodySystem(profile, bt.weight_on(weights, day)).weight * 0.3
    message = "已記錄"
    if kcal >= 300 and protein < per_meal:
        message += f"。小提醒：正餐的蛋白質抓 {per_meal:.0f}g 以上，分散到三四餐較有利肌肉合成"
    return {"message": message}


def post_exercise(data: dict) -> dict:
    profile = require_profile()
    day = read_date(data.get("date"))
    weights = bt.load_json(bt.WEIGHT_FILE, {})
    me = bt.BodySystem(profile, bt.weight_on(weights, day))
    burn, details, did_lifting = 0.0, [], False
    minutes = number(data, "minutes", "有氧分鐘數", 0, 600, 0.0)
    if minutes > 0:
        name, met = bt.CARDIO[choice(data, "cardio", "有氧類型", bt.CARDIO)]
        kcal = me.burn(met, minutes)
        burn += kcal
        details.append(f"{name}{minutes:g}分({kcal:.0f}kcal)")
    lifting = data.get("lifting") or {}   # {部位編號: 組數編號}
    if not isinstance(lifting, dict) or any(part not in bt.LIFTING for part in lifting):
        raise Invalid("請選擇重訓部位")
    for part in sorted(lifting):
        name, met = bt.LIFTING[part]
        sets, reps = bt.SCHEMES[choice(lifting, part, f"{name}的組數", bt.SCHEMES)]
        minutes = bt.MOVEMENTS_PER_PART * sets * (reps * bt.SEC_PER_REP + bt.REST_SEC) / 60
        kcal = me.burn(met, minutes)
        burn += kcal
        did_lifting = True
        details.append(f"{name}{reps}下x{sets}組({kcal:.0f}kcal)")
    if not details:
        raise Invalid("沒有輸入任何運動，未記錄")
    records = bt.load_records()
    records.append({"date": day, "time": bt.entry_time(day), "kcal": 0.0, "protein": 0.0, "fat": 0.0,
                    "carbs": 0.0, "burn": burn, "exercise": "、".join(details), "did_lifting": did_lifting})
    bt.save_json(bt.RECORD_FILE, records)
    return {"message": f"已記錄，約多消耗 {burn:.0f} kcal"}


def post_weight(data: dict) -> dict:
    require_profile()
    day = read_date(data.get("date"))
    value = number(data, "weight", "體重", 30, 250)
    weights = bt.load_json(bt.WEIGHT_FILE, {})
    weights[day] = value
    bt.save_json(bt.WEIGHT_FILE, weights)
    return {"message": "已記錄 (同一天重複輸入會覆蓋)"}


def post_delete(data: dict) -> dict:
    """刪掉某一天的第 index 筆；entry 是畫面上看到的內容，對不上就不刪"""
    day = read_date(data.get("date"))
    records = bt.load_records()
    todays = [r for r in records if r["date"] == day]
    index = data.get("index")
    if not isinstance(index, int) or not 0 <= index < len(todays) or todays[index] != data.get("entry"):
        raise Invalid("記錄已經變動，請重新整理後再刪一次")
    bt.save_json(bt.RECORD_FILE, [r for r in records if r is not todays[index]])
    return {"message": "已刪除"}


def post_cheat(data: dict) -> dict:
    require_profile()
    cheat_days = bt.load_cheat_days()
    day = read_date(data.get("date"), bt.CHEAT_AHEAD_DAYS, cheat_days)
    marked = data.get("marked") is True
    changed = cheat_days | {day} if marked else cheat_days - {day}
    if changed == cheat_days:
        return {"message": "未變更"}
    bt.save_json(bt.CHEAT_FILE, sorted(changed))
    if not marked:
        return {"message": "已取消作弊日"}
    message = "已標記為作弊日"
    near = sorted(d for d in changed if d != day
                  and bt.days_back(day, bt.CHEAT_GAP_DAYS) < d < bt.days_back(day, -bt.CHEAT_GAP_DAYS))
    if near:
        message += f"。參考：{'、'.join(near)} 也是作弊日，一般建議相隔 {bt.CHEAT_GAP_DAYS} 天以上"
    return {"message": message + "。若曾有飲食失調，或常常吃到停不下來，先不要安排作弊日，請找醫師或營養師討論"}


# ---------- 個人資料與目標 ----------
def post_profile(data: dict) -> dict:
    old = current_profile()
    p = dict(old)
    p["sex"] = choice(data, "sex", "性別", ("男", "女"))
    age = number(data, "age", "年齡", 10, 100)
    p["age"] = int(age) if age.is_integer() else age
    p["height_cm"] = number(data, "height_cm", "身高", 120, 230)
    p["weight_kg"] = number(data, "weight_kg", "體重", 30, 250)
    p["body_fat"] = number(data, "body_fat", "目前體脂率", 5, 60)
    activity = number(data, "activity", "日常活動量", 1, 3)
    if activity not in ACTIVITIES + (old["activity"],):
        raise Invalid("請選擇日常活動量")
    p["activity"] = activity
    notes = []
    if old.get("goal"):  # 目標體脂和赤字改由目標設定處理
        notes = bt.goal_notes(p, p["goal"], p["weight_kg"])
    else:
        p["target_body_fat"] = number(data, "target_body_fat", "目標體脂率", 5, 60)
        p["deficit"] = number(data, "deficit", "每日熱量赤字", 50, 750)
        if p["age"] < 18:
            notes.append("未滿 18 歲仍在發育，不建議自行減脂，請先詢問醫師或營養師")
        if p["weight_kg"] / (p["height_cm"] / 100) ** 2 < 18.5:
            notes.append("BMI 低於 18.5 (過輕)，不建議再減重")
        if p["target_body_fat"] < (18 if p["sex"] == "女" else 8):
            notes.append("目標體脂偏低，可能影響健康，建議調高")
        if p["target_body_fat"] >= p["body_fat"]:
            notes.append("目標體脂沒有低於目前體脂，目前的熱量目標是為減脂設計的；要維持或增肌請到「目標」分頁")
    bt.save_json(bt.PROFILE_FILE, p)
    return {"message": "已儲存個人資料", "notes": notes}


def build_goal(data: dict) -> tuple:
    """和 bt.edit_goal 相同的推算，回傳 (新的個人資料, 預覽)。沒填的數字用推算值"""
    old = require_profile()
    weights = bt.load_json(bt.WEIGHT_FILE, {})
    weight = bt.weight_on(weights, date.today().isoformat()) or old["weight_kg"]
    me = bt.BodySystem({**old, "goal": None, "coach_target": None}, weight)
    direction = choice(data, "direction", "目標方向", bt.DIRECTIONS)
    metric = choice(data, "metric", "要填哪一個目標", ("weight", "body_fat", "lean"))
    kind, muscle_now = None, None
    if metric == "lean":
        kind = choice(data, "kind", "肌肉量的種類", bt.MUSCLE_KINDS)
        if kind in ("1", "2"):
            muscle_now = number(data, "muscle_now", f"目前的{bt.MUSCLE_KINDS[kind]}", 5, round(me.lean_mass, 1))
        value = number(data, "value", f"目標{bt.MUSCLE_KINDS[kind]}", 5, 150)
    elif metric == "weight":
        value = number(data, "value", "目標體重", 30, 250)
    else:
        value = number(data, "value", "目標體脂率", 5, 60)
    shape = None
    if metric != "body_fat" or direction == bt.GAIN:  # 其他情況用不到體態類型
        shape = choice(data, "shape", "體態類型", bt.SHAPES)
    ratio = muscle_now / me.lean_mass if muscle_now else 1
    estimated = bt.estimate_goal(old, weight, direction, metric,
                                 value / ratio if metric == "lean" else value, shape)
    target = number(data, "weight_kg", "目標體重", 30, 250, estimated[0])
    body_fat = number(data, "body_fat", "目標體脂率", 5, 60, estimated[1])

    goal = {"direction": direction, "shape": shape, "weight_kg": target, "body_fat": body_fat}
    if muscle_now:
        goal.update(muscle_kind=bt.MUSCLE_KINDS[kind], muscle_ratio=ratio)
    profile = {**old, "goal": goal, "target_body_fat": body_fat}
    pace = None
    if direction == bt.LOSE:
        pace = profile["deficit"] = number(data, "pace", "每日熱量赤字", 50, 750, old["deficit"])
    elif direction == bt.GAIN:
        saved = (old.get("goal") or {}).get("surplus") or max(round(me.tdee * bt.SURPLUS_SHARE, -1), 50)
        pace = goal["surplus"] = number(data, "pace", "每日熱量盈餘", 50, 1000, saved)

    by_formula = bt.BodySystem({**profile, "coach_target": None}, weight)
    preview = {
        "reason": estimated[2], "weight_kg": round(target, 1), "body_fat": round(body_fat, 1), "pace": pace,
        "description": f"{bt.DIRECTIONS[direction]}目標：{bt.describe_goal(profile)}",
        "daily": f"每日目標 (不運動時)：{bt.format_target(by_formula.daily_target(0))}"
                 + ("，供參考，仍以教練數字為準" if old.get("coach_target") else ""),
        "notes": bt.goal_notes(profile, goal, weight),
    }
    return profile, preview


def post_goal_preview(data: dict) -> dict:
    return {"preview": build_goal(data)[1]}


def post_goal(data: dict) -> dict:
    profile, preview = build_goal(data)
    bt.save_json(bt.PROFILE_FILE, profile)
    return {"message": "已儲存目標設定", "notes": preview["notes"]}


def post_coach(data: dict) -> dict:
    profile = require_profile()
    if data.get("clear") is True:
        profile.pop("coach_target", None)
        bt.save_json(bt.PROFILE_FILE, profile)
        return {"message": "已清除，改回公式計算"}
    coach = {key: number(data, key, f"每日{label}", *((500, 10000) if key == "kcal" else (0, 1500)))
             for key, label, _ in bt.NUTRIENTS}
    formula = {k: v for k, v in profile.items() if k != "coach_target"}
    weights = bt.load_json(bt.WEIGHT_FILE, {})
    weight = bt.weight_on(weights, date.today().isoformat())
    me = bt.BodySystem({**profile, "coach_target": coach}, weight)
    by_formula = bt.BodySystem(formula, weight)
    notes = []
    from_macros = coach["protein"] * 4 + coach["fat"] * 9 + coach["carbs"] * 4
    if abs(from_macros - coach["kcal"]) > coach["kcal"] * 0.1:
        notes.append(f"三大營養素換算約 {from_macros:.0f} kcal，和熱量目標差超過 10%，請檢查有沒有打錯")
    if coach["fat"] < by_formula.min_fat_g:
        notes.append(f"脂肪低於一般建議的 {by_formula.min_fat_g}g，請和教練確認")
    notes += me.coach_notes(0)
    bt.save_json(bt.PROFILE_FILE, {**profile, "coach_target": coach})
    return {"message": "已儲存教練目標", "notes": notes}


# ---------- 匯出與清空 ----------
def post_export(data: dict) -> dict:
    records = bt.load_records()
    weights = bt.load_json(bt.WEIGHT_FILE, {})
    cheat_days = bt.load_cheat_days()
    if not records and not weights and not cheat_days:
        raise Invalid("還沒有任何記錄")
    try:
        bt.export_excel(current_profile(), records, weights, cheat_days)
    except PermissionError:
        raise Invalid("寫入失敗：請先關閉 Excel 檔案再匯出一次")
    return {"message": f"已寫入 {bt.EXCEL_FILE.name}", "download": "/download/excel"}


def post_clear(data: dict) -> dict:
    if data.get("confirm") is not True:
        raise Invalid("未確認，沒有清空")
    try:
        text = printed(bt.backup_and_clear)
    except PermissionError:
        raise Invalid("清空失敗：請先關閉 Excel 檔案再試一次")
    return {"message": text or "沒有可清空的記錄"}


POSTS = {
    "/api/food": post_food, "/api/exercise": post_exercise, "/api/weight": post_weight,
    "/api/delete": post_delete, "/api/cheat": post_cheat, "/api/profile": post_profile,
    "/api/goal/preview": post_goal_preview, "/api/goal": post_goal, "/api/coach": post_coach,
    "/api/export": post_export, "/api/clear": post_clear,
}


# ---------- 伺服器 ----------
class Handler(BaseHTTPRequestHandler):
    def send(self, status: int, body: bytes, content_type: str, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in extra:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status: int, data: dict):
        self.send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def local_hosts(self) -> tuple:
        port = self.server.server_address[1]
        return (f"127.0.0.1:{port}", f"localhost:{port}")

    def answer(self, work):
        """只回應本機網址 (擋 DNS rebinding)，並把錯誤轉成網頁看得懂的訊息"""
        if self.headers.get("Host") not in self.local_hosts():
            self.send_json(403, {"error": "只能從本機開啟"})
            return
        try:
            with LOCK:
                work()
        except Invalid as err:
            self.send_json(400, {"error": str(err)})
        except ValueError as err:  # 資料檔案損毀
            self.send_json(500, {"error": str(err)})
        except Exception:
            traceback.print_exc()
            self.send_json(500, {"error": "程式發生錯誤，詳情請看執行 web_app.py 的視窗"})

    def do_GET(self):
        url = urlsplit(self.path)

        def work():
            if url.path == "/":
                self.send(200, PAGE_FILE.read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/api/state":
                self.send_json(200, get_state(parse_qs(url.query).get("date", [""])[0]))
            elif url.path == "/api/knowledge":
                self.send_json(200, {"topics": bt.load_topics()})
            elif url.path == "/download/excel" and bt.EXCEL_FILE.exists():
                self.send(200, bt.EXCEL_FILE.read_bytes(),
                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                          [("Content-Disposition", 'attachment; filename="body_records.xlsx"')])
            else:
                self.send_json(404, {"error": "找不到"})

        self.answer(work)

    def do_POST(self):
        def work():
            # 其他網站無法不經允許就送出 application/json，藉此擋掉跨站請求
            origin = self.headers.get("Origin")
            if origin and origin not in [f"http://{host}" for host in self.local_hosts()]:
                self.send_json(403, {"error": "只能從本機網頁送出"})
                return
            if self.headers.get_content_type() != "application/json":
                self.send_json(415, {"error": "格式不對"})
                return
            function = POSTS.get(urlsplit(self.path).path)
            if function is None:
                self.send_json(404, {"error": "找不到"})
                return
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= MAX_BODY:
                self.send_json(413, {"error": "資料太大"})
                return
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except ValueError:
                data = None
            if not isinstance(data, dict):
                raise Invalid("格式不對")
            self.send_json(200, function(data))

        self.answer(work)

    def log_message(self, *args):  # 不在視窗印每一個請求
        pass


def main():
    parser = argparse.ArgumentParser(description="身體記錄系統網頁介面")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="不要自動開瀏覽器")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):  # 輸出被導向時，系統編碼可能印不出中文
        sys.stdout.reconfigure(errors="replace")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        print(f"無法使用連接埠 {args.port}，可能已經開著了；或用 --port 換一個號碼")
        return
    url = f"http://127.0.0.1:{args.port}"
    print(f"身體記錄系統：{url}\n要結束請按 Ctrl+C 或關閉這個視窗")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已結束")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
