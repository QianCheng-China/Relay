# -*- coding: utf-8 -*-
import math
import os
import re
import threading
import time
from datetime import datetime
from html import escape as esc

from flask import Blueprint, request

from . import source_xiaomi as src
from . import wxcodes as W

M = None
log = None
WEATHER_DB = None
bp = Blueprint("weather", __name__)


def init(m, ast=None):
    global M, log, WEATHER_DB
    M = m
    WEATHER_DB = os.path.join(m.DATA_DIR, "weather.db")
    log = m._mklog("relay.weather", WEATHER_DB.replace("weather.db", "weather.log"))
    M.dbq(WEATHER_DB, """CREATE TABLE IF NOT EXISTS city(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT, lockey TEXT, lat TEXT, lon TEXT, picked INTEGER DEFAULT 0)""")
    M.dbq(WEATHER_DB, """CREATE TABLE IF NOT EXISTS cache(
        id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, data TEXT, ts REAL)""")
    M.whitelist_add("weatherapi.market.xiaomi.com")
    src.setup(M, log, WEATHER_DB, picked_city)


def picked_city():
    rows = M.dbq(WEATHER_DB, "SELECT name,lockey,lat,lon FROM city WHERE picked=1 LIMIT 1")
    if not rows:
        return None
    return {"name": rows[0][0], "key": rows[0][1], "lat": rows[0][2], "lon": rows[0][3]}


# ================= 配色 =================
C_SUN = "#FFD60A"
C_CLOUD = "rgba(255,255,255,.95)"
C_CLOUD2 = "rgba(255,255,255,.52)"
C_RAIN = "#5AC8FA"
C_SNOW = "#BFE9FF"
C_BOLT = "#FFD60A"
C_FOG = "rgba(255,255,255,.62)"
C_MOON = "#FFF3C4"
GRAD_AQI = "linear-gradient(90deg,#4cd964,#ffcc00,#ff9500,#ff3b30,#af52de)"


# ================= SVG 构件 =================
def _cloud(fill, dx=0.0, dy=0.0, s=1.0):
    return ("<g transform='translate(%.2f %.2f) scale(%.2f)' fill='%s'>"
            "<circle cx='9.0' cy='13.2' r='3.5'/>"
            "<circle cx='14.2' cy='12.0' r='4.3'/>"
            "<rect x='6.6' y='13.4' width='12.6' height='4.4' rx='2.2'/>"
            "</g>" % (dx, dy, s, fill))


def _sun(r=4.2, cx=12.0, cy=12.0, color=C_SUN, ray=2.0):
    out = ["<circle cx='%.2f' cy='%.2f' r='%.2f' fill='%s'/>" % (cx, cy, r, color)]
    for k in range(8):
        a = math.pi * 2 * k / 8.0
        x1, y1 = cx + math.cos(a) * (r + 1.8), cy + math.sin(a) * (r + 1.8)
        x2, y2 = cx + math.cos(a) * (r + 1.8 + ray), cy + math.sin(a) * (r + 1.8 + ray)
        out.append("<line x1='%.2f' y1='%.2f' x2='%.2f' y2='%.2f' stroke='%s' "
                   "stroke-width='1.6' stroke-linecap='round'/>"
                   % (x1, y1, x2, y2, color))
    return "".join(out)


def _drops(xs, y=18.0, color=C_RAIN, w=1.7):
    return "".join("<line x1='%.2f' y1='%.2f' x2='%.2f' y2='%.2f' stroke='%s' "
                   "stroke-width='%.1f' stroke-linecap='round'/>"
                   % (x, y, x - 1.5, y + 3.2, color, w) for x in xs)


def _flakes(pts, r=1.6, color=C_SNOW):
    out = []
    for (x, y) in pts:
        for a in (0, 60, 120):
            rad = math.radians(a)
            dx, dy = math.cos(rad) * r, math.sin(rad) * r
            out.append("<line x1='%.2f' y1='%.2f' x2='%.2f' y2='%.2f' stroke='%s' "
                       "stroke-width='1.1' stroke-linecap='round'/>"
                       % (x - dx, y - dy, x + dx, y + dy, color))
    return "".join(out)


def _foglines(y0=12.0, color=C_FOG):
    return "".join("<line x1='%.1f' y1='%.1f' x2='%.1f' y2='%.1f' stroke='%s' "
                   "stroke-width='1.8' stroke-linecap='round' opacity='%.2f'/>"
                   % (4.6, y0 + i * 2.6, 19.4 - (i % 2) * 3.0, y0 + i * 2.6,
                      color, 0.95 - i * 0.14) for i in range(4))


BOLT = ("<path d='M13.1 14.2l-3.6 6.0h2.7l-1.2 3.6 4.8-6.4h-2.7l1.7-3.2z' fill='%s'/>" % C_BOLT)

