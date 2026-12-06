# -*- coding: utf-8 -*-
"""小米天气数据源(MIUI 同源,免 Key)。
搜索:wtr-v3/location/city/search?name=
数据:wtr-v3/weather/all?latitude&longitude&locationKey&days=15&appKey=weather20151024
      &sign=zUFJoAR2ZVrDy1vF3D07&isGlobal=false&locale=zh_cn
注意:返回字段值可能是裸数字,也可能是 {"value":x} 包装,统一经 _any_val 取值。"""
import json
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


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _any_val(x):
    """裸数字或 {"value":x} 两种形态统一取值。"""
    if isinstance(x, dict):
        return _num(x.get("value"))
    return _num(x)


def _box(o):
    return o.get("value") if isinstance(o, dict) else None


def _f(v, nd=0):
    if v is None:
        return "-"
    try:
        return ("%." + str(nd) + "f") % float(v)
    except Exception:
        return "-"


def _parse(j):
    from . import wxcodes as W
    cur = j.get("current") or {}
    fd = j.get("forecastDaily") or {}
    fh = j.get("forecastHourly") or {}
    base = datetime.now()

    def _val(o):
        return _any_val(o)

    desc, icon = W.wmo(cur.get("weather"))
    wind = cur.get("wind") or {}
    spd = _any_val((wind.get("speed") or {}).get("value")
                   if isinstance(wind.get("speed"), dict) else wind.get("speed"))
    dird = wind.get("direction")
    deg = _any_val(dird.get("value") if isinstance(dird, dict) else dird)
    now = {"temp": _val(cur.get("temperature")), "text": desc, "icon": icon,
           "feels": _val(cur.get("feelsLike")), "humidity": _val(cur.get("humidity")),
           "pressure": _val(cur.get("pressure")), "vis": _val(cur.get("visibility")),
           "uv": W.uv_level(_any_val(cur.get("uvIndex"))),
           "wind": ("%s %skm/h %d级" % (W.wind_dir(deg), _f(spd), W.wind_level(spd))
                    if spd is not None else "")}
    wv = _box(fd.get("weather")) or []
    tv = _box(fd.get("temperature")) or []
    pp = _box(fd.get("precipitationProbability")) or []
    sr = _box(fd.get("sunRiseSet")) or []
    aqv = _box(fd.get("aqi")) or []
    wk = "一二三四五六日"
    daily = []
    for i in range(min(len(wv), 15)):
        d = base + timedelta(days=i)
        lab = "今天" if i == 0 else ("明天" if i == 1 else "周" + wk[d.weekday()])
        witem = wv[i] if isinstance(wv[i], dict) else {"from": wv[i], "to": wv[i]}
        titem = tv[i] if i < len(tv) and isinstance(tv[i], dict) else {}
        pop = _any_val(pp[i]) if i < len(pp) else None
        daily.append({"label": lab, "icon": W.wmo(witem.get("from"))[1],
                      "lo": _any_val(titem.get("to")), "hi": _any_val(titem.get("from")),
                      "pop": pop})
    sun = None
    if sr and isinstance(sr[0], dict):
        def _hhmm(iso):
            try:
                return str(iso).split("T")[-1][:5]
            except Exception:
                return ""
        sun = {"rise": _hhmm(sr[0].get("from")), "set": _hhmm(sr[0].get("to"))}
    times = _box(fh.get("time")) or []
    htemps = _box(fh.get("temperature")) or []
    hw = _box(fh.get("weather")) or []
    hq = _box(fh.get("aqi")) or []
    if not times and htemps:
        times = [(base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:00")
                 for i in range(len(htemps))]
    hourly = []
    start = 0
    nowkey = base.strftime("%Y-%m-%dT%H:00")
    for i, t in enumerate(times):
        if str(t).startswith(nowkey):
            start = i
            break
    for i in range(start, min(start + 24, len(htemps))):
        t = str(times[i]) if i < len(times) else ""
        hh = t[-8:-3] if len(t) >= 8 else "%02d:00" % i
        a = _any_val(hq[i]) if i < len(hq) else None
        hourly.append({"t": hh, "icon": W.wmo(hw[i] if i < len(hw) else 0)[1],
                       "temp": _any_val(htemps[i]) if i < len(htemps) else None,
                       "aqi": int(a) if a is not None else None})
    a = _any_val(hq[0]) if hq else (_any_val(aqv[0]) if aqv else None)
    aqiobj = None
    if a is not None:
        lv, col = W.aqi_level(a)
        aqiobj = {"v": int(a), "lv": lv, "col": col}
    return {"now": now, "hourly": hourly, "daily": daily, "aqi": aqiobj, "sun": sun}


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
            j = _get(ALL_URL.format(lat=city.get("lat", "0"), lon=city.get("lon", "0"),
                                    key=_uq(city["key"])))
            wx = _parse(j)
            _cache_put("wx", json.dumps(wx, ensure_ascii=False))
            _last_fetch = time.time()
            _err[0] = ""
            S["log"].info("天气拉取成功:%s", city.get("name"))
            return True, ""
        except Exception as e:
            _err[0] = "%s: %s" % (type(e).__name__, str(e)[:150])
            S["log"].warning("天气拉取失败:%s", _err[0])
            return False, _err[0]
