#!/usr/bin/env python3
"""Fetch a Huangpu weather snapshot into data/weather.json.

The browser never calls these hosts. A morning routine can run:

    python3 scripts/fetch_weather.py

Live mode shells out to qc-meteo. Two calls are used, and only these two:

    qc-meteo forecast --lat 23.1814 --lon 113.4806 --model ifs \\
        --hourly temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,precipitation,cloud_cover,shortwave_radiation \\
        --days 7 --format json
    qc-meteo warnings --city 广州 --format json

Do not call `qc-meteo weather`; that route currently returns HTTP 500.

Offline mode reads saved payloads, so CI can check the aggregation without
QINGCHUAN_API_KEY:

    python3 scripts/fetch_weather.py \\
        --forecast-json forecast.json --warnings-json warnings.json

A failed warnings call still writes the forecast and sets warningsStatus to
"error". A failed forecast leaves the previous file untouched. The write is
atomic and is refused when check_weather.validate fails.
Stdlib only. Run from any working directory.
"""

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_weather import beaufort, validate  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "data" / "weather.json"
SH = timezone(timedelta(hours=8))
FALLBACK_BIN = Path("/home/box/.local/bin/qc-meteo")

LAT = 23.1814
LON = 113.4806
PLACE = "广州黄埔"
HOURLY = (
    "temperature_2m,apparent_temperature,relative_humidity_2m,"
    "wind_speed_10m,precipitation,cloud_cover,shortwave_radiation"
)
FORECAST_ARGS = [
    "forecast",
    "--lat", "23.1814",
    "--lon", "113.4806",
    "--model", "ifs",
    "--hourly", HOURLY,
    "--days", "7",
    "--format", "json",
]
WARNINGS_ARGS = ["warnings", "--city", "广州", "--format", "json"]
FORECAST_QUERY = "qc-meteo " + " ".join(FORECAST_ARGS)
WARNINGS_QUERY = "qc-meteo " + " ".join(WARNINGS_ARGS)

HOURLY_KEYS = [
    "time",
    "temperature_2m",
    "apparent_temperature",
    "relative_humidity_2m",
    "wind_speed_10m",
    "precipitation",
    "cloud_cover",
    "shortwave_radiation",
]
LEVEL_EN = {"红色": "red", "橙色": "orange", "黄色": "yellow", "蓝色": "blue"}
LEVEL_RANK = {"红色": 4, "橙色": 3, "黄色": 2, "蓝色": 1}
DISTRICTS = {
    "440103": "荔湾",
    "440104": "越秀",
    "440105": "海珠",
    "440106": "天河",
    "440111": "白云",
    "440112": "黄埔",
    "440113": "番禺",
    "440114": "花都",
    "440115": "南沙",
    "440117": "从化",
    "440118": "增城",
}
DISTRICT_ORDER = ["荔湾", "越秀", "海珠", "天河", "白云", "黄埔", "番禺", "花都", "南沙", "从化", "增城"]
ATTRIBUTION = "预报：晴川观象（ECMWF IFS 数值预报）；预警：中央气象台（nmc.cn）。"


def now_shanghai():
    return datetime.now(SH).replace(microsecond=0)


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S+08:00")


def rnd(value, digits):
    factor = 10 ** digits
    sign = 1 if value >= 0 else -1
    return sign * math.floor(abs(value) * factor + 0.5) / factor


def fmt_num(value, digits=1):
    number = rnd(value, digits)
    if number == int(number):
        return str(int(number))
    return f"{number:.{digits}f}"


def weekday_zh(iso):
    parsed = datetime.strptime(iso, "%Y-%m-%d")
    return "周" + "一二三四五六日"[parsed.weekday()]


def shift_day(iso, days):
    parsed = datetime.strptime(iso, "%Y-%m-%d") + timedelta(days=days)
    return parsed.strftime("%Y-%m-%d")


def week_monday(iso):
    parsed = datetime.strptime(iso, "%Y-%m-%d")
    monday = parsed - timedelta(days=parsed.weekday())
    return monday.strftime("%Y-%m-%d")


def as_float(value, label):
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{label} is missing")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        number = float(value.strip())
    else:
        raise ValueError(f"{label} is not a number")
    if not math.isfinite(number):
        raise ValueError(f"{label} is not finite")
    return number


def parse_local_hour(value):
    text = str(value or "").strip().replace(" ", "T")
    if text.endswith("Z"):
        raise ValueError(f"unexpected UTC timestamp {value!r}")
    for mark in ("+", "-"):
        cut = text.find(mark, 11)
        if cut > 0:
            text = text[:cut]
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    raise ValueError(f"unrecognized forecast time {value!r}")


def resolve_binary(explicit):
    if explicit:
        path = Path(explicit)
        if not path.is_file():
            raise FileNotFoundError(f"qc-meteo not found at {explicit}")
        return str(path)
    found = shutil.which("qc-meteo")
    if found:
        return found
    if FALLBACK_BIN.is_file():
        return str(FALLBACK_BIN)
    raise FileNotFoundError("qc-meteo not found on PATH or at /home/box/.local/bin/qc-meteo")


