# -*- coding: utf-8 -*-
"""小米天气代码→中文/图标 key;AQI/UV 分级;月相/月升月落/露点/风寒等计算。"""
import math
import re
from datetime import datetime as _dtm, timedelta as _td

WMO = {0: ("晴", "sunny"), 1: ("多云", "partly"), 2: ("阴", "overcast"),
       3: ("阵雨", "shower"), 4: ("雷阵雨", "thunder"),
       5: ("雷阵雨伴有冰雹", "hail"), 6: ("小雨", "lightrain"),
       7: ("中雨", "rain"), 8: ("大雨", "heavyrain"),
       9: ("暴雨", "heavyrain"), 10: ("大暴雨", "heavyrain"),
       11: ("特大暴雨", "heavyrain"), 12: ("阵雪", "snow"),
       13: ("小雪", "snow"), 14: ("中雪", "snow"), 15: ("大雪", "snow"),
       16: ("暴雪", "snow"), 17: ("雾", "fog"), 18: ("冻雨", "sleet"),
       19: ("沙尘暴", "dust"), 20: ("小到中雨", "lightrain"),
       21: ("中到大雨", "rain"), 22: ("大到暴雨", "heavyrain"),
       23: ("暴雨到大暴雨", "heavyrain"),
       24: ("大暴雨到特大暴雨", "heavyrain"),
       25: ("小到中雪", "snow"), 26: ("中到大雪", "snow"),
       27: ("大到暴雪", "snow"), 28: ("浮尘", "dust"),
       29: ("扬沙", "dust"), 30: ("沙尘暴", "dust"),
       31: ("强沙尘暴", "dust"), 32: ("浓雾", "fog"),
       33: ("冻雨", "sleet"), 34: ("雪", "snow"),
       35: ("雨夹雪", "sleet"), 36: ("阵雪", "snow"),
       37: ("冻雨", "sleet"), 38: ("沙尘", "dust"),
       39: ("大雾", "fog"), 40: ("霾", "haze"),
       41: ("中到重度霾", "haze"), 42: ("重度霾", "haze"),
       43: ("重到严重霾", "haze"), 44: ("强浓雾", "fog"),
       45: ("浓雾", "fog"), 46: ("大雾", "fog"),
       47: ("轻雾", "fog"), 48: ("雾", "fog")}
WMO_KEYS = set(v[1] for v in WMO.values()) | {"cloudy", "sleet"}
# 旧缓存兼容:历史数据里存的是 emoji
EMOJI2KEY = {"☀": "sunny", "⛅": "partly", "☁": "overcast", "🌦": "shower",
             "⛈": "thunder", "🌧": "rain", "🌨": "snow", "🌫": "fog",
             "❄": "snow", "🌡": "cloudy", "🌝": "full", "🌑": "new"}


def wmo(c):
    try:
        c = int(c)
    except (TypeError, ValueError):
        c = -1
    return WMO.get(c, ("—", "cloudy"))


def icon_key(v):
    """把任意图标值(新 key / 旧 emoji / 空)归一化为图标 key。"""
    s = str(v or "").strip().replace("\ufe0f", "").strip()
    if not s:
        return "cloudy"
    if s in WMO_KEYS:
        return s
    if s in EMOJI2KEY:
        return EMOJI2KEY[s]
    return "cloudy"


def num_loose(v):
    """从 16 / '16km' / '16.09' / {'value':'16'} 中提取数值。"""
    if isinstance(v, dict):
        v = v.get("value")
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    try:
        return float(m.group())
    except Exception:
        return None


def wind_level(kmh):
    v = kmh or 0
    for i, b in enumerate([1, 5, 11, 19, 28, 38, 49, 61, 74, 88, 102, 117]):
        if v < b:
            return i
    return 12


