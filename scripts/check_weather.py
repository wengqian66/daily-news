#!/usr/bin/env python3
"""Validate data/weather.json before it is published.

The page can omit the weather card. A present file must be a real Huangpu
snapshot: Shanghai timestamps, sane temperatures, a non-empty chatBrief, and
warning rows that are either Guangzhou city / Huangpu or an aggregated note.
"""

import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "data" / "weather.json"

ISO_DT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
CLOCK = re.compile(r"^\d{2}:\d{2}$")
ADCODE = re.compile(r"^\d{6}$")

LEVELS = {"红色", "橙色", "黄色", "蓝色"}
LEVEL_EN = {"red", "orange", "yellow", "blue"}
MARKS = {"雨", "风", "大风", "降温", "升温"}
SIGNALS = {"降温", "升温", "降雨", "大风", "回暖"}

# Upper bound of each Beaufort force, in m/s. Force 12 is everything above 11.
BEAUFORT_LIMITS = [
    (0.3, 0, "无风"),
    (1.6, 1, "软风"),
    (3.4, 2, "轻风"),
    (5.5, 3, "微风"),
    (8.0, 4, "和风"),
    (10.8, 5, "清劲风"),
    (13.9, 6, "强风"),
    (17.2, 7, "疾风"),
    (20.8, 8, "大风"),
    (24.5, 9, "烈风"),
    (28.5, 10, "狂风"),
    (32.7, 11, "暴风"),
]


def beaufort(speed):
    """Return (force, Chinese name) for a 10 m wind speed in m/s."""
    for limit, force, name in BEAUFORT_LIMITS:
        if speed < limit:
            return force, name
    return 12, "飓风"


def is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_bool(value):
    return type(value) is bool


def parse_day(value):
    if not isinstance(value, str) or not ISO_DAY.match(value):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


def shift_day(iso, days):
    parsed = parse_day(iso)
    if parsed is None:
        return ""
    return (parsed + timedelta(days=days)).strftime("%Y-%m-%d")


def weekday_zh(iso):
    parsed = parse_day(iso)
    if parsed is None:
        return ""
    return "周" + "一二三四五六日"[parsed.weekday()]


def require_text(errors, value, where, limit):
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{where} is required")
        return
    if len(value) > limit:
        errors.append(f"{where} is longer than {limit} characters")


def check_temp(errors, value, where):
    if not is_number(value) or not -20 <= value <= 50:
        errors.append(f"{where} must be a temperature from -20 to 50")


def check_feel(errors, value, where):
    if not is_number(value) or not -30 <= value <= 55:
        errors.append(f"{where} must be an apparent temperature from -30 to 55")


def check_wind(errors, item, where):
    speed = item.get("windMaxMs")
    force = item.get("windBeaufort")
    label = item.get("windLabel")
    if not is_number(speed) or not 0 <= speed <= 60:
        errors.append(f"{where}.windMaxMs must be a wind speed from 0 to 60 m/s")
        return
    expected, name = beaufort(speed)
    if force != expected:
        errors.append(f"{where}.windBeaufort must be {expected} for {speed} m/s")
    if label != f"{expected} 级{name}":
        errors.append(f'{where}.windLabel must be "{expected} 级{name}"')


def check_marks(errors, marks, where):
    if not isinstance(marks, list):
        errors.append(f"{where}.marks must be an array")
        return
    if len(marks) > 2:
        errors.append(f"{where}.marks has more than 2 items")
    for mark in marks:
        if mark not in MARKS:
            errors.append(f"{where}.marks has an unknown mark")