def parse_cli_json(text):
    raw = text.strip()
    if not raw:
        raise ValueError("empty response")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            return json.loads(raw[start:end + 1])
        raise


def run_qc(binary, args):
    try:
        proc = subprocess.run(
            [binary, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(str(exc)) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
        raise RuntimeError(detail[:300] or f"exit {proc.returncode}")
    try:
        return parse_cli_json(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"response is not JSON ({exc})") from exc


def load_json_file(path, label):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"{label} {path} ({exc})") from exc


def unwrap(payload, label):
    if not isinstance(payload, dict):
        raise ValueError(f"{label} payload is not an object")
    if payload.get("ok") is False:
        raise ValueError(f"{label} payload ok=false")
    data = payload.get("data")
    if isinstance(data, dict):
        return data
    return payload


def load_previous(path):
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"WARN  ignoring unreadable {path}: {exc}", file=sys.stderr)
        return None
    return data if isinstance(data, dict) else None


def rows_from_forecast(payload):
    data = unwrap(payload, "forecast")
    hourly = data.get("hourly")
    if not isinstance(hourly, dict):
        raise ValueError("forecast payload has no hourly object")
    columns = {}
    length = None
    for key in HOURLY_KEYS:
        values = hourly.get(key)
        if not isinstance(values, list) or not values:
            raise ValueError(f"forecast hourly.{key} is missing")
        if length is None:
            length = len(values)
        elif len(values) != length:
            raise ValueError(f"forecast hourly.{key} length does not match time")
        columns[key] = values
    offset = data.get("utc_offset_seconds")
    timezone_name = data.get("timezone")
    if offset not in (None, 28800) and timezone_name not in (None, "Asia/Shanghai"):
        raise ValueError("forecast timezone is not Asia/Shanghai")
    rows = []
    for i in range(length):
        moment = parse_local_hour(columns["time"][i])
        rows.append({
            "day": moment.strftime("%Y-%m-%d"),
            "hour": moment.hour,
            "t": as_float(columns["temperature_2m"][i], "temperature_2m"),
            "at": as_float(columns["apparent_temperature"][i], "apparent_temperature"),
            "rh": as_float(columns["relative_humidity_2m"][i], "relative_humidity_2m"),
            "wind": as_float(columns["wind_speed_10m"][i], "wind_speed_10m"),
            "prec": as_float(columns["precipitation"][i], "precipitation"),
            "cloud": as_float(columns["cloud_cover"][i], "cloud_cover"),
            "sw": as_float(columns["shortwave_radiation"][i], "shortwave_radiation"),
        })
    meta = {
        "gridLatitude": data.get("latitude"),
        "gridLongitude": data.get("longitude"),
        "elevation": data.get("elevation"),
    }
    return rows, meta


def group_days(rows):
    grouped = {}
    order = []
    for row in rows:
        if row["day"] not in grouped:
            grouped[row["day"]] = []
            order.append(row["day"])
        grouped[row["day"]].append(row)
    return [(day, grouped[day]) for day in order]


def pick_today(order, moment):
    today = moment.strftime("%Y-%m-%d")
    if today in order:
        return today
    future = [day for day in order if day >= today]
    if future:
        return future[0]
    return order[-1]


def window(rows, start, end):
    picked = [row for row in rows if start <= row["hour"] <= end]
    if not picked:
        return None
    total = rnd(sum(row["prec"] for row in picked), 1)
    return {
        "tempMin": rnd(min(row["t"] for row in picked), 1),
        "apparentMin": rnd(min(row["at"] for row in picked), 1),
        "precipMm": total,
        "rain": total >= 0.1,
    }


def rain_kind(total):
    if total >= 50:
        return "暴雨"
    if total >= 25:
        return "大雨"
    if total >= 10:
        return "中雨"
    if total >= 0.5:
        return "小雨"
    if total > 0:
        return "零星小雨"
    return ""


def format_spell(hours):
    if not hours:
        return ""
    ordered = sorted(set(hours))
    ranges = []
    start = prev = ordered[0]
    for hour in ordered[1:]:
        if hour == prev + 1:
            prev = hour
            continue
        ranges.append((start, prev))
        start = prev = hour
    ranges.append((start, prev))
    parts = []
    for left, right in ranges:
        if left == right:
            parts.append(f"{left} 点")
        else:
            parts.append(f"{left}–{right} 点")
    return "、".join(parts)


def sky_base(cloud, shortwave):
    if cloud < 20 and shortwave >= 400:
        return "晴"
    if cloud < 45 and shortwave >= 350:
        return "晴到多云"
    if cloud < 75:
        return "多云"
    if shortwave >= 300:
        return "多云到阴"
    return "阴"


