# -*- coding: utf-8 -*-
import threading
import time
from datetime import datetime
from html import escape as esc
from flask import Blueprint, redirect, request

from . import source_xiaomi as src

M = None
log = None
WEATHER_DB = None

bp = Blueprint("weather", __name__)


def init(m, ast=None):
    global M, log, WEATHER_DB
    M = m
    WEATHER_DB = os_path = __import__("os").path.join(m.DATA_DIR, "weather.db")
    log = m._mklog("relay.weather", os_path.replace("weather.db", "weather.log"))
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


WX_STYLE = ("<style>"
            ".wxhero{background:linear-gradient(160deg,#3d7bd9,#1f4e96);border-radius:16px;"
            "color:#fff;padding:18px;margin:10px 0;text-align:center}"
            ".wxhero .big{font-size:72px;font-weight:100;line-height:1}"
            ".wxhero .sub{opacity:.92;font-size:15px;margin-top:6px}"
            ".hrow{display:flex;overflow-x:auto;gap:8px;padding:4px 0;"
            "-webkit-overflow-scrolling:touch}"
            ".wcard{flex:0 0 auto;min-width:88px;background:#eef3fa;border-radius:12px;"
            "padding:10px 8px;text-align:center}"
            ".wcard .lab{font-size:12px;color:#5a6b80}.wcard .val{font-size:16px;margin-top:4px}"
            ".sec{margin-top:14px}"
            ".drow{display:flex;align-items:center;gap:8px;padding:8px 0;"
            "border-bottom:1px solid #e3e8ef}"
            ".drow .dname{width:54px;font-size:14px}.drow .dico{width:30px;text-align:center}"
            ".drow .dpop{width:44px;font-size:12px;color:#2563eb;text-align:right}"
            ".bar{flex:1;height:6px;border-radius:3px;background:#e3e8ef;position:relative}"
            ".bar span{position:absolute;height:6px;border-radius:3px;"
            "background:linear-gradient(90deg,#5aa9e6,#f7b32b)}"
            ".aqi{border-radius:14px;padding:14px;color:#fff;margin:10px 0;display:flex;"
            "align-items:center;justify-content:space-between}"
            ".aqi .big{font-size:34px;font-weight:700}</style>")


def _f(v, nd=0):
    if v is None:
        return "-"
    try:
        return ("%." + str(nd) + "f") % float(v)
    except Exception:
        return "-"