WXI = {
    "sunny": _sun(4.4),
    "partly": _sun(3.1, 16.4, 7.4) + _cloud(C_CLOUD, 0, 0, 1.0),
    "cloudy": _cloud(C_CLOUD2, 2.4, -2.2, 0.86) + _cloud(C_CLOUD),
    "overcast": _cloud(C_CLOUD2, 1.6, -2.6, 0.92) + _cloud("rgba(255,255,255,.78)"),
    "shower": _cloud(C_CLOUD) + _drops([10.0, 14.4]),
    "lightrain": _cloud(C_CLOUD) + _drops([9.6, 14.8], w=1.5),
    "rain": _cloud(C_CLOUD) + _drops([8.8, 12.4, 16.0]),
    "heavyrain": _cloud(C_CLOUD) + _drops([7.6, 11.2, 14.8, 18.4], w=2.0),
    "thunder": _cloud(C_CLOUD) + _drops([9.4]) + BOLT,
    "hail": _cloud(C_CLOUD) + _flakes([(9.6, 19.2), (14.8, 19.2)], 1.1),
    "snow": _cloud(C_CLOUD) + _flakes([(9.2, 18.4), (13.6, 20.0), (17.6, 18.0)]),
    "sleet": _cloud(C_CLOUD) + _drops([9.6]) + _flakes([(14.6, 18.8), (18.2, 17.6)], 1.3),
    "fog": _foglines(11.0),
    "haze": _sun(3.6, 12.0, 9.0, "rgba(255,214,10,.55)") + _foglines(14.0),
    "dust": _sun(3.4, 12.0, 8.6, "rgba(255,214,10,.45)") + _foglines(13.4, "#E0C9A6"),
}

GLYPHS = {
    "clock": "<circle cx='12' cy='12' r='8.2'/><path d='M12 7.4v4.9l3.3 2.0'/>",
    "calendar": "<rect x='4.2' y='6.2' width='15.6' height='13.4' rx='2.6'/>"
                "<path d='M8.4 3.9v4.2M15.6 3.9v4.2M4.2 10.6h15.6'/>",
    "wind": "<path d='M3.6 9.4h8.8a2.5 2.5 0 1 0-2.5-2.5'/>"
            "<path d='M3.6 13.7h13.2a2.5 2.5 0 1 1-2.5 2.5'/>"
            "<path d='M3.6 18h6.2'/>",
    "drop": "<path d='M12 4.0c3.2 3.7 5.1 6.5 5.1 9.1a5.1 5.1 0 0 1-10.2 0c0-2.6 1.9-5.4 5.1-9.1z'/>",
    "eye": "<path d='M2.9 12s3.4-6.1 9.1-6.1S21.1 12 21.1 12s-3.4 6.1-9.1 6.1S2.9 12 2.9 12z'/>"
           "<circle cx='12' cy='12' r='2.5'/>",
    "gauge": "<path d='M4.8 17.2a8.3 8.3 0 1 1 14.4 0'/><path d='M12 13.1l3.9-3.3'/>"
             "<circle cx='12' cy='13.3' r='1.3'/>",
    "thermo": "<path d='M10.2 13.4V5.9a1.8 1.8 0 1 1 3.6 0v7.5a4.1 4.1 0 1 1-3.6 0z'/>"
              "<path d='M12 10.4v6.4'/>",
    "sun": "<circle cx='12' cy='12' r='3.7'/>"
           "<path d='M12 2.9v2.1M12 19v2.1M2.9 12h2.1M19 12h2.1"
           "M5.6 5.6l1.5 1.5M16.9 16.9l1.5 1.5M18.4 5.6l-1.5 1.5M7.1 16.9l-1.5 1.5'/>",
    "air": "<path d='M3.8 9.6h9.8a2.4 2.4 0 1 0-2.4-2.4'/>"
           "<path d='M3.8 14.4h12.6'/><path d='M3.8 18.6h7.4'/>",
    "sunrise": "<path d='M4.2 18.6h15.6'/><path d='M8.0 18.6a4.0 4.0 0 0 1 8.0 0'/>"
               "<path d='M12 4.4v4.0M9.4 6.8L12 4.4l2.6 2.4'/>",
    "moon": "<path d='M15.8 4.6a8.4 8.4 0 1 0 4.1 12.7A6.9 6.9 0 0 1 15.8 4.6z'/>",
    "umbrella": "<path d='M12 4.2c4.6 0 8.0 3.2 8.4 7.3H3.6C4 7.4 7.4 4.2 12 4.2z'/>"
                "<path d='M12 11.5v6.3a2.0 2.0 0 0 0 4.0 0'/>",
    "cloud": "<path d='M7.2 18.4a4.2 4.2 0 0 1-.4-8.4 5.6 5.6 0 0 1 10.8 1.2 "
             "3.7 3.7 0 0 1-.8 7.2z'/>",
    "alert": "<path d='M12 4.3l8.6 14.7H3.4L12 4.3z'/><path d='M12 9.5v4.1'/>"
             "<circle cx='12' cy='16.5' r='.9' fill='currentColor' stroke='none'/>",
    "refresh": "<path d='M19.4 12a7.4 7.4 0 1 1-2.2-5.2'/>"
               "<path d='M19.8 4.6v4.4h-4.4'/>",
}


def glyph(name, size=13, op=0.72):
    return ("<svg viewBox='0 0 24 24' width='%d' height='%d' fill='none' "
            "stroke='currentColor' stroke-width='1.6' stroke-linecap='round' "
            "stroke-linejoin='round' opacity='%.2f' style='vertical-align:-2px'>%s</svg>"
            % (size, size, op, GLYPHS.get(name, "")))


def wicon(v, size=22):
    return ("<svg viewBox='0 0 24 24' width='%d' height='%d' aria-hidden='true' "
            "style='display:block;margin:0 auto;flex:0 0 auto'>%s</svg>"
            % (size, size, WXI.get(W.icon_key(v), WXI["cloudy"])))