def validate(data):
    errors = []
    if not isinstance(data, dict):
        return ["root must be an object"]

    if data.get("version") != 1:
        errors.append("version must be 1")
    if data.get("timezone") != "Asia/Shanghai":
        errors.append('timezone must be "Asia/Shanghai"')
    generated = data.get("generatedAt")
    if not isinstance(generated, str) or not ISO_DT.match(generated):
        errors.append("generatedAt must be YYYY-MM-DDTHH:MM:SS+08:00")
    elif parse_day(generated[:10]) is None:
        errors.append("generatedAt is not a real date")

    if data.get("forecastStatus") != "ok":
        errors.append('forecastStatus must be "ok"')
    if data.get("warningsStatus") not in ("ok", "error"):
        errors.append('warningsStatus must be "ok" or "error"')

    attribution = data.get("attribution")
    require_text(errors, attribution, "attribution", 200)
    if isinstance(attribution, str):
        if "晴川观象" not in attribution or "IFS" not in attribution:
            errors.append("attribution must credit 晴川观象（ECMWF IFS）")
        if "中央气象台" not in attribution:
            errors.append("attribution must credit 中央气象台")

    errors.extend(validate_sources(data.get("sources")))
    errors.extend(validate_query(data.get("query")))
    errors.extend(validate_location(data.get("location")))

    brief = data.get("chatBrief")
    require_text(errors, brief, "chatBrief", 220)
    if isinstance(brief, str):
        if "黄埔" not in brief:
            errors.append("chatBrief must mention 黄埔")
        if "°" not in brief:
            errors.append("chatBrief must include a temperature")
        for bad in ("None", "nan", "NaN", "undefined"):
            if bad in brief:
                errors.append(f"chatBrief contains {bad}")

    today = data.get("today")
    if not isinstance(today, dict):
        errors.append("today must be an object")
        today = None
    else:
        errors.extend(validate_today(today))

    errors.extend(validate_outlook(data.get("outlook"), today))
    errors.extend(validate_warnings(data.get("warnings"), data.get("warningsStatus")))

    problems = data.get("problems")
    if problems is not None:
        errors.extend(validate_problems(problems))
    if data.get("warningsStatus") == "error":
        if not isinstance(problems, list) or not problems:
            errors.append("problems must explain a warnings failure")

    return errors


def validate_sources(sources):
    errors = []
    if not isinstance(sources, list) or len(sources) < 2:
        return ["sources must include 晴川观象 and 中央气象台"]
    names = []
    for i, source in enumerate(sources):
        where = f"sources[{i}]"
        if not isinstance(source, dict):
            errors.append(f"{where} must be an object")
            continue
        name = source.get("name")
        require_text(errors, name, f"{where}.name", 40)
        require_text(errors, source.get("detail"), f"{where}.detail", 80)
        if isinstance(name, str):
            names.append(name)
        if "url" in source:
            url = source.get("url")
            if not isinstance(url, str) or not (url.startswith("https://") or url.startswith("http://")):
                errors.append(f"{where}.url must start with http:// or https://")
    if "晴川观象" not in names or "中央气象台" not in names:
        errors.append("sources must include 晴川观象 and 中央气象台")
    return errors


def validate_query(query):
    errors = []
    if not isinstance(query, dict):
        return ["query must be an object"]
    forecast = query.get("forecast")
    warnings = query.get("warnings")
    require_text(errors, forecast, "query.forecast", 400)
    require_text(errors, warnings, "query.warnings", 200)
    if isinstance(forecast, str):
        if "--lat 23.1814" not in forecast or "--lon 113.4806" not in forecast:
            errors.append("query.forecast must request the Huangpu point")
        if "--model ifs" not in forecast:
            errors.append("query.forecast must use the ifs model")
        if re.search(r"(^|\s)weather(\s|$)", forecast):
            errors.append("query.forecast must not call qc-meteo weather")
    if isinstance(warnings, str) and "广州" not in warnings:
        errors.append("query.warnings must request 广州")
    return errors