def wind_dir(deg):
    if deg is None:
        return ""
    names = ["北", "东北偏北", "东北", "东北偏东", "东", "东南偏东", "东南", "东南偏南",
             "南", "西南偏南", "西南", "西南偏西", "西", "西北偏西", "西北", "西北偏北"]
    try:
        return names[int((float(deg) % 360) / 22.5) % 16]
    except Exception:
        return ""


def aqi_level(v):
    v = v or 0
    if v <= 50:
        return ("优", "#43a047")
    if v <= 100:
        return ("良", "#f9a825")
    if v <= 150:
        return ("轻度污染", "#fb8c00")
    if v <= 200:
        return ("中度污染", "#e53935")
    if v <= 300:
        return ("重度污染", "#8e24aa")
    return ("严重污染", "#6a1b9a")


def uv_level(v):
    v = v or 0
    if v < 3:
        return "低"
    if v < 6:
        return "中等"
    if v < 8:
        return "高"
    if v < 11:
        return "很高"
    return "极高"


# ---------- 月相 ----------
SYNODIC = 29.53058867  # 朔望月长度(天)
_REF_NEW = 947182440.0  # 参考新月时刻:2000-01-06 18:14 UTC
MOON_PHASES = ["新月", "娥眉月", "上弦月", "盈凸月", "满月", "亏凸月", "下弦月", "残月"]
MOON_API_NAMES = {
    "new": "新月", "new moon": "新月", "newmoon": "新月",
    "waxingcrescent": "娥眉月", "waxing_crescent": "娥眉月",
    "firstquarter": "上弦月", "first_quarter": "上弦月",
    "waxinggibbous": "盈凸月", "waxing_gibbous": "盈凸月",
    "full": "满月", "fullmoon": "满月", "full_moon": "满月",
    "waninggibbous": "亏凸月", "waning_gibbous": "亏凸月",
    "thirdquarter": "下弦月", "third_quarter": "下弦月",
    "lastquarter": "下弦月",
    "waningcrescent": "残月", "waning_crescent": "残月"}


def moon_info(dt):
    """按月龄计算月相:返回 名称/月龄/月照比例/盈亏方向。"""
    try:
        ts = dt.timestamp()
    except Exception:
        import time as _t
        ts = _t.mktime(dt.timetuple())
    age = ((ts - _REF_NEW) / 86400.0) % SYNODIC
    idx = int(round(age / SYNODIC * 8)) % 8
    illum = (1 - math.cos(2 * math.pi * age / SYNODIC)) / 2.0
    return {"name": MOON_PHASES[idx], "age": age, "illum": illum,
            "waxing": age < SYNODIC / 2.0}


def moon_from_api(v):
    """接口月相字段(数字 0-7 或英文名)→中文名;失败返回 None。"""
    if isinstance(v, dict):
        v = v.get("value")
    s = str(v).strip() if v is not None else ""
    try:
        i = int(float(s))
        if 0 <= i <= 7:
            return MOON_PHASES[i]
    except Exception:
        pass
    return MOON_API_NAMES.get(s) or MOON_API_NAMES.get(s.lower())


# ---------- 月升月落(Meeus 简化算法,本地计算) ----------
def _jd(dt):
    y, m = dt.year, dt.month
    d = dt.day + (dt.hour + dt.minute / 60.0 + dt.second / 3600.0) / 24.0
    if m <= 2:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + a // 4
    return int(365.25 * (y + 4716)) + int(30.6001 * (m + 1)) + d + b - 1524.5