def moon_svg(m, size=84):
    """按月照比例绘制真实月相(明暗交界为椭圆弧)。"""
    try:
        f = max(0.0, min(1.0, float(m.get("illum") or 0.0)))
    except Exception:
        f = 0.5
    waxing = bool(m.get("waxing", True))
    r, cx, cy = 9.0, 12.0, 12.0
    a = r * abs(1.0 - 2.0 * f)
    dark = "<circle cx='%.1f' cy='%.1f' r='%.1f' fill='rgba(255,255,255,.14)'/>" % (cx, cy, r)
    if f >= 0.995:
        lit = "<circle cx='%.1f' cy='%.1f' r='%.1f' fill='%s'/>" % (cx, cy, r, C_MOON)
    elif f <= 0.005:
        lit = ""
    else:
        if waxing:
            sweep2 = 0 if f <= 0.5 else 1
            d = ("M%.2f %.2f A%.2f %.2f 0 0 1 %.2f %.2f "
                 "A%.2f %.2f 0 0 %d %.2f %.2f Z"
                 % (cx, cy - r, r, r, cx, cy + r, a, r, sweep2, cx, cy - r))
        else:
            sweep2 = 1 if f <= 0.5 else 0
            d = ("M%.2f %.2f A%.2f %.2f 0 0 0 %.2f %.2f "
                 "A%.2f %.2f 0 0 %d %.2f %.2f Z"
                 % (cx, cy - r, r, r, cx, cy + r, a, r, sweep2, cx, cy - r))
        lit = "<path d='%s' fill='%s'/>" % (d, C_MOON)
    return ("<svg viewBox='0 0 24 24' width='%d' height='%d' aria-hidden='true' "
            "style='display:block;margin:0 auto'>"
            "<circle cx='%.1f' cy='%.1f' r='%.1f' fill='rgba(255,243,196,.06)'/>"
            "%s%s</svg>" % (size, size, cx, cy, r + 2.2, dark, lit))


def _title(icon, text):
    return ("<div class='wxtitle'>%s<span>%s</span></div>"
            % (glyph(icon, 13, 0.68), esc(text)))


def _pct(v, nd=0):
    """数值 → '63%'。单独调用,避免在含 CSS 的 % 格式串里手写 %%。"""
    try:
        return ("%." + str(nd) + "f") % float(v) + "%"
    except Exception:
        return "0%"


def _hlabel(t, i=0):
    """小时标签兜底清洗:兼容 '12:00' / '13T12' / '12' / 空。"""
    s = str(t or "").strip()
    if not s:
        return "%02d:00" % (i % 24)
    if "T" in s:
        s = s.split("T")[-1]
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if m:
        try:
            return "%02d:%s" % (int(m.group(1)), m.group(2))
        except Exception:
            pass
    if s.isdigit():
        return "%02d:00" % (int(s) % 24)
    return s


WX_STYLE = ("<style>"
            ".wxwrap{background:linear-gradient(175deg,#2b5aa8 0%,#1b3f7f 45%,#0d2347 100%);"
            "border-radius:18px;padding:16px 14px;color:#fff;margin:10px 0;"
            "font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif}"
            ".wxhero{text-align:center;padding:4px 0 14px}"
            ".wxhero .city{font-size:24px;font-weight:500;letter-spacing:.5px}"
            ".wxhero .bigicon{display:flex;justify-content:center;line-height:0;margin:6px 0 2px}"
            ".wxhero .big{font-size:82px;font-weight:200;line-height:1.02;margin:2px 0}"
            ".wxhero .cond{font-size:15px;opacity:.94;letter-spacing:.3px}"
            ".wxhero .hilo{font-size:14px;opacity:.82;margin-top:3px}"
            ".wxhero .upd{font-size:11px;opacity:.5;margin-top:7px}"
            ".wxcard{background:rgba(255,255,255,.13);border-radius:16px;padding:12px 14px;"
            "margin:10px 0;backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);"
            "box-shadow:0 1px 3px rgba(0,0,0,.10)}"
            ".wxtitle{display:flex;align-items:center;gap:6px;font-size:11px;"
            "color:rgba(255,255,255,.62);letter-spacing:.6px;margin-bottom:7px}"
            ".wxtitle svg{flex:0 0 auto}"
            ".wxval{font-size:23px;font-weight:500;line-height:1.25}"
            ".wxsub{font-size:12px;color:rgba(255,255,255,.76);line-height:1.6;margin-top:3px}"
            ".wxgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));"
            "gap:10px;margin:10px 0}"
            ".wxgrid .wxcard{margin:0}"
            ".wxwide{grid-column:1/-1}"
            ".hrow{display:flex;overflow-x:auto;gap:15px;padding:2px 0;"
            "-webkit-overflow-scrolling:touch}"
            ".hrow::-webkit-scrollbar{display:none}"
            ".hcell{flex:0 0 auto;text-align:center;min-width:44px}"
            ".hcell .ht{font-size:12px;color:rgba(255,255,255,.78)}"
            ".hcell .hi{display:flex;justify-content:center;line-height:0;margin:5px 0 6px}"
            ".hcell .hp{font-size:15px;font-weight:500}"
            ".hcell .hpop{font-size:10px;color:#8ecbff;min-height:14px;margin-top:2px}"
            ".drow{display:flex;align-items:center;gap:10px;padding:8px 0;"
            "border-bottom:1px solid rgba(255,255,255,.12);font-size:14px}"
            ".drow:last-child{border-bottom:none}"
            ".drow .dname{width:50px}"
            ".drow .dico{width:28px;display:flex;align-items:center;"
            "justify-content:center;line-height:0}"
            ".drow .dpop{width:52px;font-size:11px;color:#8ecbff;white-space:nowrap}"
            ".drow .dlo{width:32px;text-align:right;color:rgba(255,255,255,.62)}"
            ".drow .dhi{width:32px;text-align:right}"
            ".dbar{flex:1;height:5px;border-radius:3px;background:rgba(255,255,255,.20);"
            "position:relative}"
            ".dbar i{position:absolute;top:0;height:5px;border-radius:3px;"
            "background:linear-gradient(90deg,#64d2ff,#a2f06a,#ffd60a,#ff9f0a)}"
            ".dbar b{position:absolute;top:-3px;width:3px;height:11px;border-radius:2px;"
            "background:#fff}"
            ".track{height:5px;border-radius:3px;background:rgba(255,255,255,.20);"
            "position:relative;margin-top:10px}"
            ".track i{position:absolute;top:0;height:5px;border-radius:3px}"
            ".track b{position:absolute;top:-3px;width:3px;height:11px;border-radius:2px;"
            "background:#fff}"
            ".prow{display:flex;align-items:flex-end;gap:3px;height:62px;margin-top:6px}"
            ".pcol{flex:1;display:flex;align-items:flex-end;height:100%}"
            ".pcol i{width:100%;border-radius:3px 3px 0 0;"
            "background:linear-gradient(180deg,#8ecbff,#4d9fff)}"
            ".plab{display:flex;gap:3px;margin-top:5px}"
            ".plab span{flex:1;text-align:center;font-size:9px;color:rgba(255,255,255,.55)}"
            ".wxalert{background:rgba(255,69,58,.26);border:1px solid rgba(255,69,58,.45);"
            "border-radius:14px;padding:10px 13px;margin:10px 0;font-size:13px;line-height:1.55}"
            ".wxalert .at{display:flex;align-items:center;gap:6px;font-weight:600;"
            "margin-bottom:2px;color:#ffd7d4}"
            ".wfoot{text-align:center;font-size:10px;opacity:.42;margin-top:12px}"
            "</style>")