def day_summary(precip, cloud, shortwave, wet_hours):
    kind = rain_kind(precip)
    sky = sky_base(cloud, shortwave)
    if not kind:
        return sky
    if wet_hours and max(wet_hours) <= 8 and sky in ("晴", "晴到多云"):
        return "早有" + kind + "转晴"
    if kind in ("大雨", "暴雨", "中雨"):
        return kind
    if sky == "阴":
        return f"阴有{kind}"
    return f"{sky}有{kind}"


def outfit_for(feel):
    if feel >= 28:
        return "短袖，注意闷热", "短袖"
    if feel >= 24:
        return "短袖或很薄的长袖", "短袖"
    if feel >= 20:
        return "长袖", "长袖"
    if feel >= 16:
        return "长袖，备一件薄外套", "长袖备薄外套"
    if feel >= 12:
        return "长袖加一件薄外套", "长袖加薄外套"
    if feel >= 8:
        return "毛衣或薄羽绒", "毛衣或薄羽绒"
    if feel >= 4:
        return "厚外套，里面再加一层", "厚外套"
    if feel >= 0:
        return "厚外套，最好加围巾", "厚外套加围巾"
    return "厚冬装，注意防寒", "厚冬装"


def sun_sentence(peak, cloud):
    if cloud >= 85 and peak < 350:
        return "云层很厚，紫外线弱，不必专门防晒。"
    if peak < 150:
        return "日照很弱，不必专门防晒。"
    if peak < 350 or cloud >= 80:
        return "紫外线较弱，一般不用特意防晒。"
    if peak < 550:
        return "有一定日照，出门可以涂防晒或戴帽。"
    if peak < 700:
        return "日照较强，建议涂防晒、戴帽子。"
    return "日照强，涂防晒并尽量戴帽，中午少暴晒。"


def wind_sentence(speed, force, name):
    shown = fmt_num(speed, 1)
    base = f"最大风速约 {shown} 米/秒，{force} 级{name}"
    if force >= 8:
        return f"{base}，风很大，注意防风，骑车放慢。"
    if force >= 6:
        return f"{base}，有大风，雨伞和帽子要抓稳。"
    if force >= 5:
        return f"{base}，风比较明显，外套拉链拉好。"
    if force >= 4:
        return f"{base}，有风，但不用专门防风。"
    return f"{base}，不用防风。"


def dress_text(outfit, morning_feel, noon_feel, evening_feel, span, night_feel):
    parts = [f"{outfit}。"]
    parts.append(
        f"早上 7–9 点体感约 {fmt_num(morning_feel)}°C，"
        f"中午约 {fmt_num(noon_feel)}°C，"
        f"日温差 {fmt_num(span)}°C。"
    )
    if noon_feel >= morning_feel + 3 and noon_feel >= 14:
        if noon_feel >= 24:
            parts.append("中午会热一些，外套可以脱掉。")
        else:
            parts.append("出门带着外套，中午可以敞开。")
    elif span >= 8:
        parts.append("昼夜温差大，早晚记得加衣服。")
    if evening_feel >= morning_feel + 2:
        parts.append(f"晚通勤体感约 {fmt_num(evening_feel)}°C，比早上暖和。")
    elif evening_feel <= morning_feel - 2:
        parts.append(f"晚通勤体感约 {fmt_num(evening_feel)}°C，比早上更凉，外套别落下。")
    else:
        parts.append("早晚体感接近，一件外套可以穿一整天。")
    if night_feel <= min(morning_feel, evening_feel) - 3:
        parts.append(f"夜里体感还会降到大约 {fmt_num(night_feel)}°C。")
    return "".join(parts)


def umbrella_short(morning_rain, evening_rain, total):
    if total < 0.1 and not morning_rain and not evening_rain:
        return "不用带伞", "不用带伞"
    if morning_rain and evening_rain:
        return "早晚通勤都有雨，记得带伞", "早晚通勤都有雨，带伞"
    if morning_rain:
        return "早通勤有雨，记得带伞", "早通勤有雨，带伞"
    if evening_rain:
        return "早通勤无雨，晚通勤有雨，记得带伞", "早通勤无雨，晚通勤有雨，带伞"
    return "通勤时段没雨，但今天有降水，可以带伞", "通勤时段没雨，白天有降水，可带伞"


def umbrella_text(total, kind, morning, evening, spell):
    if not kind and not morning["rain"] and not evening["rain"]:
        return "不用带伞。早通勤 7–9 点和晚通勤 17–20 点都没有降水。"
    heads = {
        "暴雨": f"一定要带伞。今天有暴雨，累计约 {fmt_num(total)} 毫米。",
        "大雨": f"要带伞。今天有大雨，累计约 {fmt_num(total)} 毫米。",
        "中雨": f"要带伞。今天有中雨，累计约 {fmt_num(total)} 毫米。",
        "小雨": f"带伞。今天有小雨，累计约 {fmt_num(total)} 毫米。",
        "零星小雨": "可以带一把折叠伞，只有零星降水。",
    }
    head = heads.get(kind, "可以带伞。")

    def bit(info):
        if not info["rain"]:
            return "没有雨"
        return f"有雨（约 {fmt_num(info['precipMm'])} 毫米）"

    line = f"早通勤 7–9 点{bit(morning)}，晚通勤 17–20 点{bit(evening)}。"
    tail = f"降水主要在 {spell}。" if spell else ""
    return head + line + tail