def validate_location(location):
    errors = []
    if not isinstance(location, dict):
        return ["location must be an object"]
    if location.get("name") != "广州黄埔":
        errors.append('location.name must be "广州黄埔"')
    lat = location.get("latitude")
    lon = location.get("longitude")
    if not is_number(lat) or abs(lat - 23.1814) > 0.0001:
        errors.append("location.latitude must be 23.1814")
    if not is_number(lon) or abs(lon - 113.4806) > 0.0001:
        errors.append("location.longitude must be 113.4806")
    if location.get("model") != "ifs":
        errors.append('location.model must be "ifs"')
    for key, low, high in (("gridLatitude", 22, 25), ("gridLongitude", 112, 115)):
        if key not in location:
            continue
        value = location.get(key)
        if not is_number(value) or not low <= value <= high:
            errors.append(f"location.{key} must stay near Guangzhou")
    if "elevation" in location:
        elev = location.get("elevation")
        if not is_number(elev) or not -10 <= elev <= 500:
            errors.append("location.elevation must be from -10 to 500 when present")
    return errors


def validate_today(today):
    errors = []
    day = today.get("date")
    if parse_day(day) is None:
        errors.append("today.date must be a real YYYY-MM-DD")
    elif today.get("weekday") != weekday_zh(day):
        errors.append("today.weekday does not match today.date")
    hours = today.get("hourCount")
    if not isinstance(hours, int) or isinstance(hours, bool) or not 18 <= hours <= 24:
        errors.append("today.hourCount must be an integer from 18 to 24")
    check_temp(errors, today.get("tempMin"), "today.tempMin")
    check_temp(errors, today.get("tempMax"), "today.tempMax")
    check_feel(errors, today.get("apparentMin"), "today.apparentMin")
    check_feel(errors, today.get("apparentMax"), "today.apparentMax")
    tmin, tmax = today.get("tempMin"), today.get("tempMax")
    if is_number(tmin) and is_number(tmax) and tmin > tmax:
        errors.append("today.tempMin must not exceed today.tempMax")
    fmin, fmax = today.get("apparentMin"), today.get("apparentMax")
    if is_number(fmin) and is_number(fmax) and fmin > fmax:
        errors.append("today.apparentMin must not exceed today.apparentMax")
    mean = today.get("tempMean")
    if not is_number(mean) or not -20 <= mean <= 50:
        errors.append("today.tempMean must be a temperature from -20 to 50")
    elif is_number(tmin) and is_number(tmax) and not tmin - 0.15 <= mean <= tmax + 0.15:
        errors.append("today.tempMean must sit inside the daily range")
    span = today.get("diurnalRange")
    if not is_number(span) or not 0 <= span <= 30:
        errors.append("today.diurnalRange must be from 0 to 30")
    elif is_number(tmin) and is_number(tmax) and abs(span - (tmax - tmin)) > 0.05:
        errors.append("today.diurnalRange must equal tempMax - tempMin")
    precip = today.get("precipMm")
    if not is_number(precip) or not 0 <= precip <= 500:
        errors.append("today.precipMm must be from 0 to 500")
    check_wind(errors, today, "today")
    cloud = today.get("cloudCover")
    if not is_number(cloud) or not 0 <= cloud <= 100:
        errors.append("today.cloudCover must be from 0 to 100")
    peak = today.get("shortwavePeak")
    if not is_number(peak) or not 0 <= peak <= 1400:
        errors.append("today.shortwavePeak must be from 0 to 1400 W/m²")
    hour = today.get("shortwavePeakHour")
    if not isinstance(hour, str) or not CLOCK.match(hour):
        errors.append("today.shortwavePeakHour must be HH:MM")
    require_text(errors, today.get("summary"), "today.summary", 16)
    require_text(errors, today.get("lead"), "today.lead", 160)
    check_marks(errors, today.get("marks"), "today")
    advice = today.get("advice")
    if not isinstance(advice, dict):
        errors.append("today.advice must be an object")
    else:
        for field in ("dress", "umbrella", "sunWind"):
            require_text(errors, advice.get(field), f"today.advice.{field}", 400)
    errors.extend(validate_commute(today.get("morningCommute"), "today.morningCommute", "07:00", "09:00", precip))
    errors.extend(validate_commute(today.get("eveningCommute"), "today.eveningCommute", "17:00", "20:00", precip))
    errors.extend(validate_metrics(today.get("metrics")))
    return errors