def _f(v, nd=0):
    if v is None:
        return "-"
    try:
        return ("%." + str(nd) + "f") % float(v)
    except Exception:
        return "-"


def _safe(fn, *a):
    """单张卡片渲染失败不影响整页。"""
    try:
        return fn(*a) or ""
    except Exception:
        log.exception("天气卡片渲染失败:%s", getattr(fn, "__name__", fn))
        return ""


# ---------- 小部件 ----------
def _compass_svg(deg):
    try:
        d = float(deg)
    except Exception:
        d = 0
    return ("<svg viewBox='-30 -30 60 60' style='width:56px;height:56px;flex:0 0 auto'>"
            "<circle r='24' fill='none' stroke='rgba(255,255,255,.32)' stroke-width='1.4'/>"
            "<text x='0' y='-14.5' fill='rgba(255,255,255,.55)' font-size='8' "
            "text-anchor='middle' font-family='sans-serif'>N</text>"
            "<circle r='1.7' fill='rgba(255,255,255,.45)'/>"
            "<g transform='rotate(%.1f)'>"
            "<path d='M0 -22 L4 -4 L0 -9 L-4 -4 Z' fill='#5AC8FA'/></g></svg>" % d)


def _sun_arc(sun):
    def _mm(s):
        try:
            h, mi = str(s).split(":")[:2]
            return int(h) * 60 + int(mi)
        except Exception:
            return None

    rm, sm = _mm(sun.get("rise")), _mm(sun.get("set"))
    prog = None
    if rm is not None and sm is not None and sm > rm:
        nowm = datetime.now().hour * 60 + datetime.now().minute
        prog = min(1.0, max(0.0, (nowm - rm) / float(sm - rm)))
    base = ("<svg viewBox='0 0 100 54' style='width:100%;height:54px;display:block'>"
            "<path d='M4 50 A 46 46 0 0 1 96 50' fill='none' "
            "stroke='rgba(255,255,255,.26)' stroke-width='2' stroke-dasharray='4 4'/>")
    if prog is None:
        return base + "</svg>"
    th = math.pi * (1 - prog)
    cx = 50 + 46 * math.cos(th)
    cy = 50 - 46 * math.sin(th)
    return (base +
            "<path d='M4 50 A 46 46 0 0 1 96 50' fill='none' stroke='%s' "
            "stroke-width='2.4' stroke-linecap='round' stroke-dasharray='%.1f 999'/>"
            "<circle cx='%.1f' cy='%.1f' r='3.2' fill='%s' "
            "stroke='rgba(255,255,255,.9)' stroke-width='1'/></svg>"
            % (C_SUN, 144.5 * prog, cx, cy, C_SUN))


def _smooth_path(pts):
    if not pts:
        return ""
    if len(pts) == 1:
        return "M%.2f %.2f" % pts[0]
    d = "M%.2f %.2f" % pts[0]
    for i in range(len(pts) - 1):
        p0 = pts[i - 1] if i > 0 else pts[i]
        p1, p2 = pts[i], pts[i + 1]
        p3 = pts[i + 2] if i + 2 < len(pts) else p2
        c1 = (p1[0] + (p2[0] - p0[0]) / 6.0, p1[1] + (p2[1] - p0[1]) / 6.0)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6.0, p2[1] - (p3[1] - p1[1]) / 6.0)
        d += " C%.2f %.2f %.2f %.2f %.2f %.2f" % (c1[0], c1[1], c2[0], c2[1], p2[0], p2[1])
    return d