def commute_block(info, label, start, end):
    text = "有雨" if info["rain"] else "无雨"
    return {
        "label": label,
        "start": start,
        "end": end,
        "precipMm": info["precipMm"],
        "rain": info["rain"],
        "text": text,
    }


def summarize_day(iso, rows, offset):
    temps = [row["t"] for row in rows]
    feels = [row["at"] for row in rows]
    winds = [row["wind"] for row in rows]
    precips = [row["prec"] for row in rows]
    daylight = [row for row in rows if 8 <= row["hour"] <= 17] or rows
    cloud = int(rnd(sum(row["cloud"] for row in daylight) / len(daylight), 0))
    cloud = max(0, min(100, cloud))
    peak_row = max(rows, key=lambda row: (row["sw"], -row["hour"]))
    peak = int(rnd(peak_row["sw"], 0))
    total = rnd(sum(precips), 1)
    wet_hours = [row["hour"] for row in rows if row["prec"] >= 0.1]
    speed = rnd(max(winds), 2)
    force, name = beaufort(speed)
    tmin = rnd(min(temps), 1)
    tmax = rnd(max(temps), 1)
    return {
        "date": iso,
        "weekday": weekday_zh(iso),
        "offset": offset,
        "hourCount": len(rows),
        "tempMin": tmin,
        "tempMax": tmax,
        "tempMean": rnd(sum(temps) / len(temps), 1),
        "apparentMin": rnd(min(feels), 1),
        "apparentMax": rnd(max(feels), 1),
        "diurnalRange": rnd(tmax - tmin, 1),
        "precipMm": total,
        "windMaxMs": speed,
        "windBeaufort": force,
        "windLabel": f"{force} 级{name}",
        "cloudCover": cloud,
        "shortwavePeak": peak,
        "shortwavePeakHour": f"{peak_row['hour']:02d}:00",
        "summary": day_summary(total, cloud, peak, wet_hours),
        "wetHours": wet_hours,
        "rows": rows,
    }


def rel_name(day, today_date):
    offset = day["offset"]
    if offset == 1:
        return "明天"
    if offset == 2:
        return "后天"
    name = day["weekday"]
    if week_monday(day["date"]) > week_monday(today_date):
        return "下" + name
    return name


def span_name(days, today_date):
    if len(days) == 1:
        return rel_name(days[0], today_date)
    return f"{rel_name(days[0], today_date)}到{rel_name(days[-1], today_date)}"


def consecutive_runs(days):
    ordered = sorted(days, key=lambda day: day["date"])
    groups = [[ordered[0]]]
    for day in ordered[1:]:
        if shift_day(groups[-1][-1]["date"], 1) == day["date"]:
            groups[-1].append(day)
        else:
            groups.append([day])
    return groups


def cold_days(today, ahead):
    found = []
    prev = today
    for day in ahead:
        min_drop = today["tempMin"] - day["tempMin"]
        mean_drop = today["tempMean"] - day["tempMean"]
        step_min = prev["tempMin"] - day["tempMin"]
        step_mean = prev["tempMean"] - day["tempMean"]
        if min_drop >= 4 or mean_drop >= 3.5 or step_min >= 4 or step_mean >= 3.5:
            found.append(day)
        prev = day
    return found


def feel_bit(feel, air_min):
    if feel > air_min - 3:
        return ""
    if -1 < feel < 1:
        return "，体感接近 0°C"
    return f"，体感大约 {fmt_num(feel)}°C"


def rain_clause(days, today_date):
    if not days:
        return ""
    top = max(days, key=lambda day: day["precipMm"])
    kind = "大雨" if top["precipMm"] >= 25 else "中雨"
    amount = fmt_num(top["precipMm"])
    if len(days) == 1:
        return f"{rel_name(top, today_date)}有{kind}，大约 {amount} 毫米"
    return (
        f"{span_name(days, today_date)}有明显降雨，"
        f"其中{rel_name(top, today_date)}约 {amount} 毫米"
    )


def recovery_days(ahead, run):
    end = run[-1]["date"]
    trough = min(day["tempMin"] for day in run)
    return [day for day in ahead if day["date"] > end and day["tempMin"] >= trough + 4]


def recovery_clause(days, today_date):
    first = days[0]
    peak = max(days, key=lambda day: day["tempMax"])
    if peak["date"] == first["date"]:
        return f"{rel_name(first, today_date)}起回暖，最高大约 {fmt_num(peak['tempMax'])}°C"
    return (
        f"{rel_name(first, today_date)}起回暖，"
        f"{rel_name(peak, today_date)}最高大约 {fmt_num(peak['tempMax'])}°C"
    )


def wind_clause(days, today_date):
    strong = [day for day in days if day["windBeaufort"] >= 6]
    if not strong:
        return ""
    top = max(strong, key=lambda day: day["windMaxMs"])
    if len(strong) == 1:
        return f"{rel_name(top, today_date)}风力较大，约 {top['windBeaufort']} 级"
    return f"{span_name(strong, today_date)}风力较大，最大约 {top['windBeaufort']} 级"