def validate_commute(commute, where, start, end, daily):
    errors = []
    if not isinstance(commute, dict):
        return [f"{where} must be an object"]
    if commute.get("start") != start or commute.get("end") != end:
        errors.append(f"{where} must cover {start}–{end}")
    precip = commute.get("precipMm")
    if not is_number(precip) or not 0 <= precip <= 300:
        errors.append(f"{where}.precipMm must be from 0 to 300")
    elif is_number(daily) and precip > daily + 0.2:
        errors.append(f"{where}.precipMm cannot exceed the daily total")
    rain = commute.get("rain")
    if not is_bool(rain):
        errors.append(f"{where}.rain must be a boolean")
    elif is_number(precip) and rain != (precip >= 0.1):
        errors.append(f"{where}.rain must be true when precipMm is at least 0.1")
    require_text(errors, commute.get("text"), f"{where}.text", 40)
    return errors


def validate_metrics(metrics):
    errors = []
    if not isinstance(metrics, list) or not 4 <= len(metrics) <= 6:
        return ["today.metrics must have 4 to 6 items"]
    labels = []
    for i, item in enumerate(metrics):
        where = f"today.metrics[{i}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be an object")
            continue
        require_text(errors, item.get("label"), f"{where}.label", 12)
        require_text(errors, item.get("value"), f"{where}.value", 24)
        if isinstance(item.get("label"), str):
            labels.append(item["label"])
    for label in ("气温", "体感", "温差", "风力", "降水"):
        if label not in labels:
            errors.append(f'today.metrics must include "{label}"')
    return errors


def validate_outlook(outlook, today):
    errors = []
    if not isinstance(outlook, dict):
        return ["outlook must be an object"]
    require_text(errors, outlook.get("headline"), "outlook.headline", 240)
    signals = outlook.get("signals")
    if not isinstance(signals, list):
        errors.append("outlook.signals must be an array")
    else:
        for signal in signals:
            if signal not in SIGNALS:
                errors.append("outlook.signals has an unknown signal")
    days = outlook.get("days")
    if not isinstance(days, list) or not 3 <= len(days) <= 6:
        errors.append("outlook.days must have 3 to 6 days")
        return errors
    today_date = today.get("date") if isinstance(today, dict) else ""
    if outlook.get("from") != days[0].get("date") if isinstance(days[0], dict) else True:
        errors.append("outlook.from must be the first outlook day")
    if outlook.get("to") != days[-1].get("date") if isinstance(days[-1], dict) else True:
        errors.append("outlook.to must be the last outlook day")
    prev = ""
    for i, day in enumerate(days):
        where = f"outlook.days[{i}]"
        if not isinstance(day, dict):
            errors.append(f"{where} must be an object")
            continue
        expected = shift_day(today_date, i + 1) if parse_day(today_date) else ""
        date = day.get("date")
        if parse_day(date) is None:
            errors.append(f"{where}.date must be a real YYYY-MM-DD")
        elif expected and date != expected:
            errors.append(f"{where}.date must be {expected}")
        elif day.get("weekday") != weekday_zh(date):
            errors.append(f"{where}.weekday does not match the date")
        if prev and isinstance(date, str) and date <= prev:
            errors.append(f"{where}.date must be later than {prev}")
        prev = date if isinstance(date, str) else prev
        if day.get("offset") != i + 1:
            errors.append(f"{where}.offset must be {i + 1}")
        hours = day.get("hourCount")
        if not isinstance(hours, int) or isinstance(hours, bool) or not 18 <= hours <= 24:
            errors.append(f"{where}.hourCount must be an integer from 18 to 24")
        check_temp(errors, day.get("tempMin"), f"{where}.tempMin")
        check_temp(errors, day.get("tempMax"), f"{where}.tempMax")
        tmin, tmax = day.get("tempMin"), day.get("tempMax")
        if is_number(tmin) and is_number(tmax) and tmin > tmax:
            errors.append(f"{where}.tempMin must not exceed tempMax")
        mean = day.get("tempMean")
        if not is_number(mean) or not -20 <= mean <= 50:
            errors.append(f"{where}.tempMean must be a temperature from -20 to 50")
        elif is_number(tmin) and is_number(tmax) and not tmin - 0.15 <= mean <= tmax + 0.15:
            errors.append(f"{where}.tempMean must sit inside the daily range")
        check_feel(errors, day.get("apparentMin"), f"{where}.apparentMin")
        check_feel(errors, day.get("apparentMax"), f"{where}.apparentMax")
        precip = day.get("precipMm")
        if not is_number(precip) or not 0 <= precip <= 500:
            errors.append(f"{where}.precipMm must be from 0 to 500")
        check_wind(errors, day, where)
        require_text(errors, day.get("summary"), f"{where}.summary", 16)
        check_marks(errors, day.get("marks"), where)
    return errors