def _render(wx, city_name, ts):
    from . import wxcodes as W
    now = wx.get("now") or {}
    dl = wx.get("daily") or []
    hi = dl[0].get("hi") if dl else None
    lo = dl[0].get("lo") if dl else None
    hero = ("<div class='wxhero'><div style='font-size:17px'>%s · %s</div>"
            "<div class='big'>%s°</div>"
            "<div class='sub'>%s · 最高 %s° / 最低 %s°</div>"
            "<div class='sub'>更新于 %s</div></div>"
            % (esc(str(city_name)), now.get("icon") or "🌡️", _f(now.get("temp"), 1),
               esc(now.get("text") or "-"), _f(hi, 1), _f(lo, 1),
               datetime.fromtimestamp(ts).strftime("%H:%M") if ts else "-"))
    cards = [("体感", _f(now.get("feels"), 1) + "°"),
             ("湿度", _f(now.get("humidity")) + "%"),
             ("风", now.get("wind") or ""),
             ("气压", _f(now.get("pressure")) + "hPa"),
             ("能见度", _f(now.get("vis"), 1) + "km"),
             ("UV", now.get("uv") or "")]
    cards = [(k, v) for k, v in cards if v and v != "-" and not v.startswith("-")]
    chtml = "".join("<div class='wcard'><div class='lab'>%s</div>"
                    "<div class='val'>%s</div></div>" % (esc(k), esc(v)) for k, v in cards)
    body = hero + "<div class='hrow'>" + chtml + "</div>"
    hl = wx.get("hourly") or []
    if hl:
        hs = "".join("<div class='wcard'><div class='lab'>%s</div>"
                     "<div style='font-size:22px'>%s</div>"
                     "<div class='val'>%s°</div>"
                     "<div class='lab'>%s</div></div>"
                     % (esc(h["t"]), h["icon"], _f(h.get("temp"), 0),
                        ("AQI %d" % h["aqi"]) if h.get("aqi") is not None else " ")
                     for h in hl)
        body += ("<div class='sec'><h4>24 小时</h4><div class='hrow'>" + hs + "</div></div>")
    if dl:
        gmax = max([d["hi"] for d in dl if d.get("hi") is not None] or [0])
        gmin = min([d["lo"] for d in dl if d.get("lo") is not None] or [0])
        span = max(1.0, gmax - gmin)
        ds = ""
        for d in dl:
            try:
                l = ((d.get("lo") if d.get("lo") is not None else gmin) - gmin) / span * 100
                w = ((d.get("hi") if d.get("hi") is not None else gmax) -
                     (d.get("lo") if d.get("lo") is not None else gmin)) / span * 100
            except Exception:
                l, w = 0, 30
            ds += ("<div class='drow'><div class='dname'>%s</div><div class='dico'>%s</div>"
                   "<div class='dpop'>%s</div><div class='tip' style='width:34px'>%s°</div>"
                   "<div class='bar'><span style='left:%.0f%%;width:%.0f%%'></span></div>"
                   "<div style='width:34px;text-align:right'>%s°</div></div>"
                   % (esc(d["label"]), d["icon"],
                      esc(("%d%%" % int(d["pop"])) if d.get("pop") is not None else "—"),
                      _f(d.get("lo"), 0), l, w, _f(d.get("hi"), 0)))
        body += ("<div class='sec'><h4>%d 天预报</h4>" % len(dl)) + ds + "</div>"
    aq = wx.get("aqi")
    if aq:
        body += ("<div class='aqi' style='background:%s'><div>"
                 "<div style='font-size:13px;opacity:.9'>空气质量 · AQI</div>"
                 "<div class='big'>%s %s</div></div></div>"
                 % (aq["col"], esc(str(aq["v"])), esc(aq["lv"])))
    sun = wx.get("sun")
    if sun:
        body += ("<div class='sec'><div class='hrow'>"
                 "<div class='wcard'><div class='lab'>日出</div>"
                 "<div class='val'>%s</div></div>"
                 "<div class='wcard'><div class='lab'>日落</div>"
                 "<div class='val'>%s</div></div></div></div>"
                 % (esc(sun.get("rise") or "-"), esc(sun.get("set") or "-")))
    return body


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
    inner = (_render(wx, city["name"], ts) if wx
             else "<p class='err'>暂无数据:%s</p>" % esc(src.last_err() or "未知"))
    body = (M.back_btn("/home") + "<h3>Weather · %s</h3>" % esc(city["name"]) + inner +
            "<p><a class='btn2' href='/weather?r=1'>⟳ 刷新</a></p>")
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
                                    esc(r["name"]), esc(r["key"]), esc(str(r["lat"])),
                                    esc(str(r["lon"]))))
        except Exception as e:
            msg = "搜索失败:%s: %s" % (type(e).__name__, str(e)[:120])
    body = (M.back_btn("/admin")
            + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
            + "<h3>Weather</h3>"
            + ("<p>城市:%s · %s · 缓存:%s</p>"
               % (esc(city["name"]) if city else "未选择", tsline, "有" if wx else "空"))
            + "<form method='post' action='/admin/weather'>"
              "<input type='hidden' name='act' value='fetch'>"
              "<button class='mini'>立即拉取</button></form>"
            + "<h4>城市搜索</h4>"
              "<form method='get' action='/admin/weather'>"
              "<input name='q' value='%s' placeholder='如:金华'>"
              "<button class='mini'>搜索</button></form>"
              "<table><tr><th>候选</th><th>locationKey</th><th></th></tr>"
            % esc(q)
            + (results_html or "<tr><td colspan='3' class='tip'>输入城市名</td></tr>")
            + "</table>"
            + "<h4>手动指定</h4>"
              "<form method='post' action='/admin/weather'>"
              "<input type='hidden' name='act' value='pickmanual'>"
              "<input name='name' placeholder='显示名'>"
              "<input name='lockey' placeholder='城市ID(101210101)或完整 locationKey'>"
              "<button class='mini'>选用</button></form>"
            + "<p class='tip'><a href='/admin'>返回管理中心</a> · "
              "<a href='/weather'>打开 Weather</a></p>" + M.FOOTER)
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