def build_outlook(today, ahead):
    cold = cold_days(today, ahead)
    run = []
    if cold:
        run = min(consecutive_runs(cold), key=lambda group: min(day["tempMin"] for day in group))
    rain_days = [day for day in ahead if day["precipMm"] >= 10]
    signals = []
    first = []
    if run:
        signals.append("降温")
        coldest = min(run, key=lambda day: day["tempMin"])
        feel = min(day["apparentMin"] for day in run)
        first.append(
            f"{span_name(run, today['date'])}明显降温，"
            f"最低大约 {fmt_num(coldest['tempMin'])}°C"
            f"{feel_bit(feel, coldest['tempMin'])}"
        )
    rain = rain_clause(rain_days, today["date"])
    if rain:
        signals.append("降雨")
        if first:
            first.append("其中" + rain)
        else:
            first.append(rain)
    gust = wind_clause(ahead, today["date"])
    if gust:
        signals.append("大风")
    recovery = recovery_days(ahead, run) if run else []
    if not run:
        warmer = [
            day for day in ahead
            if day["tempMax"] >= today["tempMax"] + 4 or day["tempMin"] >= today["tempMin"] + 4
        ]
        if warmer:
            signals.append("升温")
            recovery = warmer
    elif recovery:
        signals.append("回暖")
    second = []
    if recovery:
        second.append(recovery_clause(recovery, today["date"]))
    if gust:
        second.append(gust)
    if first:
        sentence = "，".join(first) + "。"
    else:
        sentence = ""
    if second:
        sentence += "，".join(second) + "。"
    if not sentence:
        sentence = "未来几天没有明显的降温、强降雨或大风，可以按今天的穿法准备。"
    return sentence, signals


def outlook_hook(today, ahead, signals):
    cold = "降温" in signals
    soon = [day for day in ahead if day["offset"] <= 2 and day["precipMm"] >= 10]
    heavy = any(day["precipMm"] >= 25 for day in soon)
    if cold:
        coldest = min(ahead, key=lambda day: day["tempMin"])["tempMin"]
        if soon:
            kind = "大雨" if heavy else "中雨"
            return f"明起明显降温并有{kind}，最低大约 {fmt_num(coldest)}°C"
        return f"明起明显降温，最低大约 {fmt_num(coldest)}°C"
    if soon:
        kind = "大雨" if heavy else "中雨"
        return f"明后两天有{kind}"
    if "大风" in signals:
        return "未来几天有大风"
    if "升温" in signals or "回暖" in signals:
        peak = max(ahead, key=lambda day: day["tempMax"])
        return f"未来几天会升温，最高大约 {fmt_num(peak['tempMax'])}°C"
    return ""


def day_marks(day, prev, today):
    marks = []
    if day["windBeaufort"] >= 6:
        marks.append("大风")
    if day["precipMm"] >= 0.5:
        marks.append("雨")
    cooled = prev and (
        prev["tempMin"] - day["tempMin"] >= 3 or prev["tempMean"] - day["tempMean"] >= 3
    )
    warmed = prev and (
        day["tempMin"] - prev["tempMin"] >= 3 or day["tempMean"] - prev["tempMean"] >= 3
    )
    if cooled:
        marks.append("降温")
    elif warmed:
        marks.append("升温")
    windier = day["windBeaufort"] >= 5 or (
        day["windBeaufort"] >= 4 and day["windMaxMs"] >= today["windMaxMs"] + 1.5
    )
    if windier and "大风" not in marks:
        marks.append("风")
    return marks[:2]


def public_day(day, marks):
    return {
        "date": day["date"],
        "weekday": day["weekday"],
        "offset": day["offset"],
        "hourCount": day["hourCount"],
        "summary": day["summary"],
        "tempMin": day["tempMin"],
        "tempMax": day["tempMax"],
        "tempMean": day["tempMean"],
        "apparentMin": day["apparentMin"],
        "apparentMax": day["apparentMax"],
        "precipMm": day["precipMm"],
        "windMaxMs": day["windMaxMs"],
        "windBeaufort": day["windBeaufort"],
        "windLabel": day["windLabel"],
        "marks": marks,
    }


def normalize_level(value):
    text = str(value or "").strip()
    if text in ("红", "橙", "黄", "蓝"):
        text += "色"
    if text in LEVEL_EN:
        return text
    return ""


def district_name(item):
    mapped = DISTRICTS.get(item["adcode"])
    if mapped:
        return mapped
    for text in (item["issuer"], item["title"]):
        found = re.search(r"广州市([\u4e00-\u9fff]{1,3})区", text)
        if found:
            return found.group(1)
    return ""