# ---------- 卡片 ----------
def _hero(wx, city_name, ts):
    now = wx.get("now") or {}
    dl = wx.get("daily") or []
    hi = dl[0].get("hi") if dl else None
    lo = dl[0].get("lo") if dl else None
    upd = datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "-"
    return ("<div class='wxhero'>"
            "<div class='city'>%s</div>"
            "<div class='bigicon'>%s</div>"
            "<div class='big'>%s°</div>"
            "<div class='cond'>%s</div>"
            "<div class='hilo'>最高 %s° · 最低 %s°</div>"
            "<div class='upd'>更新于 %s</div></div>"
            % (esc(str(city_name)), wicon(now.get("icon"), 58),
               _f(now.get("temp"), 0), esc(now.get("text") or "-"),
               _f(hi, 0), _f(lo, 0), upd))


def _alerts_html(wx):
    out = ""
    for a in (wx.get("alerts") or [])[:3]:
        out += ("<div class='wxalert'><div class='at'>%s<span>%s</span></div>%s</div>"
                % (glyph("alert", 14, 0.95), esc(a.get("title") or "天气预警"),
                   esc(a.get("desc") or "")))
    return out


def _poplab(p, size=9):
    if p is None:
        return "—"
    try:
        return "%s%d%%" % (glyph("drop", size, 0.85), int(p))
    except Exception:
        return "—"


def _hourly_card(hl):
    if not hl:
        return ""
    cells = ""
    for i, h in enumerate(hl):
        lab = "现在" if i == 0 else esc(_hlabel(h.get("t"), i))
        cells += ("<div class='hcell'><div class='ht'>%s</div>"
                  "<div class='hi'>%s</div>"
                  "<div class='hp'>%s°</div>"
                  "<div class='hpop'>%s</div></div>"
                  % (lab, wicon(h.get("icon"), 22), _f(h.get("temp"), 0),
                     _poplab(h.get("pop"))))
    return ("<div class='wxcard'>" + _title("clock", "逐小时预报")
            + "<div class='hrow'>" + cells + "</div></div>")


def _temp_curve_card(hl):
    vals = [h.get("temp") for h in hl]
    good = [v for v in vals if v is not None]
    if len(good) < 4:
        return ""
    vmin, vmax = min(good), max(good)
    span = max(1.0, float(vmax) - float(vmin))
    Wd, Hd, PX, PY = 100.0, 44.0, 2.5, 8.0
    n = len(vals)
    pts = []
    for i, v in enumerate(vals):
        if v is None:
            continue
        x = PX + (Wd - 2 * PX) * (i / float(n - 1)) if n > 1 else Wd / 2
        y = PY + (Hd - 2 * PY) * (1 - (float(v) - float(vmin)) / span)
        pts.append((x, y))
    line = _smooth_path(pts)
    bottom = Hd - 1.0
    area = line + " L%.2f %.2f L%.2f %.2f Z" % (pts[-1][0], bottom, pts[0][0], bottom)
    last = pts[-1]
    labs = ""
    for i, h in enumerate(hl):
        labs += ("<span>" + esc(_hlabel(h.get("t"), i)) + "</span>") if i % 4 == 0 \
            else "<span></span>"
    svg = ("<svg viewBox='0 0 100 44' preserveAspectRatio='none' "
           "style='width:100%;height:78px;display:block'>"
           "<defs><linearGradient id='wxtg' x1='0' y1='0' x2='0' y2='1'>"
           "<stop offset='0' stop-color='rgba(255,255,255,.34)'/>"
           "<stop offset='1' stop-color='rgba(255,255,255,0)'/></linearGradient></defs>"
           "<path d='" + area + "' fill='url(#wxtg)'/>"
           "<path d='" + line + "' fill='none' stroke='rgba(255,255,255,.92)' "
           "stroke-width='1.1' stroke-linecap='round' stroke-linejoin='round' "
           "vector-effect='non-scaling-stroke'/>"
           "<circle cx='" + ("%.2f" % last[0]) + "' cy='" + ("%.2f" % last[1])
           + "' r='1.5' fill='#fff'/></svg>")
    return ("<div class='wxcard'>" + _title("thermo", "温度趋势 · 未来 " + str(n) + " 小时")
            + svg + "<div class='plab'>" + labs + "</div>"
            + "<div class='wxsub' style='display:flex;justify-content:space-between'>"
              "<span>最低 " + _f(vmin, 0) + "°</span><span>最高 " + _f(vmax, 0)
            + "°</span></div></div>")


def _daily_card(wx):
    """注意:全程字符串拼接,禁止使用 % 格式化(会与 _pct 返回的 % 冲突)。"""
    dl = wx.get("daily") or []
    if not dl:
        return ""
    nowt = (wx.get("now") or {}).get("temp")
    gmax = max([d["hi"] for d in dl if d.get("hi") is not None] or [0])
    gmin = min([d["lo"] for d in dl if d.get("lo") is not None] or [0])
    span = max(1.0, gmax - gmin)
    rows = ""
    for i, d in enumerate(dl):
        try:
            lo_v = d.get("lo") if d.get("lo") is not None else gmin
            hi_v = d.get("hi") if d.get("hi") is not None else gmax
            l = (lo_v - gmin) / span * 100
            w = (hi_v - lo_v) / span * 100
        except Exception:
            l, w = 0, 30
        dot = ""
        if i == 0 and nowt is not None:
            try:
                dp_ = (float(nowt) - gmin) / span * 100
                dot = "<b style='left:" + _pct(dp_) + "'></b>"
            except Exception:
                pass
        rows += ("<div class='drow'><div class='dname'>" + esc(str(d.get("label") or ""))
                 + "</div><div class='dico'>" + wicon(d.get("icon"), 19) + "</div>"
                 "<div class='dpop'>" + _poplab(d.get("pop"), 9) + "</div>"
                 "<div class='dlo'>" + _f(d.get("lo"), 0) + "°</div>"
                 "<div class='dbar'><i style='left:" + _pct(l) + ";width:" + _pct(w)
                 + "'></i>" + dot + "</div>"
                 "<div class='dhi'>" + _f(d.get("hi"), 0) + "°</div></div>")
    return ("<div class='wxcard'>" + _title("calendar", str(len(dl)) + " 天预报")
            + rows + "</div>")