def validate_warnings(warnings, status):
    errors = []
    if not isinstance(warnings, dict):
        return ["warnings must be an object"]
    if warnings.get("status") != status:
        errors.append("warnings.status must match warningsStatus")
    source = warnings.get("source")
    require_text(errors, source, "warnings.source", 80)
    if isinstance(source, str) and "中央气象台" not in source and "nmc" not in source.lower():
        errors.append("warnings.source must credit 中央气象台 or nmc")
    url = warnings.get("sourceUrl")
    if url != "http://www.nmc.cn/" and url != "https://www.nmc.cn/":
        errors.append("warnings.sourceUrl must be the nmc.cn home page")
    for key in ("huangpu", "city"):
        rows = warnings.get(key)
        if not isinstance(rows, list):
            errors.append(f"warnings.{key} must be an array")
            continue
        if status == "error" and rows:
            errors.append(f"warnings.{key} must be empty when warnings failed")
        for i, row in enumerate(rows):
            errors.extend(validate_warning(row, f"warnings.{key}[{i}]", key))
    other = warnings.get("otherSummary")
    if status == "error":
        require_text(errors, warnings.get("message"), "warnings.message", 200)
        if other is not None:
            errors.append("warnings.otherSummary must be null when warnings failed")
        return errors
    updated = warnings.get("updatedAt")
    if not isinstance(updated, str) or not ISO_DT.match(updated):
        errors.append("warnings.updatedAt must be YYYY-MM-DDTHH:MM:SS+08:00")
    if other is None:
        return errors
    if not isinstance(other, dict):
        return errors + ["warnings.otherSummary must be an object or null"]
    require_text(errors, other.get("text"), "warnings.otherSummary.text", 400)
    groups = other.get("groups")
    if not isinstance(groups, list) or not groups:
        errors.append("warnings.otherSummary.groups must be a non-empty array")
        return errors
    seen = []
    for i, group in enumerate(groups):
        where = f"warnings.otherSummary.groups[{i}]"
        if not isinstance(group, dict):
            errors.append(f"{where} must be an object")
            continue
        if not isinstance(group.get("type"), str) or not group["type"].strip():
            errors.append(f"{where}.type is required")
        if group.get("level") not in LEVELS:
            errors.append(f"{where}.level must be 红/橙/黄/蓝")
        if group.get("levelEn") not in LEVEL_EN:
            errors.append(f"{where}.levelEn must be red, orange, yellow, or blue")
        districts = group.get("districts")
        if not isinstance(districts, list) or not districts:
            errors.append(f"{where}.districts must be a non-empty array")
            continue
        for name in districts:
            if not isinstance(name, str) or not name.strip():
                errors.append(f"{where}.districts has an empty name")
                continue
            if name == "黄埔":
                errors.append(f"{where}.districts must not repeat 黄埔")
            if name not in seen:
                seen.append(name)
    count = other.get("districtCount")
    if not isinstance(count, int) or isinstance(count, bool) or count != len(seen):
        errors.append("warnings.otherSummary.districtCount must match the listed districts")
    return errors