def normalize_warning(raw):
    if not isinstance(raw, dict):
        return None
    adcode = str(raw.get("adcode") or "").strip()
    if not re.fullmatch(r"\d{6}", adcode):
        return None
    title = str(raw.get("title") or "").strip()
    issuer = str(raw.get("issuer") or "").strip()
    kind = str(raw.get("type") or "").strip()
    level = normalize_level(raw.get("level"))
    issued = str(raw.get("issue_time") or "").strip()
    href = str(raw.get("source_url") or "").strip()
    ident = str(raw.get("id") or "").strip()
    if not (title and issuer and kind and level and ident and href and re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$", issued
    )):
        return None
    if not (href.startswith("http://") or href.startswith("https://")):
        return None
    scope = str(raw.get("match_scope") or "").strip()
    if scope not in ("city", "district", "province"):
        scope = ""
    item = {
        "id": ident[:80],
        "adcode": adcode,
        "title": title[:120],
        "type": kind[:20],
        "level": level,
        "levelEn": LEVEL_EN[level],
        "issuer": issuer[:80],
        "issueTime": issued,
        "matchScope": scope,
        "sourceUrl": href,
    }
    description = str(raw.get("description") or "").strip()
    if description:
        item["description"] = description[:2000]
    return item


def warning_bucket(item):
    if item["adcode"] == "440100" or item["matchScope"] == "city":
        return "city"
    blob = item["issuer"] + item["title"]
    if item["adcode"] == "440112" or "黄埔" in blob:
        return "huangpu"
    return "other"


def dedupe_warnings(items):
    best = {}
    for item in items:
        key = (item["adcode"], item["type"])
        current = best.get(key)
        rank = LEVEL_RANK[item["level"]]
        if current is None:
            best[key] = item
            continue
        current_rank = LEVEL_RANK[current["level"]]
        if rank > current_rank or (rank == current_rank and item["issueTime"] >= current["issueTime"]):
            best[key] = item
    return list(best.values())


def sort_warnings(items):
    return sorted(items, key=lambda item: (-LEVEL_RANK[item["level"]], item["issueTime"]), reverse=False)


def build_other_summary(items, huangpu_exists):
    grouped = {}
    for item in items:
        name = district_name(item)
        if not name or name == "黄埔":
            name = "其他片区"
        key = (item["type"], item["level"])
        bucket = grouped.setdefault(key, [])
        if name not in bucket:
            bucket.append(name)
    if not grouped:
        return None
    groups = []
    for (kind, level), names in grouped.items():
        names.sort(key=lambda name: DISTRICT_ORDER.index(name) if name in DISTRICT_ORDER else 99)
        groups.append({
            "type": kind,
            "level": level,
            "levelEn": LEVEL_EN[level],
            "districts": names,
        })
    groups.sort(key=lambda group: (-LEVEL_RANK[group["level"]], group["type"]))
    seen = []
    for group in groups:
        for name in group["districts"]:
            if name not in seen:
                seen.append(name)
    chunks = []
    for group in groups:
        chunks.append(f"{'、'.join(group['districts'])}为{group['type']}{group['level']}")
    prefix = "" if huangpu_exists else "黄埔暂无单独预警。"
    text = f"{prefix}广州其他 {len(seen)} 个区有生效预警：" + "；".join(chunks) + "。"
    return {"districtCount": len(seen), "text": text, "groups": groups}


def warning_clause(document):
    if document["status"] != "ok":
        return "预警这次没有更新"
    huangpu = document["huangpu"]
    city = document["city"]
    other = document.get("otherSummary")
    if huangpu:
        top = huangpu[0]
        clause = f"黄埔{top['type']}{top['level']}预警生效"
        if city:
            clause += f"，广州同时有{city[0]['type']}{city[0]['level']}预警"
        elif other:
            clause += f"，另外 {other['districtCount']} 个区也有预警"
        return clause
    bits = []
    if city or other:
        bits.append("黄埔暂无单独预警")
    if city:
        top = city[0]
        bits.append(f"广州已发{top['type']}{top['level']}预警")
    elif other:
        group = other["groups"][0]
        bits.append(f"广州多区有{group['type']}{group['level']}预警")
    return "，".join(bits)