def _aqi_card(aq):
    v = aq.get("v")
    lv, col, dsc = W.aqi_desc(v)
    extras = []
    if aq.get("pm25") is not None:
        extras.append("PM2.5 " + str(aq["pm25"]))
    if aq.get("pm10") is not None:
        extras.append("PM10 " + str(aq["pm10"]))
    if aq.get("primary"):
        extras.append("首要 " + str(aq["primary"]).upper())
    bar = ("<div class='track'><i style='left:0;width:100%;background:" + GRAD_AQI + "'></i>"
           "<b style='left:" + _pct(W.aqi_pos(v)) + "'></b></div>")
    scale = ("<div style='display:flex;justify-content:space-between;font-size:10px;"
             "opacity:.45;margin-top:3px'><span>0</span><span>500</span></div>")
    return ("<div class='wxcard'>" + _title("air", "空气质量")
            + "<div class='wxval'>" + esc(str(v))
            + " <small style='font-size:15px;opacity:.72'>" + esc(lv) + "</small></div>"
            + "<div class='wxsub'>" + esc(dsc) + "</div>"
            + (("<div class='wxsub'>" + esc(" · ".join(extras)) + "</div>") if extras else "")
            + bar + scale + "</div>")


def _grid_cards(wx, city=None):
    out = []
    now = wx.get("now") or {}

    # 紫外线
    uvv = now.get("uvn")
    if uvv is not None:
        try:
            uvf = float(uvv)
            lv, dsc = W.uv_desc(uvf)
            out.append("<div class='wxcard'>" + _title("sun", "紫外线指数")
                       + "<div class='wxval'>" + str(int(round(uvf)))
                       + " <small style='font-size:15px;opacity:.72'>" + esc(lv) + "</small></div>"
                       + "<div class='track'><i style='left:0;width:100%;background:" + GRAD_AQI
                       + "'></i><b style='left:" + _pct(W.uv_pos(uvf)) + "'></b></div>"
                       + "<div class='wxsub'>" + esc(dsc) + "</div></div>")
        except Exception:
            pass

    # 体感温度(含风寒/热指数)
    if now.get("feels") is not None and now.get("temp") is not None:
        try:
            diff = float(now.get("feels")) - float(now.get("temp"))
        except Exception:
            diff = 0.0
        fdesc = ("风与湿度使体感低于实际温度" if diff <= -1.5 else
                 "湿度较高，体感比实际温度偏暖闷" if diff >= 1.5 else
                 "体感与实际温度基本一致")
        extra = ""
        try:
            wc = W.wind_chill(now.get("temp"), now.get("spd"))
            hidx = W.heat_index(now.get("temp"), now.get("humidity"))
        except Exception:
            wc = hidx = None
        if wc is not None:
            extra = " · 风寒指数 " + _f(wc, 0) + "°"
        elif hidx is not None:
            extra = " · 热指数 " + _f(hidx, 0) + "°"
        out.append("<div class='wxcard'>" + _title("thermo", "体感温度")
                   + "<div class='wxval'>" + _f(now.get("feels"), 0) + "°</div>"
                   + "<div class='wxsub'>当前气温 " + _f(now.get("temp"), 0)
                   + "° · " + esc(fdesc) + esc(extra) + "</div></div>")

    # 湿度 + 露点
    if now.get("humidity") is not None:
        extra = ""
        dpv = now.get("dew")
        if dpv is not None:
            try:
                d = float(dpv)
                dd = ("干爽舒适" if d < 10 else "舒适" if d < 16 else
                      "略感潮湿" if d < 21 else "较为闷热" if d < 26 else "非常闷热")
                extra = " · 露点 " + _f(dpv, 0) + "°(" + dd + ")"
            except Exception:
                extra = ""
        out.append("<div class='wxcard'>" + _title("drop", "湿度")
                   + "<div class='wxval'>" + _f(now.get("humidity")) + "%</div>"
                   + "<div class='wxsub'>相对湿度" + esc(extra) + "</div></div>")

    # 风(罗盘)
    spd = now.get("spd")
    if spd is not None:
        g = now.get("gust")
        gsub = (" · 阵风 " + _f(g, 0) + " km/h") if g is not None else ""
        out.append("<div class='wxcard'>" + _title("wind", "风")
                   + "<div style='display:flex;align-items:center;gap:14px'>"
                   + _compass_svg(now.get("deg"))
                   + "<div><div class='wxval'>" + _f(spd, 0)
                   + " <small style='font-size:13px;opacity:.7'>km/h</small></div>"
                   + "<div class='wxsub'>" + esc(W.wind_dir(now.get("deg")) or "—")
                   + "风 · " + str(now.get("lvl") or 0) + " 级" + esc(gsub)
                   + "</div></div></div></div>")

    # 能见度
    if now.get("vis") is not None:
        vd = W.vis_desc(now.get("vis"))
        out.append("<div class='wxcard'>" + _title("eye", "能见度")
                   + "<div class='wxval'>" + _f(now.get("vis"), 1)
                   + " <small style='font-size:13px;opacity:.7'>km</small></div>"
                   + (("<div class='wxsub'>" + esc(vd) + "</div>") if vd else "")
                   + "</div>")

    # 气压
    if now.get("pressure") is not None:
        pd_ = W.pres_desc(now.get("pressure"))
        out.append("<div class='wxcard'>" + _title("gauge", "气压")
                   + "<div class='wxval'>" + _f(now.get("pressure"), 1)
                   + " <small style='font-size:13px;opacity:.7'>hPa</small></div>"
                   + (("<div class='wxsub'>" + esc(pd_) + "</div>") if pd_ else "")
                   + "</div>")

    # 云量
    if now.get("clouds") is not None:
        cd = W.cloud_desc(now.get("clouds"))
        out.append("<div class='wxcard'>" + _title("cloud", "云量")
                   + "<div class='wxval'>" + _f(now.get("clouds")) + "%</div>"
                   + (("<div class='wxsub'>" + esc(cd) + "</div>") if cd else "")
                   + "</div>")

    # 降水强度
    if now.get("precip") is not None:
        rd = W.rain_desc(now.get("precip"))
        out.append("<div class='wxcard'>" + _title("umbrella", "降水")
                   + "<div class='wxval'>" + _f(now.get("precip"), 1)
                   + " <small style='font-size:13px;opacity:.7'>mm</small></div>"
                   + (("<div class='wxsub'>" + esc(rd) + "</div>") if rd else "")
                   + "</div>")

    # 日出日落
    sun = wx.get("sun")
    if sun and (sun.get("rise") or sun.get("set")):
        dl_ = sun.get("daylen")
        dsub = ("白昼 %d 小时 %d 分" % (dl_ // 60, dl_ % 60)) if dl_ else ""
        out.append("<div class='wxcard'>" + _title("sunrise", "日出日落")
                   + _sun_arc(sun)
                   + "<div class='wxsub' style='display:flex;justify-content:space-between'>"
                     "<span>日出 " + esc(sun.get("rise") or "-") + "</span>"
                     "<span>日落 " + esc(sun.get("set") or "-") + "</span></div>"
                   + (("<div class='wxsub'>" + esc(dsub) + "</div>") if dsub else "")
                   + "</div>")

    # 月相(旧缓存缺月升月落时,渲染时本地补算)
    m = wx.get("moon")
    if m:
        if city and not m.get("rise") and not m.get("set"):
            try:
                ms = W.moon_rise_set(datetime.now(), city.get("lat"), city.get("lon"))
                if ms:
                    m["rise"] = ms.get("rise") or ""
                    m["set"] = ms.get("set") or ""
            except Exception:
                pass
        try:
            il = int(round(float(m.get("illum") or 0) * 100))
        except Exception:
            il = 0
        try:
            age = "%.1f" % float(m.get("age") or 0)
        except Exception:
            age = "0.0"
        out.append("<div class='wxcard'>" + _title("moon", "月相")
                   + "<div style='display:flex;justify-content:center;margin:6px 0 8px'>"
                   + moon_svg(m, 84) + "</div>"
                   + "<div style='text-align:center'>"
                   + "<div class='wxval' style='font-size:19px'>" + esc(m.get("name") or "") + "</div>"
                   + "<div class='wxsub'>月照 " + str(il) + "% · 月龄 " + age + " 天</div>"
                   + "<div class='wxsub'>月升 " + esc(m.get("rise") or "—")
                   + " · 月落 " + esc(m.get("set") or "—") + "</div>"
                   + "</div></div>")
    return out


def _pop_card(wx):
    hl = wx.get("hourly") or []
    pops = [h.get("pop") for h in hl if h.get("pop") is not None]
    if not hl or not pops or max(pops) <= 0:
        return ""
    mx = float(max(pops))
    bars = ""
    for h in hl:
        try:
            hh = (h.get("pop") or 0) / mx * 100
        except Exception:
            hh = 0
        bars += "<div class='pcol'><i style='height:" + _pct(hh) + "'></i></div>"
    labs = ""
    for i, h in enumerate(hl):
        labs += ("<span>" + esc(_hlabel(h.get("t"), i)) + "</span>") if i % 3 == 0 \
            else "<span></span>"
    return ("<div class='wxcard wxwide'>"
            + _title("umbrella", "降水概率 · 未来 " + str(len(hl)) + " 小时")
            + "<div class='prow'>" + bars + "</div><div class='plab'>" + labs + "</div>"
            + "<div class='wxsub' style='display:flex;justify-content:space-between'>"
              "<span>0%</span><span>峰值 " + str(int(mx)) + "%</span></div></div>")


def _render(wx, city_name, ts, city=None):
    parts = ["<div class='wxwrap'>", _hero(wx, city_name, ts)]
    al = _safe(_alerts_html, wx)
    if al:
        parts.append(al)
    hl = wx.get("hourly") or []
    parts.append(_safe(_hourly_card, hl))
    curve = _safe(_temp_curve_card, hl)
    if curve:
        parts.append(curve)
    parts.append(_safe(_daily_card, wx))
    if wx.get("aqi"):
        parts.append(_safe(_aqi_card, wx["aqi"]))
    grid = _safe(_grid_cards, wx, city) or []
    pop = _safe(_pop_card, wx)
    if pop:
        grid.append(pop)
    if grid:
        parts.append("<div class='wxgrid'>" + "".join(grid) + "</div>")
    upd = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M") if ts else "-"
    parts.append("<div class='wfoot'>数据来源 · MIUI 小米天气 · 更新于 " + upd + "</div>")
    parts.append("</div>")
    return "".join(parts)


@bp.route("/weather")
def weather_home():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("weather")
    city = picked_city()
    if not city:
        body = M.back_btn("/home") + "<h3>Weather</h3><p class='tip'>未选择城市</p>"
        return ("<html><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                + M.STYLE + WX_STYLE + "</head><body>" + body +
                M.REOPEN_TIP + M.FOOTER + M.hold_loc_js(u) + "</body></html>")
    src.fetch()
    wx, ts = src.cache_get()
    if request.args.get("r"):
        src.fetch(force=True)
        wx, ts = src.cache_get()
    inner = (_render(wx, city["name"], ts, city) if wx
             else "<p class='err'>暂无数据:" + esc(src.last_err() or "未知") + "</p>")
    body = (M.back_btn("/home") + inner +
            "<p style='text-align:center'><a class='btn2' href='/weather?r=1'>"
            + glyph("refresh", 13, 0.85) + " 刷新</a></p>")
    return ("<html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            + M.STYLE + M.ANIM_STYLE + WX_STYLE + "</head><body>" + body +
            M.REOPEN_TIP + M.FOOTER + M.hold_loc_js(u) + "</body></html>")


@bp.route("/admin/weather", methods=["GET", "POST"])
def admin_weather():
    if not M.admin_ok():
        return M.admin_login_page()
    msg = ""
    if request.method == "POST":
        act = request.form.get("act", "")
        if act == "pick":
            M.dbq(WEATHER_DB, "UPDATE city SET picked=0")
            M.dbq(WEATHER_DB, "INSERT INTO city(name,lockey,lat,lon,picked) VALUES(?,?,?,?,1)",
                  (request.form.get("name", "")[:60], request.form.get("key", ""),
                   request.form.get("lat", "0"), request.form.get("lon", "0")))
            ok, err = src.fetch(force=True)
            msg = "已选用城市，" + ("拉取成功" if ok else "失败 " + err)
        elif act == "pickmanual":
            key = request.form.get("lockey", "").strip()
            if key:
                if not key.startswith("weathercn:"):
                    key = "weathercn:" + key
                M.dbq(WEATHER_DB, "UPDATE city SET picked=0")
                M.dbq(WEATHER_DB, "INSERT INTO city(name,lockey,lat,lon,picked) "
                       "VALUES(?,?,?,?,1)",
                       (request.form.get("name", "")[:60] or "城市", key, "0", "0"))
                ok, err = src.fetch(force=True)
                msg = "已选用，" + ("拉取成功" if ok else "失败 " + err)
        elif act == "fetch":
            ok, err = src.fetch(force=True)
            msg = "拉取：" + ("成功" if ok else "失败 " + err)
    city = picked_city()
    wx, ts = src.cache_get()
    tsline = ("最近拉取:" + datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")) if ts \
        else "从未成功"
    results_html = ""
    q = request.args.get("q", "").strip()
    if q:
        try:
            for r in src.search_city(q):
                results_html += ("<tr><td>%s · %s</td><td>%s</td>"
                                 "<td><form method='post' action='/admin/weather' "
                                 "style='display:inline'>"
                                 "<input type='hidden' name='act' value='pick'>"
                                 "<input type='hidden' name='name' value='%s'>"
                                 "<input type='hidden' name='key' value='%s'>"
                                 "<input type='hidden' name='lat' value='%s'>"
                                 "<input type='hidden' name='lon' value='%s'>"
                                 "<button class='mini'>选用</button></form></td></tr>"
                                 % (esc(r["name"]), esc(r["aff"]), esc(r["key"]),
                                    esc(r["name"]), esc(r["key"]),
                                    esc(str(r["lat"])), esc(str(r["lon"]))))
        except Exception as e:
            msg = "搜索失败:%s: %s" % (type(e).__name__, str(e)[:120])
    body = (M.back_btn("/admin")
            + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
            + "<h3>Weather</h3>"
            + ("<p>城市:" + (esc(city["name"]) if city else "未选择")
               + " · " + tsline + " · 缓存:" + ("有" if wx else "空") + "</p>")
            + "<form method='post' action='/admin/weather'>"
              "<input type='hidden' name='act' value='fetch'>"
              "<button class='mini'>立即拉取</button></form>"
            + "<h4>城市搜索</h4>"
              "<form method='get' action='/admin/weather'>"
              "<input name='q' value='" + esc(q) + "' placeholder='如:金华'>"
              "<button class='mini'>搜索</button></form>"
              "<table><tr><th>候选</th><th>locationKey</th><th></th></tr>"
            + (results_html or "<tr><td colspan='3' class='tip'>输入城市名</td></tr>")
            + "</table>"
            + "<h4>手动指定</h4>"
              "<form method='post' action='/admin/weather'>"
              "<input type='hidden' name='act' value='pickmanual'>"
              "<input name='name' placeholder='显示名'>"
              "<input name='lockey' placeholder='城市ID(101210101)或完整 locationKey'>"
              "<button class='mini'>选用</button></form>"
            + "<p class='tip'><a href='/admin'>返回管理中心</a> · "
              "<a href='/weather'>打开 Weather</a></p>"
            + M.FOOTER)
    return ("<html><head><meta charset='utf-8'>" + M.STYLE +
            "<title>Weather</title></head><body><h3>Weather</h3>" + body + "</body></html>")


def start_background():
    def _loop():
        while True:
            time.sleep(600)
            try:
                src.fetch()
            except Exception:
                log.exception("后台天气刷新失败")
    threading.Thread(target=_loop, daemon=True).start()