def _moon_radec(jd):
    T = (jd - 2451545.0) / 36525.0
    r, s = math.radians, math.sin
    Lp = 218.3164477 + 481267.88123421*T - 0.0015786*T*T + T**3/538841.0 - T**4/65194000.0
    D = 297.8501921 + 445267.1114034*T - 0.0018819*T*T + T**3/545868.0 - T**4/113065000.0
    M = 357.5291092 + 35999.0502909*T - 0.0001536*T*T + T**3/24490000.0
    Mp = 134.9633964 + 477198.8675055*T + 0.0087414*T*T + T**3/69699.0 - T**4/14712000.0
    F = 93.2720950 + 483202.0175233*T - 0.0036539*T*T - T**3/3526000.0 + T**4/863310000.0
    lon = (Lp + 6.288774*s(r(Mp)) + 1.274027*s(r(2*D - Mp)) + 0.658314*s(r(2*D))
           + 0.213618*s(r(2*Mp)) - 0.185116*s(r(M)) + 0.114332*s(r(2*F))
           + 0.058793*s(r(2*D - 2*Mp)) + 0.057066*s(r(2*D - M - Mp))
           + 0.053322*s(r(2*D + Mp)) + 0.045758*s(r(2*D - M))
           - 0.040923*s(r(M - Mp)) - 0.034720*s(r(D)) - 0.030383*s(r(M + Mp))
           + 0.015327*s(r(2*D - 2*F)) - 0.012528*s(r(Mp + 2*F))
           + 0.010980*s(r(Mp - 2*F)))
    lat = (5.128122*s(r(F)) + 0.280602*s(r(Mp + F)) + 0.277693*s(r(Mp - F))
           + 0.173237*s(r(2*D - F)) + 0.055413*s(r(2*D - Mp + F))
           + 0.046271*s(r(2*D - Mp - F)) + 0.032573*s(r(2*D + F))
           + 0.017198*s(r(2*Mp + F)))
    eps = 23.4392911 - 0.0130042*T
    lam, bet, e = r(lon % 360.0), r(lat), r(eps)
    ra = math.degrees(math.atan2(s(lam)*math.cos(e) - math.tan(bet)*s(e),
                                math.cos(lam))) % 360.0
    dec = math.degrees(math.asin(max(-1.0, min(1.0, s(bet)*math.cos(e)
                                               + math.cos(bet)*s(e)*s(lam)))))
    return ra, dec


def _moon_alt(jd, lat, lon):
    ra, dec = _moon_radec(jd)
    gmst = (280.46061837 + 360.98564736629 * (jd - 2451545.0)) % 360.0
    H = math.radians((gmst + lon) % 360.0 - ra)
    phi, dec_r = math.radians(lat), math.radians(dec)
    return math.degrees(math.asin(max(-1.0, min(1.0, math.sin(phi)*math.sin(dec_r)
                                                + math.cos(phi)*math.cos(dec_r)*math.cos(H)))))


