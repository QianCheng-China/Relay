# -*- coding: utf-8 -*-
"""时间管理:App 使用时段限制。
- 配置存 common.db 的 schedules 表;未配置或未启用 = 不限制。
- 强制手段为 before_request 闸门(本模块 register);routes.py 另对
  Hold 恢复目标与首页入口做过滤。灰显仅是提示,闸门才是闸门。
- register 必须先于 hold.register 调用:before_request 按注册顺序执行,
  拦截时不应再执行 hold 的 last_url 记录。"""
import json
import re
import threading
import time
from datetime import datetime, timedelta
from html import escape as esc
from flask import redirect, request
from . import db, loader, ui
from .session import current_user, admin_ok

_WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_MAX_WINS = 6
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_TTL = 30.0
_cache = {}
_cache_lock = threading.Lock()


def _init():
    db.dbq(db.COMMON_DB, "CREATE TABLE IF NOT EXISTS schedules("
                         "key TEXT PRIMARY KEY, cfg TEXT NOT NULL)")


def get_cfg(key):
    now = time.time()
    with _cache_lock:
        v = _cache.get(key)
        if v and now - v[1] < _TTL:
            return v[0]
    try:
        rows = db.dbq(db.COMMON_DB, "SELECT cfg FROM schedules WHERE key=?", (key,))
        cfg = json.loads(rows[0][0]) if rows else {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    with _cache_lock:
        _cache[key] = (cfg, now)
    return cfg


def set_cfg(key, on, wins):
    cfg = {"on": 1 if on else 0, "wins": wins}
    db.dbq(db.COMMON_DB,
           "INSERT INTO schedules(key,cfg) VALUES(?,?) "
           "ON CONFLICT(key) DO UPDATE SET cfg=excluded.cfg",
           (key, json.dumps(cfg, ensure_ascii=False)))
    with _cache_lock:
        _cache.pop(key, None)  # 立即生效


def _win_ok(w, wd, cur):
    days = w.get("d") or []
    if days and wd not in days:
        return False
    s, e = w.get("s") or "", w.get("e") or ""
    return bool(s and e and s <= cur < e)


def is_open(key, now=None):
    cfg = get_cfg(key)
    if not cfg.get("on"):
        return True
    wins = cfg.get("wins") or []
    if not wins:          # 启用但未配窗口 = 不限制
        return True
    now = now or datetime.now()
    cur = now.strftime("%H:%M")
    wd = now.isoweekday()
    return any(_win_ok(w, wd, cur) for w in wins)


def _days_label(days):
    ds = sorted({int(x) for x in days if 1 <= int(x) <= 7})
    if not ds or len(ds) == 7:
        return "每天"
    runs, cur = [], [ds[0]]
    for x in ds[1:]:
        if x == cur[-1] + 1:
            cur.append(x)
        else:
            runs.append(cur)
            cur = [x]
    runs.append(cur)
    out = []
    for r in runs:
        if len(r) == 1:
            out.append(_WEEK[r[0] - 1])
        elif r == [6, 7]:
            out.append("周末")
        else:
            out.append(_WEEK[r[0] - 1] + "~" + _WEEK[r[-1] - 1])
    return "/".join(out)


def summary(key):
    cfg = get_cfg(key)
    if not cfg.get("on"):
        return ""
    parts = []
    for w in cfg.get("wins") or []:
        parts.append("%s %s-%s" % (_days_label(w.get("d") or []),
                                   w.get("s") or "?", w.get("e") or "?"))
    return "、".join(parts)


def next_open(key):
    cfg = get_cfg(key)
    if not cfg.get("on"):
        return ""
    wins = [w for w in (cfg.get("wins") or []) if w.get("s") and w.get("e")]
    if not wins:
        return ""
    now = datetime.now()
    for off in range(8):
        d = now + timedelta(days=off)
        cur = d.strftime("%H:%M")
        wd = d.isoweekday()
        for w in wins:
            days = w.get("d")
            if days and wd not in days:
                continue
            if off == 0:
                if cur >= w["e"]:
                    continue
                if cur >= w["s"]:
                    return "现在"
                return "今天 " + w["s"]
            return ("明天 " if off == 1 else _WEEK[wd - 1] + " ") + w["s"]
    return ""


def match_app(path):
    """URL 路径 → App key(含 home 与 hold_extras 前缀);不匹配返回 None。"""
    p = (path or "").lower()
    for m in loader.ok_apps():
        cands = ["/" + m["key"], m.get("home") or ""] + list(m.get("hold_extras") or [])
        for c in cands:
            if not c:
                continue
            cl = c.lower()
            if p == cl or p.startswith(cl + "/") or p.startswith(cl + "?"):
                return m["key"]
    return None


def _gate_page(key):
    name = key
    for m in loader.ok_apps():
        if m["key"] == key:
            name = m["name"]
            break
    cfg = get_cfg(key)
    lis = "".join("<li>%s %s-%s</li>" % (esc(_days_label(w.get("d") or [])),
                                         esc(w.get("s") or "?"), esc(w.get("e") or "?"))
                  for w in (cfg.get("wins") or []))
    nx = next_open(key)
    body = (ui.back_btn("/home") + "<h3>" + esc(name) + "</h3>"
            "<p class='err'>当前时段不可用</p>"
            "<h4>开放时段</h4><ul>" + (lis or "<li class='tip'>（未设置）</li>") + "</ul>"
            + ("<p class='tip'>下次开放：%s</p>" % esc(nx) if nx else "")
            + "<a class='btn' href='/home'>回首页</a>")
    return ui.shell(name + " · 时段限制", body)


_ESTYLE = ("<style>"
           ".wrow{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;"
           "background:#fff;border-radius:10px;padding:10px;margin:8px 0}"
           ".wrow .wd{font-size:14px;margin-right:2px}"
           ".wrow input[type=time]{width:110px;padding:6px;margin:0}"
           "</style>")


def _admin_editor(key):
    meta = next((m for m in loader.ok_apps() if m["key"] == key), None)
    if not meta:
        return ui.msg_page("App 不存在。", "/admin/schedule")
    cfg = get_cfg(key)
    wins = (cfg.get("wins") or [])[:]
    okc = ("<p><span class='chip green'>已保存</span></p>"
           if request.args.get("ok") == "1" else "")
    warnn = request.args.get("warn", "0")
    warnc = ("<p class='err'>%s 行无效被忽略（星期/时间不完整、格式错误、跨天或重复）</p>"
             % esc(warnn)) if warnn not in ("0", "") else ""
    rows_html = ""
    for i in range(_MAX_WINS):
        w = wins[i] if i < len(wins) else None
        days = (w or {}).get("d") or []
        cbs = "".join(
            "<label class='wd'><input type='checkbox' name='d%d' value='%d'%s>%s</label>"
            % (i, dnum, " checked" if dnum in days else "", _WEEK[dnum - 1])
            for dnum in range(1, 8))
        rows_html += ("<div class='wrow'>" + cbs +
                      "<input type='time' name='s%d' value='%s'>"
                      "<span class='tip'>–</span>"
                      "<input type='time' name='e%d' value='%s'></div>"
                      % (i, esc((w or {}).get("s") or ""),
                         i, esc((w or {}).get("e") or "")))
    body = (ui.back_btn("/admin/schedule")
            + "<h3>时间管理 · %s</h3>" % esc(meta["name"]) + okc + warnc
            + "<form method='post' action='/admin/schedule/%s'>"
              "<input type='hidden' name='act' value='save'>"
              "<label class='chk'><input type='checkbox' name='on' value='1'%s> "
              "启用时段限制</label>"
              "<h4>开放时段（最多 %d 条；星期全不勾或时间留空的行不生效）</h4>"
              % (key, " checked" if cfg.get("on") else "", _MAX_WINS)
            + rows_html
            + "<p class='tip'>启用但未添加任何时段 = 不限制；"
              "不支持跨天（22:00–06:00 请拆成两条）。多时段任一命中即可用。</p>"
              "<button>保存</button></form>")
    return ui.shell("时间管理", body, extra_head=_ESTYLE)


def _admin_save(key):
    on = request.form.get("on") == "1"
    wins, seen, bad = [], set(), 0
    for i in range(_MAX_WINS):
        days = sorted({int(v) for v in request.form.getlist("d%d" % i)
                       if v.isdigit() and 1 <= int(v) <= 7})
        s = (request.form.get("s%d" % i) or "").strip()
        e = (request.form.get("e%d" % i) or "").strip()
        if not (s or e or days):
            continue                       # 空行跳过
        if not (s and e and days):
            bad += 1
            continue
        if not (_TIME_RE.match(s) and _TIME_RE.match(e)) or s >= e:
            bad += 1
            continue
        sig = (tuple(days), s, e)
        if sig in seen:
            continue
        seen.add(sig)
        wins.append({"d": days, "s": s, "e": e})
    set_cfg(key, on, wins)
    return redirect("/admin/schedule/%s?ok=1&warn=%d" % (key, bad), 302)


def register(app):
    _init()

    @app.route("/admin/schedule", methods=["GET", "POST"])
    @app.route("/admin/schedule/<key>", methods=["GET", "POST"])
    def schedule_admin(key=None):
        if not admin_ok():
            return ui.admin_login_page()
        if key:
            if request.method == "POST" and request.form.get("act") == "save":
                return _admin_save(key)
            return _admin_editor(key)
        st_rows = ""
        for m in loader.ok_apps():
            cfg = get_cfg(m["key"])
            if cfg.get("on"):
                chip = "<span class='chip red'>限制中</span>"
                sm = summary(m["key"]) or "（未设置时段 = 不限制）"
            else:
                chip = "<span class='chip'>未限制</span>"
                sm = "—"
            st_rows += ("<tr><td>%s</td><td>%s</td><td class='tip'>%s</td>"
                        "<td><a class='btn2' href='/admin/schedule/%s'>编辑</a></td></tr>"
                        % (esc(m["name"]), chip, esc(sm), m["key"]))
        body = (ui.back_btn("/admin") + "<h3>时间管理</h3>"
                "<p class='tip'>被限制的 App 在时段外对用户置灰并拒绝访问"
                "（管理员不受限，便于测试）。任一命中时段即可用；"
                "保存后立即生效。</p>"
                "<table border='1'><tr><th>App</th><th>状态</th><th>时段</th><th></th></tr>"
                + (st_rows or "<tr><td colspan='4' class='tip'>暂无已加载 App</td></tr>")
                + "</table><p class='tip'><a href='/admin'>返回管理中心</a></p>")
        return ui.shell("时间管理", body)

    @app.before_request
    def _schedule_gate():
        try:
            if request.method not in ("GET", "POST", "HEAD"):
                return
            p = request.path
            if (p.startswith("/admin") or p.startswith("/hold")
                    or p.startswith("/static")):
                return
            key = match_app(p)
            if not key:
                return
            u = current_user()
            if not u or admin_ok():
                return
            if not is_open(key):
                from flask import g
                g.schedule_blocked = True
                return _gate_page(key)
        except Exception:
            return
