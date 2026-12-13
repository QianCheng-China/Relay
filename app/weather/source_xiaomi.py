# -*- coding: utf-8 -*-
"""小米天气数据源(MIUI 同源,免 Key)。
搜索:wtr-v3/location/city/search?name=
数据:wtr-v3/weather/all?latitude&longitude&locationKey&days=15&appKey=weather20151024
     &sign=zUFJoAR2ZVrDy1vF3D07&isGlobal=false&locale=zh_cn
字段值可能是裸数字、{"value":x} 或带单位字符串,统一用 wxcodes.num_loose 取数。
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta
from urllib.parse import quote as _uq

import requests as _rq

S = {}
_fetch_lock = threading.Lock()
_last_fetch = 0.0
_err = [""]

SEARCH_URL = ("https://weatherapi.market.xiaomi.com/wtr-v3/location/city/search"
              "?name={q}&locale=zh_cn")
ALL_URL = ("https://weatherapi.market.xiaomi.com/wtr-v3/weather/all"
           "?latitude={lat}&longitude={lon}&locationKey={key}&days=15"
           "&appKey=weather20151024&sign=zUFJoAR2ZVrDy1vF3D07&isGlobal=false&locale=zh_cn")

_TIME_RE = re.compile(r"T?(\d{1,2}):(\d{2})")
_HOUR_RE = re.compile(r"T(\d{1,2})$")
_DATE_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})[T ](\d{1,2}):(\d{2})")
_D_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")


def setup(api, log, db_path, get_city_fn):
    global S
    S = {"api": api, "log": log, "db": db_path, "city": get_city_fn}


def last_err():
    return _err[0]


def _get(url, timeout=12):
    r = _rq.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    return r.json()


def search_city(q):
    q = (q or "").strip()
    if not q:
        return []
    data = _get(SEARCH_URL.format(q=_uq(q)))
    if isinstance(data, dict):
        data = data.get("value") or []
    out = []
    for it in (data or [])[:8]:
        if not isinstance(it, dict) or not it.get("locationKey"):
            continue
        out.append({"name": it.get("name", ""), "aff": it.get("affiliation", ""),
                    "key": it["locationKey"], "lat": it.get("latitude", "0"),
                    "lon": it.get("longitude", "0")})
    return out


def _any_val(x):
    if isinstance(x, dict):
        x = x.get("value")
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _box(o):
    """取 {"value":[...]} 里的列表;若本身就是列表也直接返回。"""
    if isinstance(o, dict):
        for k in ("value", "data", "list"):
            v = o.get(k)
            if isinstance(v, list):
                return v
        return None
    return o if isinstance(o, list) else None


def _pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return None


def _hhmm_any(t, fallback=0):
    """从 '2026-12-13T12:00' / '13T12' / '12:00' / 12 中解析 HH:MM。"""
    s = str(t or "").strip()
    if s:
        m = _TIME_RE.search(s)
        if m:
            try:
                return "%02d:%s" % (int(m.group(1)), m.group(2))
            except Exception:
                pass
        m = _HOUR_RE.search(s)
        if m:
            try:
                return "%02d:00" % (int(m.group(1)) % 24)
            except Exception:
                pass
        if s.isdigit():
            return "%02d:00" % (int(s) % 24)
    return "%02d:00" % (fallback % 24)


def _to_dt(s):
    m = _DATE_RE.search(str(s or ""))
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                        int(m.group(4)), int(m.group(5)))
    except Exception:
        return None


def _date_of(x):
    s = str(x or "")
    m = _D_RE.search(s)
    if not m:
        return None
    try:
        return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except Exception:
        return None


def _wcode(x):
    if isinstance(x, dict):
        x = x.get("from", x.get("to"))
    return x


def _parse(j, lat=None, lon=None):
    from . import wxcodes as W
    cur = j.get("current") or {}
    fd = j.get("forecastDaily") or {}
    fh = j.get("forecastHourly") or {}
    base = datetime.now()

    desc, icon = W.wmo(cur.get("weather"))
    wind = cur.get("wind") if isinstance(cur.get("wind"), dict) else {}
    spd = W.num_loose(_pick(wind, "speed"))
    deg = W.num_loose(wind.get("direction"))
    gust = W.num_loose(_pick(wind, "gust"))
    hum = W.num_loose(_pick(cur, "humidity"))
    tempv = W.num_loose(_pick(cur, "temperature", "temp"))
    uvn = W.num_loose(_pick(cur, "uvIndex", "uv"))
    feels = W.num_loose(_pick(cur, "feelsLike", "apparentTemperature", "feels"))
    vis = W.num_loose(_pick(cur, "visibility", "vis", "visible"))
    clouds = W.num_loose(_pick(cur, "clouds", "cloudCover", "cloud", "cloudcover"))
    precip = W.num_loose(_pick(cur, "precipitation", "rainfall", "rain", "precip"))
    dew = W.num_loose(_pick(cur, "dewPoint", "dew"))
    if dew is None:
        dew = W.dew_point(tempv, hum)

    # 风的文字描述(仅作备用字段,界面由 main.py 自行拼装)
    wind_txt = ""
    if spd is not None:
        wind_txt = "%s %s km/h %d级" % (W.wind_dir(deg), "%.0f" % spd,
                                        W.wind_level(spd))

    now = {"temp": tempv, "text": desc, "icon": icon, "feels": feels,
           "humidity": hum, "pressure": W.num_loose(_pick(cur, "pressure")),
           "vis": vis, "clouds": clouds, "precip": precip,
           "uv": W.uv_level(uvn), "uvn": uvn,
           "deg": deg, "spd": spd, "lvl": W.wind_level(spd), "gust": gust,
           "dew": dew, "wind": wind_txt}

    # ---------- 逐日 ----------
    wv = _box(fd.get("weather")) or []
    tv = _box(fd.get("temperature")) or []
    pp = _box(fd.get("precipitationProbability")) or []
    aqv = _box(fd.get("aqi")) or []
    wk = "一二三四五六日"
    daily = []
    for i in range(min(len(wv), 15)):
        wc = wv[i]
        code = _wcode(wc)
        witem = wc if isinstance(wc, dict) else {}
        titem = tv[i] if i < len(tv) and isinstance(tv[i], dict) else {}
        d = (_date_of(witem.get("date")) or _date_of(titem.get("date"))
             or (base + timedelta(days=i)))
        delta = (d.date() - base.date()).days
        if delta == 0:
            lab = "今天"
        elif delta == 1:
            lab = "明天"
        elif delta == -1:
            lab = "昨天"
        else:
            lab = "周" + wk[d.weekday()]
        pop = W.num_loose(pp[i]) if i < len(pp) else None
        daily.append({"label": lab, "icon": W.wmo(code)[1],
                      "lo": W.num_loose(titem.get("to")),
                      "hi": W.num_loose(titem.get("from")),
                      "pop": pop})

    # ---------- 日出日落 ----------
    sun = None
    sr = _box(fd.get("sunRiseSet")) or []
    if sr and isinstance(sr[0], dict):
        rr, ss = sr[0].get("from"), sr[0].get("to")
        dtr, dts = _to_dt(rr), _to_dt(ss)
        daylen = int((dts - dtr).total_seconds() // 60) if dtr and dts else None
        sun = {"rise": _hhmm_any(rr), "set": _hhmm_any(ss), "daylen": daylen}

    # ---------- 月相 ----------
    moon = W.moon_info(base)
    mp = _box(fd.get("moonPhase")) or []
    if mp:
        nm = W.moon_from_api(mp[0])
        if nm:
            moon["name"] = nm
    mr = _box(fd.get("moonRiseSet")) or []
    if mr and isinstance(mr[0], dict):
        moon["rise"] = _hhmm_any(mr[0].get("from"))
        moon["set"] = _hhmm_any(mr[0].get("to"))
    if not moon.get("rise") and not moon.get("set"):
        ms = W.moon_rise_set(base, lat, lon)
        if ms:
            moon["rise"] = ms.get("rise") or ""
            moon["set"] = ms.get("set") or ""

    # ---------- 逐小时 ----------
    times = _box(fh.get("time")) or []
    htemps = _box(fh.get("temperature")) or []
    hw = _box(fh.get("weather")) or []
    hq = _box(fh.get("aqi")) or []
    hpop_raw = _box(fh.get("precipitationProbability")) or []

    if not times and htemps:
        times = [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00")
                 for i in range(len(htemps))]

    start = 0
    now_dt = base.replace(minute=0, second=0, microsecond=0)
    for i, t in enumerate(times):
        dt = _to_dt(t)
        if dt is not None and dt >= now_dt:
            start = i
            break

    hourly = []
    for i in range(start, min(start + 24, len(htemps))):
        t = times[i] if i < len(times) else ""
        a = W.num_loose(hq[i]) if i < len(hq) else None
        p = W.num_loose(hpop_raw[i]) if i < len(hpop_raw) else None
        hourly.append({"t": _hhmm_any(t, i),
                       "icon": W.wmo(_wcode(hw[i]) if i < len(hw) else 0)[1],
                       "temp": W.num_loose(htemps[i]) if i < len(htemps) else None,
                       "aqi": int(a) if a is not None else None,
                       "pop": int(p) if p is not None else None})

    # ---------- 空气质量 ----------
    a = W.num_loose(hq[0]) if hq else (W.num_loose(aqv[0]) if aqv else None)
    aqiobj = None
    if a is not None:
        lv, col = W.aqi_level(a)
        aqiobj = {"v": int(a), "lv": lv, "col": col}
    aqd = j.get("aqi")
    if isinstance(aqd, dict):
        if aqiobj is None:
            av = W.num_loose(_pick(aqd, "aqi", "value"))
            if av is not None:
                lv, col = W.aqi_level(av)
                aqiobj = {"v": int(av), "lv": lv, "col": col}
        if aqiobj:
            for k in ("pm25", "pm10", "so2", "no2", "o3", "co"):
                val = W.num_loose(_pick(aqd, k))
                if val is not None:
                    aqiobj[k] = int(val)
            aqiobj["primary"] = str(_pick(aqd, "primary", "primaryPollutant") or "")

    # ---------- 预警 ----------
    alerts = []
    try:
        for al in (j.get("alerts") or []):
            if not isinstance(al, dict):
                continue
            t = al.get("title") or al.get("name") or ""
            d = al.get("desc") or al.get("description") or al.get("detail") or ""
            if t:
                alerts.append({"title": str(t), "desc": str(d)[:160]})
    except Exception:
        alerts = []

    return {"now": now, "hourly": hourly, "daily": daily, "aqi": aqiobj,
            "sun": sun, "moon": moon, "alerts": alerts}


def _cache_put(kind, data):
    S["api"].dbq(S["db"], "INSERT INTO cache(kind,data,ts) VALUES(?,?,?)",
                 (kind, data, time.time()))
    S["api"].dbq(S["db"], "DELETE FROM cache WHERE kind=? AND id NOT IN "
                 "(SELECT id FROM cache WHERE kind=? ORDER BY id DESC LIMIT 2)",
                 (kind, kind))


def cache_get():
    rows = S["api"].dbq(S["db"], "SELECT data,ts FROM cache WHERE kind=? "
                        "ORDER BY id DESC LIMIT 1", ("wx",))
    if not rows:
        return None, 0
    try:
        return json.loads(rows[0][0]), rows[0][1]
    except Exception:
        return None, 0


def fetch(force=False):
    global _last_fetch
    with _fetch_lock:
        if not force and time.time() - _last_fetch < 600:
            return True, ""
        city = S["city"]()
        if not city:
            return False, "未选择城市"
        try:
            j = _get(ALL_URL.format(lat=city.get("lat", "0"),
                                    lon=city.get("lon", "0"),
                                    key=_uq(city["key"])))
            wx = _parse(j, city.get("lat"), city.get("lon"))
            _cache_put("wx", json.dumps(wx, ensure_ascii=False))
            _last_fetch = time.time()
            _err[0] = ""
            S["log"].info("天气拉取成功:%s", city.get("name"))
            return True, ""
        except Exception as e:
            _err[0] = "%s: %s" % (type(e).__name__, str(e)[:150])
            S["log"].warning("天气拉取失败:%s", _err[0])
            return False, _err[0]