def local_off_min():
    """本机时区偏移(分钟):astimezone 取不到时退回 now−utcnow。"""
    try:
        off = _dtm.now(_dtm.timezone.utc).astimezone().utcoffset()
        if off is not None:
            return int(off.total_seconds() // 60)
    except Exception:
        pass
    try:
        return int(round((_dtm.now() - _dtm.utcnow()).total_seconds() / 60.0))
    except Exception:
        return 0


def moon_rise_set(day_local, lat, lon):
    """计算某地某日月升月落(本地时间);经纬度无效时返回 {}。"""
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return {}
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        return {}
    if abs(lat) < 0.01 and abs(lon) < 0.01:
        return {}
    off = _td(minutes=local_off_min())
    start = _dtm(day_local.year, day_local.month, day_local.day) - off
    h0, step = 0.125, 6
    prev_alt = None
    rise = sett = None
    for k in range(int(24 * 60 / step) + 1):
        alt = _moon_alt(_jd(start + _td(minutes=k * step)), lat, lon)
        if prev_alt is not None:
            if rise is None and prev_alt < h0 <= alt:
                f = (h0 - prev_alt) / (alt - prev_alt) if alt != prev_alt else 0.0
                rise = start + _td(minutes=(k - 1) * step + step * f)
            if sett is None and prev_alt > h0 >= alt:
                f = (prev_alt - h0) / (prev_alt - alt) if alt != prev_alt else 0.0
                sett = start + _td(minutes=(k - 1) * step + step * f)
        prev_alt = alt

    def fmt(d):
        return (d + off).strftime("%H:%M") if d else ""
    return {"rise": fmt(rise), "set": fmt(sett)}


# ---------- 露点 / 风寒 / 热指数 ----------
def dew_point(t, rh):
    try:
        t, rh = float(t), float(rh)
    except Exception:
        return None
    if rh <= 0 or rh > 100:
        return None
    a, b = 17.62, 243.12
    g = math.log(rh / 100.0) + a * t / (b + t)
    return b * g / (a - g)


def wind_chill(t, kmh):
    try:
        t, v = float(t), float(kmh)
    except Exception:
        return None
    if t > 10.0 or v < 4.8:
        return None
    v = min(v, 120.0)
    return 13.12 + 0.6215*t - 11.37*(v ** 0.16) + 0.3965*t*(v ** 0.16)


def heat_index(t, rh):
    try:
        t, rh = float(t), float(rh)
    except Exception:
        return None
    if t < 27.0:
        return None
    return (-8.784695 + 1.61139411*t + 2.33854883*rh - 0.14611605*t*rh
            - 0.012308094*t*t - 0.016424828*rh*rh + 0.002211732*t*t*rh
            + 0.00072546*t*rh*rh - 0.000003582*t*t*rh*rh)


# ---------- 描述文案 ----------
def uv_desc(v):
    try:
        v = float(v or 0)
    except Exception:
        v = 0
    if v < 3:
        return ("低", "紫外线较弱，无需特别防护")
    if v < 6:
        return ("中等", "建议涂抹防晒霜，戴遮阳帽")
    if v < 8:
        return ("高", "注意遮阳，减少正午户外活动")
    if v < 11:
        return ("很高", "务必防晒，正午避免外出")
    return ("极高", "避免正午户外活动，长时间日晒有害")


def vis_desc(v):
    try:
        v = float(v)
    except Exception:
        return ""
    if v >= 20:
        return "能见度极佳，视野通透"
    if v >= 10:
        return "能见度良好"
    if v >= 4:
        return "能见度一般，出行注意安全"
    if v >= 1:
        return "能见度较差，谨慎驾驶"
    return "能见度很差，请谨慎出行"


def pres_desc(v):
    try:
        v = float(v)
    except Exception:
        return ""
    if v >= 1020:
        return "高气压，天气趋于稳定"
    if v >= 1000:
        return "气压处于正常范围"
    return "低气压，天气多变"


def cloud_desc(v):
    try:
        v = float(v)
    except Exception:
        return ""
    if v <= 10:
        return "晴朗，云量很少"
    if v <= 40:
        return "少云，阳光充足"
    if v <= 70:
        return "多云，云层较多"
    if v <= 90:
        return "云层很厚"
    return "阴天，天空被云覆盖"


def rain_desc(v):
    try:
        v = float(v)
    except Exception:
        return ""
    if v <= 0.01:
        return "当前无降水"
    if v < 2.5:
        return "小雨"
    if v < 8:
        return "中雨"
    if v < 16:
        return "大雨"
    return "暴雨"


def aqi_desc(v):
    lv, col = aqi_level(v)
    try:
        vv = float(v or 0)
    except Exception:
        vv = 0
    if vv <= 50:
        d = "空气质量令人满意，适合户外活动"
    elif vv <= 100:
        d = "空气质量可接受，极少数敏感人群应减少户外活动"
    elif vv <= 150:
        d = "敏感人群应减少长时间高强度户外活动"
    elif vv <= 200:
        d = "建议减少户外活动，外出佩戴口罩"
    elif vv <= 300:
        d = "健康人群也应减少户外活动，老人儿童尽量留在室内"
    else:
        d = "避免户外活动，关闭门窗"
    return lv, col, d


def aqi_pos(v):
    try:
        v = float(v or 0)
    except Exception:
        v = 0
    return min(100.0, max(2.0, v / 500.0 * 100.0))


def uv_pos(v):
    try:
        v = float(v or 0)
    except Exception:
        v = 0
    return min(100.0, max(2.0, v / 11.0 * 100.0))