def build_warnings(payload, generated_at):
    if payload is None:
        return {
            "status": "error",
            "source": "中央气象台 (nmc.cn)",
            "sourceUrl": "http://www.nmc.cn/",
            "huangpu": [],
            "city": [],
            "otherSummary": None,
            "message": "这次没有取到广州实时预警。",
        }, "error"
    data = unwrap(payload, "warnings")
    raw_rows = data.get("warnings")
    if not isinstance(raw_rows, list):
        raise ValueError("warnings payload has no warnings array")
    parsed = [item for item in (normalize_warning(row) for row in raw_rows) if item]
    if raw_rows and not parsed:
        raise ValueError("warnings list could not be parsed")
    parsed = dedupe_warnings(parsed)
    huangpu = sort_warnings([item for item in parsed if warning_bucket(item) == "huangpu"])
    city = sort_warnings([item for item in parsed if warning_bucket(item) == "city"])
    other_items = [item for item in parsed if warning_bucket(item) == "other"]
    other = build_other_summary(other_items, bool(huangpu))
    updated = str(data.get("updated_at") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00", updated):
        updated = generated_at
    source = str(data.get("source") or "").strip() or "中央气象台 (nmc.cn)"
    if "中央气象台" not in source and "nmc" not in source.lower():
        source = "中央气象台 (nmc.cn)"
    return {
        "status": "ok",
        "updatedAt": updated,
        "source": source[:80],
        "sourceUrl": "http://www.nmc.cn/",
        "huangpu": huangpu,
        "city": city,
        "otherSummary": other,
    }, "ok"


def location_block(meta):
    location = {
        "name": PLACE,
        "latitude": LAT,
        "longitude": LON,
        "model": "ifs",
    }
    grid_lat = meta.get("gridLatitude")
    grid_lon = meta.get("gridLongitude")
    if isinstance(grid_lat, (int, float)) and not isinstance(grid_lat, bool):
        location["gridLatitude"] = rnd(float(grid_lat), 4)
    if isinstance(grid_lon, (int, float)) and not isinstance(grid_lon, bool):
        location["gridLongitude"] = rnd(float(grid_lon), 4)
    elev = meta.get("elevation")
    if isinstance(elev, (int, float)) and not isinstance(elev, bool):
        location["elevation"] = rnd(float(elev), 1)
    return location


def build_today(day):
    rows = day["rows"]
    morning = window(rows, 7, 9)
    evening = window(rows, 17, 20)
    if morning is None or evening is None:
        raise ValueError(f"{day['date']} is missing commute hours")
    noon_rows = [row for row in rows if 11 <= row["hour"] <= 16] or rows
    night_rows = [row for row in rows if row["hour"] >= 21 or row["hour"] <= 6] or rows
    noon_feel = rnd(max(row["at"] for row in noon_rows), 1)
    night_feel = rnd(min(row["at"] for row in night_rows), 1)
    outfit, short = outfit_for(morning["apparentMin"])
    lead_umbrella, chat_umbrella = umbrella_short(
        morning["rain"], evening["rain"], day["precipMm"]
    )
    kind = rain_kind(day["precipMm"])
    spell = format_spell(day["wetHours"])
    force, name = beaufort(day["windMaxMs"])
    metrics = [
        {"label": "气温", "value": f"{fmt_num(day['tempMin'])}–{fmt_num(day['tempMax'])}°C"},
        {"label": "体感", "value": f"{fmt_num(day['apparentMin'])}–{fmt_num(day['apparentMax'])}°C"},
        {"label": "温差", "value": f"{fmt_num(day['diurnalRange'])}°C"},
        {"label": "风力", "value": f"{force} 级{name}"},
        {"label": "降水", "value": "无" if not kind else f"{kind} {fmt_num(day['precipMm'])} mm"},
    ]
    advice = {
        "dress": dress_text(
            outfit,
            morning["apparentMin"],
            noon_feel,
            evening["apparentMin"],
            day["diurnalRange"],
            night_feel,
        ),
        "umbrella": umbrella_text(day["precipMm"], kind, morning, evening, spell),
        "sunWind": sun_sentence(day["shortwavePeak"], day["cloudCover"]) + wind_sentence(
            day["windMaxMs"], force, name
        ),
    }
    return {
        "date": day["date"],
        "weekday": day["weekday"],
        "hourCount": day["hourCount"],
        "summary": day["summary"],
        "lead": f"穿{short}。{lead_umbrella}。",
        "tempMin": day["tempMin"],
        "tempMax": day["tempMax"],
        "tempMean": day["tempMean"],
        "apparentMin": day["apparentMin"],
        "apparentMax": day["apparentMax"],
        "diurnalRange": day["diurnalRange"],
        "precipMm": day["precipMm"],
        "windMaxMs": day["windMaxMs"],
        "windBeaufort": day["windBeaufort"],
        "windLabel": day["windLabel"],
        "cloudCover": day["cloudCover"],
        "shortwavePeak": day["shortwavePeak"],
        "shortwavePeakHour": day["shortwavePeakHour"],
        "morningCommute": commute_block(morning, "早通勤", "07:00", "09:00"),
        "eveningCommute": commute_block(evening, "晚通勤", "17:00", "20:00"),
        "advice": advice,
        "metrics": metrics,
        "outfitShort": short,
        "umbrellaShort": chat_umbrella,
    }


def build_chat_brief(today, hook, warnings_doc):
    head = (
        f"广州黄埔今天 {fmt_num(today['tempMin'])}–{fmt_num(today['tempMax'])}°C，"
        f"{today['outfitShort']}；{today['umbrellaShort']}"
    )
    bits = [bit for bit in (warning_clause(warnings_doc), hook) if bit]
    if bits:
        return head + "。" + "，".join(bits) + "。"
    return head + "。"


def build_document(rows, meta, warnings_payload, generated_at):
    grouped = group_days(rows)
    if len(grouped) < 4:
        raise ValueError("forecast has fewer than 4 calendar days")
    order = [day for day, _ in grouped]
    today_iso = pick_today(order, datetime.strptime(generated_at[:19], "%Y-%m-%dT%H:%M:%S"))
    by_date = dict(grouped)
    if today_iso not in by_date:
        raise ValueError("forecast has no day to treat as today")
    today_rows = by_date[today_iso]
    if len(today_rows) < 18:
        raise ValueError(f"{today_iso} has only {len(today_rows)} hours")
    ahead_rows = []
    for offset in range(1, 7):
        iso = shift_day(today_iso, offset)
        rows_for_day = by_date.get(iso)
        if not rows_for_day:
            break
        if len(rows_for_day) < 18:
            break
        ahead_rows.append((iso, rows_for_day))
    if len(ahead_rows) < 3:
        raise ValueError("forecast does not cover the next 3 days")
    today_stat = summarize_day(today_iso, today_rows, 0)
    ahead = [summarize_day(iso, day_rows, index + 1) for index, (iso, day_rows) in enumerate(ahead_rows)]
    headline, signals = build_outlook(today_stat, ahead)
    hook = outlook_hook(today_stat, ahead, signals)
    warnings_doc, warnings_status = build_warnings(warnings_payload, generated_at)
    today = build_today(today_stat)
    today["marks"] = day_marks(today_stat, None, today_stat)
    outlook_days = []
    prev = today_stat
    for day in ahead:
        outlook_days.append(public_day(day, day_marks(day, prev, today_stat)))
        prev = day
    chat_brief = build_chat_brief(today, hook, warnings_doc)
    today.pop("outfitShort")
    today.pop("umbrellaShort")
    document = {
        "version": 1,
        "timezone": "Asia/Shanghai",
        "generatedAt": generated_at,
        "location": location_block(meta),
        "forecastStatus": "ok",
        "warningsStatus": warnings_status,
        "attribution": ATTRIBUTION,
        "sources": [
            {"name": "晴川观象", "detail": "ECMWF IFS 数值预报"},
            {"name": "中央气象台", "detail": "nmc.cn 实时预警", "url": "http://www.nmc.cn/"},
        ],
        "query": {"forecast": FORECAST_QUERY, "warnings": WARNINGS_QUERY},
        "chatBrief": chat_brief,
        "today": today,
        "outlook": {
            "headline": headline,
            "from": outlook_days[0]["date"],
            "to": outlook_days[-1]["date"],
            "signals": signals,
            "days": outlook_days,
        },
        "warnings": warnings_doc,
    }
    if warnings_status != "ok":
        document["problems"] = [{
            "id": "warnings",
            "message": warnings_doc.get("message") or "这次没有取到广州实时预警。",
        }]
    return document


def write_atomic(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Fetch Huangpu weather into data/weather.json")
    parser.add_argument("--forecast-json", type=Path, help="offline qc-meteo forecast payload")
    parser.add_argument("--warnings-json", type=Path, help="offline qc-meteo warnings payload")
    parser.add_argument("--output", type=Path, default=PATH, help="destination, default data/weather.json")
    parser.add_argument("--qc-meteo", help="path to the qc-meteo binary")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    previous = load_previous(args.output)
    binary = None
    try:
        if args.forecast_json:
            forecast_payload = load_json_file(args.forecast_json, "forecast")
        else:
            binary = resolve_binary(args.qc_meteo)
            forecast_payload = run_qc(binary, FORECAST_ARGS)
        rows, meta = rows_from_forecast(forecast_payload)
    except Exception as exc:  # noqa: BLE001 — keep the previous snapshot
        print(f"ERROR  预报没有取到（{exc}）", file=sys.stderr)
        if previous:
            print(f"KEEP  {args.output}")
        else:
            print("ERROR  没有旧的 weather.json 可保留", file=sys.stderr)
        return 1

    warnings_payload = None
    try:
        if args.warnings_json:
            warnings_payload = load_json_file(args.warnings_json, "warnings")
        else:
            if binary is None:
                binary = resolve_binary(args.qc_meteo)
            warnings_payload = run_qc(binary, WARNINGS_ARGS)
    except Exception as exc:  # noqa: BLE001 — forecast can still be published
        warnings_payload = None
        print(f"WARN  广州预警这次没有取到（{exc}），预报仍会写入", file=sys.stderr)

    generated_at = stamp(now_shanghai())
    try:
        document = build_document(rows, meta, warnings_payload, generated_at)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR  预报没有聚合成可发布的结果（{exc}）", file=sys.stderr)
        if previous:
            print(f"KEEP  {args.output}")
        return 1
    errors = validate(document)
    if errors:
        print("ERROR  refused to write weather.json:", file=sys.stderr)
        for err in errors:
            print(f"ERROR  {err}", file=sys.stderr)
        if previous:
            print(f"KEEP  {args.output}")
        return 1
    write_atomic(args.output, document)
    today = document["today"]
    print(f"OK  weather  {today['date']}  {today['summary']}  warnings {document['warningsStatus']}")
    print(document["chatBrief"])
    print(f"WROTE  {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