def validate_warning(row, where, bucket):
    errors = []
    if not isinstance(row, dict):
        return [f"{where} must be an object"]
    require_text(errors, row.get("id"), f"{where}.id", 80)
    require_text(errors, row.get("title"), f"{where}.title", 120)
    require_text(errors, row.get("type"), f"{where}.type", 20)
    require_text(errors, row.get("issuer"), f"{where}.issuer", 80)
    if row.get("level") not in LEVELS:
        errors.append(f"{where}.level must be 红/橙/黄/蓝")
    if row.get("levelEn") not in LEVEL_EN:
        errors.append(f"{where}.levelEn must be red, orange, yellow, or blue")
    adcode = row.get("adcode")
    if not isinstance(adcode, str) or not ADCODE.match(adcode):
        errors.append(f"{where}.adcode must be a 6-digit string")
    scope = row.get("matchScope")
    if scope not in ("city", "district", "province", ""):
        errors.append(f"{where}.matchScope is not a known scope")
    title = row.get("title") if isinstance(row.get("title"), str) else ""
    issuer = row.get("issuer") if isinstance(row.get("issuer"), str) else ""
    if bucket == "huangpu":
        if adcode != "440112" and "黄埔" not in title and "黄埔" not in issuer:
            errors.append(f"{where} is not a Huangpu warning")
    if bucket == "city":
        if adcode != "440100" and scope != "city":
            errors.append(f"{where} is not a Guangzhou city warning")
    issued = row.get("issueTime")
    if not isinstance(issued, str) or not ISO_DT.match(issued):
        errors.append(f"{where}.issueTime must be YYYY-MM-DDTHH:MM:SS+08:00")
    href = row.get("sourceUrl")
    if not isinstance(href, str) or not (href.startswith("https://") or href.startswith("http://")):
        errors.append(f"{where}.sourceUrl must start with http:// or https://")
    if "description" in row and not isinstance(row.get("description"), str):
        errors.append(f"{where}.description must be a string when present")
    elif isinstance(row.get("description"), str) and len(row["description"]) > 2000:
        errors.append(f"{where}.description is too long")
    return errors


def validate_problems(problems):
    errors = []
    if not isinstance(problems, list):
        return ["problems must be an array when present"]
    for i, problem in enumerate(problems):
        if not isinstance(problem, dict):
            errors.append(f"problems[{i}] must be an object")
            continue
        if not isinstance(problem.get("id"), str) or not problem["id"].strip():
            errors.append(f"problems[{i}].id is required")
        if not isinstance(problem.get("message"), str) or not problem["message"].strip():
            errors.append(f"problems[{i}].message is required")
    return errors


def main() -> int:
    try:
        data = json.loads(PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"ERROR  missing {PATH}", file=sys.stderr)
        return 1
    except json.JSONDecodeError as exc:
        print(f"ERROR  {PATH} is not valid JSON: {exc}", file=sys.stderr)
        return 1

    errors = validate(data)
    if errors:
        print(f"{PATH} has {len(errors)} error(s):", file=sys.stderr)
        for err in errors:
            print(f"ERROR  {err}", file=sys.stderr)
        return 1

    today = data.get("today") or {}
    warnings = data.get("warnings") or {}
    huangpu = warnings.get("huangpu") or []
    city = warnings.get("city") or []
    other = warnings.get("otherSummary") or {}
    districts = other.get("districtCount") or 0
    print(
        f"OK  {PATH}  {today.get('date')}  "
        f"warnings {data.get('warningsStatus')}  "
        f"huangpu {len(huangpu)}  city {len(city)}  other districts {districts}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
