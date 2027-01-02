# -*- coding: utf-8 -*-
"""管理页:通用 / 时间管理 / App 加载 / AI 资源 / 网络 / 账号 / 自启 / 连接性能。
网络页(/admin/dns)保留原有实现;AI 资源页(/admin/ai)为新增。"""
import json
import os
import re
import time
import subprocess
import threading

from datetime import datetime
from html import escape as esc

from flask import make_response, redirect, request, send_file

from . import ai as _ai, autostart, config, db, loader, localai as _la, ui
from .config import _NOWIN
from .logsetup import main as plog
from .network import dns_server, wfd
from .session import admin_ok, admin_token


# ==================== 通用页 ====================
def _accounts_rows():
    out = ""
    for un, dev in db.dbq(db.COMMON_DB, "SELECT username, device_id FROM accounts "
                          "ORDER BY username LIMIT 200"):
        out += ("<tr><td>%s</td><td class='tip'>%s</td>"
                "<td>"
                "<form method='post' action='/admin/users' style='display:inline'>"
                "<input type='hidden' name='act' value='changepass'>"
                "<input type='hidden' name='u' value='%s'>"
                "<input name='p' type='password' placeholder='新密码' style='width:110px;padding:4px'>"
                "<button class='mini'>改密</button></form> "
                "<form method='post' action='/admin/users' style='display:inline'>"
                "<input type='hidden' name='act' value='resetbind'>"
                "<input type='hidden' name='u' value='%s'>"
                "<button class='mini'>重置绑定</button></form> "
                "<form method='post' action='/admin/users' style='display:inline'>"
                "<input type='hidden' name='act' value='del'>"
                "<input type='hidden' name='u' value='%s'>"
                "<button class='mini'>删</button></form>"
                "</td></tr>"
                % (esc(un), esc((dev or "")[:14]), esc(un), esc(un), esc(un)))
    return out


def _general():
    ai_ok = bool(_ai.svc_list(enabled_only=True))
    asu = autostart.enabled()
    conn = []
    for k, dflt in (("threads", config.HTTP_THREADS), ("connection_limit", 1024),
                    ("channel_timeout", 120), ("backlog", 2048)):
        try:
            conn.append(int(db.get_setting("srv_" + k, "") or dflt))
        except (TypeError, ValueError):
            conn.append(dflt)
    cl, ccl, cct, cbk = conn
    return ("<h4>AI 服务</h4>"
            "<p><span class='chip %s'>%s</span> <a class='btn2' href='/admin?tab=ai'>AI 资源</a></p>"
            % ("green" if ai_ok else "red", "已配置" if ai_ok else "未配置")
            + "<h4>开机自启</h4>"
            "<p><span class='chip %s'>%s</span> <span class='tip'>%s</span> "
            "<form method='post' action='/admin/autostart' style='display:inline'>"
            "<input type='hidden' name='v' value='0'><button class='mini'>关闭</button></form> "
            "<form method='post' action='/admin/autostart' style='display:inline'>"
            "<input type='hidden' name='v' value='1'><button class='mini'>开启</button></form></p>"
            "<p class='tip'>管理员权限下创建计划任务,否则写入当前用户 Run。</p>"
            % ("green" if asu else "red", "开启" if asu else "关闭", esc(autostart.mode()))
            + "<h4>连接性能(重启后生效)</h4>"
            "<form method='post' action='/admin/conn'>"
            "<p>线程 <input name='threads' type='number' min='1' max='256' value='%d' style='width:70px;padding:6px'> "
            "连接上限 <input name='connection_limit' type='number' min='16' value='%d' style='width:90px;padding:6px'> "
            "超时(秒) <input name='channel_timeout' type='number' min='30' value='%d' style='width:70px;padding:6px'> "
            "backlog <input name='backlog' type='number' min='64' value='%d' style='width:90px;padding:6px'> "
            "<button class='mini'>保存</button></p></form>"
            "<p class='tip'>默认 %d / 1024 / 120 / 2048</p>"
            % (cl, ccl, cct, cbk, config.HTTP_THREADS)
            + "<h4>账号</h4>"
            "<form method='post' action='/admin/users'>"
            "<input type='hidden' name='act' value='add'>"
            "<input name='u' placeholder='账号' style='padding:6px'>"
            "<input name='p' type='password' placeholder='密码' style='padding:6px'>"
            "<button class='mini'>添加</button></form> "
            "<form method='post' action='/admin/users' style='display:inline'>"
            "<input type='hidden' name='act' value='bulk'>"
            "<textarea name='bulk' rows='3' style='width:260px;vertical-align:middle;padding:6px' "
            "placeholder='批量:每行「账号 密码」'></textarea>"
            "<button class='mini'>批量导入</button></form>"
            "<table><tr><th>账号</th><th>设备</th><th>操作</th></tr>"
            + (_accounts_rows() or "<tr><td colspan='3' class='tip'>无</td></tr>")
            + "</table>"
            + "<h4>维护</h4><p>"
            "<a class='btn2' href='/admin/dns'>网络</a> "
            "<form method='post' action='/admin/users' style='display:inline'>"
            "<input type='hidden' name='act' value='clearhold'>"
            "<button class='mini' style='background:#dc2626;color:#fff'>清空 Hold</button></form> "
            "<a class='btn2' href='/logout'>退出</a></p>")


def _apps_tab():
    rows = ""
    for m in loader.APPS:
        chip = ("<span class='chip green'>正常</span>" if m["status"] == "ok"
                else "<span class='chip red'>失败</span>")
        rows += ("<tr><td>%s</td><td>%s<br><span class='tip'>%s</span></td>"
                 "<td class='tip'>%s</td><td class='tip'>%s</td></tr>"
                 % (chip, esc(m["name"]), esc(m["key"]),
                    esc(m.get("version") or "-"), esc(m.get("err") or m.get("data_dir") or "")))
        if m["status"] != "ok":
            rows += ("<tr><td></td><td colspan='3'>"
                     "<pre style='background:#fff;border:1px solid #e2e8f0;border-radius:8px;"
                     "padding:8px;font-size:12px;white-space:pre-wrap'>%s</pre></td></tr>"
                     % esc((m.get("trace") or m.get("err") or "")[-900:]))
    names = ", ".join(str(x) for x in loader._read_names())
    return ("<p class='tip'>apps.json:%s</p>"
            "<table><tr><th>状态</th><th>App</th><th>版本</th><th>信息</th></tr>%s</table>"
            % (esc(names), rows))


# ==================== AI 资源页 ====================
_WEB_MODES = (("", "无"), ("zhipu", "智谱"), ("dashscope", "通义"),
              ("openai", "OpenAI"), ("kimi", "Kimi"))


def _ai_rows():
    rows = ""
    for s in _ai.svc_list():
        if s["kind"] == "local":
            stt = _la.status(s["id"])
            try:
                port = json.loads(s["local"]).get("port", "")
            except Exception:
                port = ""
            if stt["state"] == "running":
                stat = "<span class='chip green'>运行中 :%s</span>" % esc(str(port))
            elif stt["state"] == "starting":
                stat = "<span class='chip orange'>启动中</span>"
            else:
                stat = "<span class='chip red'>%s</span>" % esc((stt["err"] or "已停止")[:40])
            btn = ("<form method='post' style='display:inline'>"
                   "<input type='hidden' name='act' value='start'>"
                   "<input type='hidden' name='id' value='%d'>"
                   "<button class='mini'>启动</button></form> "
                   "<form method='post' style='display:inline'>"
                   "<input type='hidden' name='act' value='stop'>"
                   "<input type='hidden' name='id' value='%d'>"
                   "<button class='mini'>停止</button></form> " % (s["id"], s["id"]))
        else:
            stat = ("<span class='chip green'>已配置</span>" if s["base"]
                    else "<span class='chip red'>未完成</span>")
            btn = ""
        rows += ("<tr><td><b>%s</b></td><td>%s</td><td>%s</td><td class='tip'>%s</td><td>%s</td>"
                 "<td>%s"
                 "<form method='post' style='display:inline'>"
                 "<input type='hidden' name='act' value='test'>"
                 "<input type='hidden' name='id' value='%d'>"
                 "<button class='mini'>测试</button></form> "
                 "<form method='post' style='display:inline'>"
                 "<input type='hidden' name='act' value='toggle'>"
                 "<input type='hidden' name='id' value='%d'>"
                 "<button class='mini'>%s</button></form> "
                 "<a href='/admin/ai?edit=%d'>编辑</a> "
                 "<form method='post' style='display:inline' "
                 "onsubmit=\"return confirm('删除该服务?')\">"
                 "<input type='hidden' name='act' value='del'>"
                 "<input type='hidden' name='id' value='%d'>"
                 "<button class='mini'>删除</button></form>"
                 "</td></tr>"
                 % (esc(s["name"]), "在线" if s["kind"] == "online" else "本地",
                    "对话" if s["stype"] == "chat" else "向量", esc(s["model"]), stat, btn,
                    s["id"], s["id"], "停用" if s["enabled"] else "启用",
                    s["id"], s["id"]))
    return rows


def _ai_task_rows():
    rows = ""
    for k, label, stype, sid, sname in _ai.task_list():
        opts = "".join("<option value='%d'%s>%s</option>"
                       % (i, " selected" if i == sid else "", esc(n))
                       for i, n in _ai.ai_svc_options(stype))
        rows += ("<tr><td>%s</td><td>%s</td>"
                 "<td><form method='post' style='display:inline'>"
                 "<input type='hidden' name='act' value='task'>"
                 "<input type='hidden' name='k' value='%s'>"
                 "<select name='svc' style='padding:4px'>%s</select> "
                 "<button class='mini'>保存</button></form></td></tr>"
                 % (esc(label), esc(sname) if sid else "<span class='err'>未分配</span>",
                    esc(k), opts))
    return rows


def _ai_form_online(edit):
    eo = edit if (edit and edit["kind"] == "online") else None
    web_opts = "".join("<option value='%s'%s>%s</option>"
                       % (m, " selected" if eo and eo.get("web") == m else "", t)
                       for m, t in _WEB_MODES)
    return ("<h4>%s在线服务</h4><form method='post'>"
            "<input type='hidden' name='act' value='%s'>%s"
            "<p class='formline'>名称 <input name='name' style='width:120px' value='%s'> "
            "地址 <input name='base' style='width:260px' placeholder='https://…/v1 或 /v4' value='%s'> "
            "模型 <input name='model' style='width:130px' value='%s'> "
            "Key <input name='api_key' type='password' style='width:160px' placeholder='留空则不改'> "
            "窗口 <input name='ctx_window' style='width:80px' placeholder='tokens' value='%s'> "
            "联网 <select name='web'>%s</select> "
            "<button class='mini'>保存</button>%s</p></form>"
            % ("编辑:" if eo else "添加", "upd_online" if eo else "add_online",
               "<input type='hidden' name='id' value='%d'>" % eo["id"] if eo else "",
               esc(eo["name"]) if eo else "",
               esc(eo["base"]) if eo else "",
               esc(eo["model"]) if eo else "",
               eo["ctx_window"] if eo else "", web_opts,
               " <a href='/admin/ai'>返回</a>" if eo else ""))


def _ai_form_local(edit):
    el = edit if (edit and edit["kind"] == "local") else None
    ec = json.loads(el["local"]) if el else {}
    return ("<h4>%s本地服务</h4><form method='post'>"
            "<input type='hidden' name='act' value='%s'>%s"
            "<p class='formline'>名称 <input name='name' style='width:110px' value='%s'> "
            "exe <input name='bin' style='width:220px' placeholder='llama-server.exe 路径' value='%s'> "
            "模型 <input name='model_path' style='width:220px' placeholder='.gguf 路径' value='%s'> "
            "端口 <input name='port' style='width:60px' value='%s'> "
            "窗口 <input name='ctx' style='width:70px' value='%s'> "
            "GPU 层数 <input name='ngl' style='width:50px' placeholder='自动' value='%s'> "
            "并行 <input name='np' style='width:40px' value='%s'> "
            "用途 <select name='stype'><option value='chat'>对话</option>"
            "<option value='embed'%s>向量</option></select> "
            "附加参数 <input name='args' style='width:150px' placeholder='--mlock 等' value='%s'> "
            "<label><input type='checkbox' name='auto_start' value='1'%s> 随平台启动</label> "
            "<button class='mini'>保存</button>%s</p></form>"
            % ("编辑:" if el else "添加", "upd_local" if el else "add_local",
               "<input type='hidden' name='id' value='%d'>" % el["id"] if el else "",
               esc(el["name"]) if el else "",
               esc(ec.get("bin", "")), esc(ec.get("model", "")),
               ec.get("port", 8080), ec.get("ctx", 4096), ec.get("ngl", ""), ec.get("np", 2),
               " selected" if el and el.get("stype") == "embed" else "",
               esc(ec.get("args", "")),
               " checked" if ec.get("auto_start") else "",
               " <a href='/admin/ai'>返回</a>" if el else ""))


def _ai_page(msg=""):
    eid = None
    try:
        eid = int(request.args.get("edit") or 0)
    except ValueError:
        eid = 0
    edit = _ai.svc_get(eid) if eid else None
    body = ("<p>%s</p>" % esc(msg) if msg else "")
    body += ("<h4>服务</h4><table>"
             "<tr><th>名称</th><th>来源</th><th>用途</th><th>模型</th><th>状态</th><th>操作</th></tr>"
             + (_ai_rows() or "<tr><td colspan='6' class='tip'>无</td></tr>") + "</table>")
    body += _ai_form_online(edit)
    body += _ai_form_local(edit)
    body += ("<h4>任务分配</h4><table><tr><th>任务</th><th>当前服务</th><th></th></tr>"
             + (_ai_task_rows()
                or "<tr><td colspan='3' class='tip'>暂无任务(由各 App 启动时注册)</td></tr>")
             + "</table>")
    return ui.shell("AI 资源", ui.back_btn("/admin") + body)


# ==================== 网络页辅助 ====================
_DNS_TXT = {"hijack-ok": ("green", "劫持"), "forwarded": ("orange", "转发"),
            "timeout": ("red", "超时"), "no-dhcp": ("red", "无 DHCP"), "no-dns": ("red", "无 DNS")}
_VIA_TXT = {"instance": "实例", "proxy": "厂商代理", "ics": "ICS 转发", "none": "—"}
_DEV_TXT = {"hijack": "劫持", "list": "名单", "pass": "放行"}
_ROLE_TXT = {"uplink": "上联", "client": "DIRECT 客户端侧", "hotspot": "热点", "other": "其它"}


def _clients(gip):
    if not gip:
        return []
    try:
        txt = subprocess.run(["arp", "-a"], capture_output=True, timeout=6,
                             creationflags=_NOWIN).stdout.decode("gbk", "ignore")
    except Exception:
        return []
    net = ".".join(gip.split(".")[:3])
    rows = []
    for line in txt.splitlines():
        m = re.search(r"(%s\.\d+)\s+((?:[0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2})" % re.escape(net), line)
        if m:
            rows.append((m.group(1), m.group(2).replace("-", ":").lower()))
    return rows


def _adapter_rows(st):
    dev_opt = {"hijack": "劫持", "list": "仅名单", "pass": "放行"}
    nets = {n["ip"]: n for n in (st.get("networks") or [])}
    rows = ""
    for a in (st.get("adapters") or []):
        dns = a.get("dns") or []
        dtxt = ", ".join(dns) if dns else "自动"
        dns_cell = ("<span class='err'>%s</span>" % esc(dtxt)) if "127.0.0.1" in dns \
            else "<span class='tip'>%s</span>" % esc(dtxt)
        if a["role"] == "client" and a["portal"]:
            opts = "".join("<option value='%s'%s>%s</option>"
                           % (dv, " selected" if a["dev"] == dv else "", dev_opt[dv])
                           for dv in ("hijack", "list", "pass"))
            dev_cell = "<select name='dev_%d' style='padding:4px'>%s</select>" % (a["idx"], opts)
        elif a["role"] == "hotspot":
            dev_cell = "<span class='tip'>正常上网</span>"
        else:
            dev_cell = "<span class='tip'>—</span>"
        n = nets.get(a["ip"])
        stat = ("%s/%s/<span class='chip %s'>%s</span>/客户端 %d"
                % (_DNS_TXT.get(n["dns"], ("", n["dns"]))[1],
                   _VIA_TXT.get(n["via"], n["via"]),
                   "green" if n.get("healthy") else "red",
                   "健康" if n.get("healthy") else "异常", n["clients"])) if n \
            else "<span class='tip'>无实例</span>"
        rows += ("<tr><td>%s<br><span class='tip'>ifIndex=%d</span></td><td>%s</td><td>%s</td>"
                 "<td>%s</td><td>%s</td><td>%s</td></tr>"
                 % (esc(a["alias"]), a["idx"], _ROLE_TXT.get(a["role"], a["role"]),
                    esc(a["ip"]), dns_cell, dev_cell, stat))
    return rows or "<tr><td colspan='6' class='tip'>未发现网卡</td></tr>"


def _net_cards(st):
    rows = ""
    for n in (st.get("networks") or []):
        chip = "green" if n.get("healthy") else ("orange" if n["dns"] == "forwarded" else "red")
        rows += ("<tr><td>%s<br><span class='tip'>%s</span></td>"
                 "<td><span class='chip %s'>%s</span> <span class='tip'>%s</span></td>"
                 "<td class='tip'>%s</td><td>客户端 %d · 查询 %d · %s</td>"
                 "<td><span class='chip %s'>%s</span></td>"
                 "<td class='%s'>%s</td></tr>"
                 % (esc(n["ip"]), esc(n["alias"]), chip, _DNS_TXT.get(n["dns"], ("", "?"))[1],
                    _VIA_TXT.get(n["via"], n["via"]), _DEV_TXT.get(n.get("dev"), "?"),
                    n["clients"], n["q"], "活跃" if n["active"] else "静默",
                    "green" if n.get("healthy") else "red",
                    "健康" if n.get("healthy") else "异常",
                    "tip" if n["http"] not in (200, 302) else "chip", "HTTP %s" % n["http"]))
    return rows or "<tr><td colspan='6' class='tip'>无</td></tr>"


def _probe_outbound():
    import socket
    res = []
    for d in config.outbound_whitelist:
        try:
            res.append((d, socket.gethostbyname(d), "ok"))
        except Exception as e:
            res.append((d, "", str(e)[:40]))
    return res


def _trace_rows(st):
    nt = st.get("nettrace") or {}
    lst = "".join("<p><a href='/admin/nettrace_dl?f=%s'>%s</a></p>" % (esc(f), esc(f))
                  for f in nt.get("list", []))
    last = nt.get("last") or {}
    state = ("运行中" if last.get("running") else
             ("完成:" + (last.get("zip") or "(无)")) if last.get("t") else "未运行")
    if last.get("err"):
        state += " <span class='err'>%s</span>" % esc(last["err"])
    return state, lst


# ==================== 路由 ====================
def register(app):
    @app.route("/admin", methods=["GET", "POST"])
    def admin():
        if request.method == "POST":
            if request.form.get("p", "") == config.ADMIN_PASSWORD:
                resp = make_response(redirect("/admin", 302))
                resp.set_cookie("relay_admin", admin_token(), max_age=8 * 3600)
                return resp
            return ui.admin_login_page("密码错误")
        if not admin_ok():
            return ui.admin_login_page()
        tab = request.args.get("tab", "general")
        tabs = [("general", "通用"), ("schedule", "时间管理"),
                ("apps", "App 加载"), ("ai", "AI 资源")]
        tabs += [(m["key"], m["admin_title"]) for m in loader.ok_apps()]
        if tab not in [t[0] for t in tabs]:
            tab = "general"
        bar = "<div class='tabs'>" + "".join(
            "<a class='%s' href='/admin?tab=%s'>%s</a>"
            % ("on" if t[0] == tab else "", t[0], esc(t[1])) for t in tabs) + "</div>"
        if tab == "general":
            content = _general()
        elif tab == "schedule":
            content = ("<iframe src='/admin/schedule' style='width:100%;height:78vh;border:0;"
                       "border-radius:10px;background:#fff'></iframe>")
        elif tab == "apps":
            content = _apps_tab()
        elif tab == "ai":
            content = ("<iframe src='/admin/ai' style='width:100%;height:78vh;border:0;"
                       "border-radius:10px;background:#fff'></iframe>")
        else:
            meta = next(m for m in loader.ok_apps() if m["key"] == tab)
            content = ("<iframe src='%s' style='width:100%%;height:78vh;border:0;"
                       "border-radius:10px;background:#fff'></iframe>" % esc(meta["admin_path"]))
        return ui.shell("管理", ui.back_btn("/home") + "<h3>管理中心</h3>" + bar + content)

    @app.route("/admin/users", methods=["POST"])
    def admin_users():
        if not admin_ok():
            return ui.admin_login_page()
        act = request.form.get("act", "")
        try:
            if act == "add":
                u = request.form.get("u", "").strip()
                p = request.form.get("p", "").strip()
                if u and p:
                    db.dbq(db.COMMON_DB, "INSERT OR REPLACE INTO accounts"
                           "(username,password,created_at) VALUES(?,?,?)",
                           (u, p, datetime.now().strftime("%Y-%m-%d %H:%M")))
            elif act == "changepass":
                u = request.form.get("u", "").strip()
                p = request.form.get("p", "").strip()
                if u and p:
                    db.dbq(db.COMMON_DB, "UPDATE accounts SET password=? WHERE username=?",
                           (p, u))
            elif act == "resetbind":
                db.dbq(db.COMMON_DB, "UPDATE accounts SET device_id='' WHERE username=?",
                       (request.form.get("u", ""),))
            elif act == "del":
                db.dbq(db.COMMON_DB, "DELETE FROM accounts WHERE username=?",
                       (request.form.get("u", ""),))
            elif act == "bulk":
                n = 0
                for line in request.form.get("bulk", "").splitlines():
                    parts = re.split(r"[,\s]+", line.strip())
                    if len(parts) >= 2 and parts[0] and parts[1]:
                        db.dbq(db.COMMON_DB, "INSERT OR REPLACE INTO accounts"
                               "(username,password,created_at) VALUES(?,?,?)",
                               (parts[0], parts[1],
                                datetime.now().strftime("%Y-%m-%d %H:%M")))
                        n += 1
                plog().info("批量导入 %d 账号", n)
            elif act == "clearhold":
                db.dbq(db.COMMON_DB, "UPDATE accounts SET last_url='', last_loc='',"
                       " last_loc_ts=0, hold_key=''")
                db.dbq(db.COMMON_DB, "DELETE FROM locs")
                db.ip_session_clear()
        except Exception:
            plog().exception("admin_users 失败")
        return redirect("/admin", 302)

    @app.route("/admin/autostart", methods=["POST"])
    def admin_autostart():
        if not admin_ok():
            return ui.admin_login_page()
        if request.form.get("v") == "1":
            autostart.enable()
        else:
            autostart.disable()
        return redirect("/admin", 302)

    @app.route("/admin/conn", methods=["POST"])
    def admin_conn():
        if not admin_ok():
            return ui.admin_login_page()
        for k, lo in (("threads", 1), ("connection_limit", 16),
                      ("channel_timeout", 30), ("backlog", 64)):
            try:
                v = int(request.form.get(k, ""))
                if v >= lo:
                    db.set_setting("srv_" + k, v)
            except (TypeError, ValueError):
                pass
        return redirect("/admin", 302)

    # ---------- AI 资源 ----------
    @app.route("/admin/ai", methods=["GET", "POST"])
    def admin_ai():
        if not admin_ok():
            return ui.admin_login_page()
        msg = ""
        if request.method == "POST":
            act = request.form.get("act", "")
            f = request.form
            try:
                if act == "add_online":
                    _ai.svc_add({"name": f.get("name", "")[:30], "kind": "online",
                                 "stype": "chat", "base": f.get("base", "").strip()[:200],
                                 "model": f.get("model", "").strip()[:60],
                                 "api_key": f.get("api_key", "").strip()[:200],
                                 "ctx_window": int(f.get("ctx_window") or 0),
                                 "web": f.get("web", "")})
                    msg = "已添加"
                elif act == "add_local":
                    port = int(f.get("port") or 8080)
                    _ai.svc_add({"name": f.get("name", "")[:30], "kind": "local",
                                 "stype": f.get("stype", "chat"),
                                 "base": "http://127.0.0.1:%d/v1" % port,
                                 "model": os.path.splitext(os.path.basename(
                                     f.get("model_path", "")))[0] or "local",
                                 "ctx_window": int(f.get("ctx") or 4096),
                                 "local": json.dumps({
                                     "bin": f.get("bin", "").strip(),
                                     "model": f.get("model_path", "").strip(),
                                     "port": port, "ctx": int(f.get("ctx") or 4096),
                                     "ngl": f.get("ngl", "").strip(),
                                     "np": int(f.get("np") or 2),
                                     "args": f.get("args", "").strip()[:200],
                                     "auto_start": 1 if f.get("auto_start") else 0},
                                     ensure_ascii=False)})
                    msg = "已添加"
                elif act == "upd_online":
                    sid = int(f["id"])
                    s = _ai.svc_get(sid) or {}
                    d = {"name": f.get("name", s.get("name", ""))[:30],
                         "base": f.get("base", s.get("base", "")),
                         "model": f.get("model", s.get("model", "")),
                         "ctx_window": int(f.get("ctx_window") or 0),
                         "web": f.get("web", "")}
                    if f.get("api_key", "").strip():
                        d["api_key"] = f["api_key"].strip()[:200]
                    _ai.svc_upd(sid, d)
                    msg = "已保存"
                elif act == "upd_local":
                    sid = int(f["id"])
                    s = _ai.svc_get(sid) or {}
                    c = json.loads(s.get("local") or "{}")
                    port = int(f.get("port") or c.get("port") or 8080)
                    c.update({"bin": f.get("bin", c.get("bin", "")),
                              "model": f.get("model_path", c.get("model", "")),
                              "port": port, "ctx": int(f.get("ctx") or c.get("ctx") or 4096),
                              "ngl": f.get("ngl", "").strip(),
                              "np": int(f.get("np") or c.get("np") or 2),
                              "args": f.get("args", "").strip()[:200],
                              "auto_start": 1 if f.get("auto_start") else 0})
                    _ai.svc_upd(sid, {"name": f.get("name", s.get("name", ""))[:30],
                                      "stype": f.get("stype", s.get("stype", "chat")),
                                      "base": "http://127.0.0.1:%d/v1" % port,
                                      "ctx_window": c["ctx"],
                                      "local": json.dumps(c, ensure_ascii=False)})
                    msg = "已保存"
                elif act == "del":
                    _la.stop(int(f["id"]), quiet=True)
                    _ai.svc_del(int(f["id"]))
                    msg = "已删除"
                elif act == "toggle":
                    s = _ai.svc_get(int(f["id"]))
                    if s:
                        _ai.svc_upd(s["id"], {"enabled": 0 if s["enabled"] else 1})
                        msg = "已更新"
                elif act == "test":
                    ok, m2 = _ai.svc_test(int(f["id"]))
                    msg = ("测试成功 " if ok else "测试失败 ") + m2
                elif act == "start":
                    _ok, msg = _la.start(int(f["id"]))
                elif act == "stop":
                    _ok, msg = _la.stop(int(f["id"]))
                elif act == "task":
                    _ai.task_set(f["k"], int(f["svc"]))
                    msg = "已保存"
            except Exception:
                plog().exception("AI 资源管理操作失败")
                msg = "操作失败"
        return _ai_page(msg)

    # ---------- 网络 ----------
    @app.route("/admin/dns", methods=["GET", "POST"])
    def admin_dns():
        if not admin_ok():
            return ui.admin_login_page()
        msg = ""
        if request.method == "POST":
            act = request.form.get("act", "")
            if act == "wfdon":
                _ok, msg = wfd.start()
            elif act == "heal":
                _ok, msg = wfd.heal()
            elif act == "wfdoff":
                _ok, msg = wfd.stop()
            elif act == "stophotspot":
                ok, _out = wfd._run_ps1(["-StopHotspot"], timeout=30)
                msg = "热点已停止" if ok else "停止失败"
            elif act == "resetdns":
                ok, _out = wfd._run_ps1(["-ResetDns"], timeout=30)
                msg = "DNS 已重置" if ok else "重置失败"
            elif act == "diag":
                wfd.diag()
                msg = "诊断已生成"
            elif act == "savenet2":
                db.set_setting("relay_portal_ip", request.form.get("portal_ip", "").strip()[:15])
                db.set_setting("auto_nettrace",
                               "1" if request.form.get("auto_trace") == "1" else "0")
                msg = "已保存"
            elif act == "netdev":
                n_ok, errs = 0, []
                for k, v in request.form.items():
                    if k.startswith("dev_") and v in ("hijack", "list", "pass"):
                        try:
                            ok2, m2 = wfd.set_net_dev(k[4:], v)
                        except AttributeError:
                            ok2, m2 = False, "wfd.py 版本过旧"
                        if ok2:
                            n_ok += 1
                        else:
                            errs.append(m2)
                msg = "; ".join(errs) if errs else (
                    "已保存 %d 块网卡" % n_ok if n_ok else "无可保存的网卡")
            elif act == "savehijack":
                db.set_setting("hijack_domains", request.form.get("domains", "")[:2000])
                msg = "名单已保存"
            elif act == "addhijack":
                d = request.form.get("d", "").strip().lower()
                if d:
                    cur = db.get_setting("hijack_domains", "")
                    if d not in cur:
                        db.set_setting("hijack_domains", (cur + "\n" + d).strip())
                    msg = "已加入 %s" % d
            elif act == "nettrace":
                secs = 30 if request.form.get("short") else 60
                from .network import nettrace
                if nettrace.last().get("running"):
                    msg = "取证进行中"
                else:
                    threading.Thread(target=nettrace.run, args=(secs, "manual"),
                                     daemon=True).start()
                    msg = "抓包中(%ds)" % secs
            elif act == "killproxy":
                v = "1" if request.form.get("v") == "1" else "0"
                db.set_setting("kill_dns_proxy", v)
                wfd._fw_clear()
                wfd._fw_sync()
                msg = "L10 %s" % ("开启" if v == "1" else "关闭")
            elif act == "failopen":
                v = "1" if request.form.get("v") == "1" else "0"
                db.set_setting("dns_failopen", v)
                msg = "直通已开启" if v == "1" else "直通已关闭"
            elif act == "cleanaddr":
                _ok, msg = wfd.clean_address(request.form.get("ip", ""),
                                             request.form.get("if", ""))
        st = wfd.status()
        failopen = db.get_setting("dns_failopen", "0") == "1"
        st_map = {"running": ("green", "运行中"), "partial": ("orange", "部分就绪"),
                  "stopped": ("red", "已停止")}
        st_chip, st_text = st_map.get(st.get("state", "stopped"), ("red", "未知"))
        dns_chip, dns_text = _DNS_TXT.get(st.get("dns", "no-dhcp"), ("red", "未知"))
        logrows = ""
        for ts, ip, host, hij in reversed(dns_server.dns_log_snapshot()):
            logrows += ("<tr><td class='tip'>%s</td><td>%s</td><td>%s</td>"
                        "<td><span class='chip %s'>%s</span></td>"
                        "<td><form method='post' action='/admin/dns' style='display:inline'>"
                        "<input type='hidden' name='act' value='addhijack'>"
                        "<input type='hidden' name='d' value='%s'>"
                        "<button class='mini'>劫持</button></form></td></tr>"
                        % (time.strftime("%H:%M:%S", time.localtime(ts)), esc(ip),
                           esc(host[:40]), "red" if hij else "green",
                           "劫持" if hij else "转发", esc(host)))
        snap = dns_server.stats_snapshot()
        domrows = "".join("<tr><td>%s</td><td>%d</td><td>%d</td></tr>" % (esc(d), n, h)
                          for d, n, h in snap["domains"])
        clirows = "".join("<tr><td>%s</td><td>%d</td><td>%d</td></tr>" % (esc(c), n, h)
                          for c, n, h in snap["clients"])
        macs = _clients(st.get("go_ip"))
        mrows = "".join("<tr><td>%s</td><td>%s</td></tr>" % (esc(a), esc(b))
                        for a, b in macs)
        orows = "".join("<tr><td>%s</td><td>%s</td><td class='%s'>%s</td></tr>"
                        % (esc(d), esc(ip), "tip" if s != "ok" else "", esc(s))
                        for d, ip, s in _probe_outbound())
        trace_state, trace_list = _trace_rows(st)
        exrows = ""
        for e in (st.get("extras") or []):
            exrows += ("<tr><td>%s</td><td>%s(ifIndex=%s)</td>"
                       "<td><form method='post' action='/admin/dns' style='display:inline'>"
                       "<input type='hidden' name='act' value='cleanaddr'>"
                       "<input type='hidden' name='ip' value='%s'>"
                       "<input type='hidden' name='if' value='%s'>"
                       "<button class='mini'>清理</button></form></td></tr>"
                       % (esc(e["ip"]), esc(e["alias"]), esc(str(e["if"])),
                          esc(e["ip"]), esc(str(e["if"]))))
        body = (ui.back_btn("/admin")
                + ("<p class='err'>%s</p>" % esc(msg) if msg else "")
                + "".join("<p class='err'>%s</p>" % esc(a) for a in (st.get("alerts") or []))
                + "<h3>网络</h3>"
                + ("<p>状态 <span class='chip %s'>%s</span> · DNS <span class='chip %s'>%s %s</span>"
                   " · 热点 %s · L10 %s%s</p>"
                   % (st_chip, st_text, dns_chip, dns_text, esc(st.get("dns_ans") or ""),
                      "开" if st.get("hotspot") else "关",
                      "开" if st.get("kill") else "关",
                      " · <span class='chip red'>直通</span>" if failopen else ""))
                + ("<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='wfdon'>"
                   "<button class='mini'>启动链路</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='wfdoff'>"
                   "<button class='mini'>停止链路</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='heal'>"
                   "<button class='mini'>自愈</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='killproxy'>"
                   "<input type='hidden' name='v' value='%s'>"
                   "<button class='mini'>L10 %s</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='failopen'>"
                   "<input type='hidden' name='v' value='%s'>"
                   "<button class='mini'>%s</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='stophotspot'>"
                   "<button class='mini'>停止热点</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='resetdns'>"
                   "<button class='mini'>重置 DNS</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='diag'>"
                   "<button class='mini'>诊断</button></form>"
                   % ("0" if st.get("kill") else "1", "关闭" if st.get("kill") else "开启",
                      "0" if failopen else "1", "恢复劫持" if failopen else "全局直通"))
                + "<h4>网络适配器</h4>"
                + "<form method='post' action='/admin/dns'>"
                + "<input type='hidden' name='act' value='netdev'>"
                + "<table><tr><th>适配器</th><th>角色</th><th>地址</th><th>本机 DNS</th>"
                  "<th>该网段策略</th><th>状态</th></tr>"
                + _adapter_rows(st) + "</table>"
                + "<p><button class='mini'>保存策略</button></p></form>"
                + "<h4>网络</h4>"
                + "<table><tr><th>地址/网卡</th><th>DNS</th><th>策略</th>"
                  "<th>活跃度</th><th>健康</th><th>门户</th></tr>"
                + _net_cards(st) + "</table>"
                + ("<h4>NetTrace</h4><p class='tip'>自动 %s · 上次 %s</p>"
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='nettrace'>"
                   "<button class='mini'>抓包 60s</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='nettrace'>"
                   "<input type='hidden' name='short' value='1'>"
                   "<button class='mini'>抓包 30s</button></form>"
                   "<form method='post' action='/admin/dns'>"
                   "<input type='hidden' name='act' value='savenet2'>"
                   "<p>自动抓包 <label><input type='checkbox' name='auto_trace' value='1'%s></label>"
                   " · 门户地址 <input name='portal_ip' value='%s' placeholder='自动' "
                   "style='width:140px;padding:6px'>"
                   "<button class='mini'>保存</button></p></form>"
                   % ("开" if st.get("auto_trace") else "关", trace_state,
                      " checked" if st.get("auto_trace") else "",
                      esc(db.get_setting("relay_portal_ip", ""))))
                + "<p class='tip'>取证包</p>" + (trace_list or "<p class='tip'>无</p>")
                + (("<h4>非门户地址</h4><table><tr><th>address</th><th>网卡</th><th></th></tr>"
                    + exrows + "</table>") if exrows else "")
                + ("<h4>劫持名单</h4>"
                   "<form method='post' action='/admin/dns'>"
                   "<input type='hidden' name='act' value='savehijack'>"
                   "<textarea name='domains' rows='4' placeholder='每行一个域名'>%s</textarea>"
                   "<button class='mini'>保存</button></form>"
                   % esc(db.get_setting("hijack_domains", "")))
                + "<h4>DNS 统计</h4>"
                + "<table><tr><th>域名</th><th>查询</th><th>劫持</th></tr>"
                + (domrows or "<tr><td colspan='3' class='tip'>无</td></tr>") + "</table>"
                + "<table><tr><th>来源</th><th>查询</th><th>劫持</th></tr>"
                + (clirows or "<tr><td colspan='3' class='tip'>无</td></tr>") + "</table>"
                + "<h4>DNS 查询</h4>"
                + "<table><tr><th>时间</th><th>来源</th><th>域名</th><th>状态</th><th></th></tr>"
                + (logrows or "<tr><td colspan='5' class='tip'>无</td></tr>") + "</table>"
                + "<h4>客户端(%d)</h4>" % len(macs)
                + "<table><tr><th>IP</th><th>MAC</th></tr>"
                + (mrows or "<tr><td colspan='2' class='tip'>无</td></tr>") + "</table>"
                + "<h4>出站连通</h4>"
                + "<table><tr><th>域名</th><th>解析</th><th>状态</th></tr>" + orows + "</table>"
                + "<p class='tip'><a href='/admin'>返回管理中心</a></p>")
        return ui.shell("网络", body)

    @app.route("/admin/nettrace_dl")
    def admin_nettrace_dl():
        if not admin_ok():
            return ui.admin_login_page()
        f = request.args.get("f", "")
        if not re.match(r"^nettrace_\d{8}_\d{6}\.zip$", f):
            return "bad name", 400
        p = os.path.join(config.DIR_LOG, "main", f)
        if not os.path.exists(p):
            p = os.path.join(config.DIR_LOG, f)
        if not os.path.exists(p):
            return "not found", 404
        try:
            return send_file(p, as_attachment=True, download_name=f)
        except TypeError:
            return send_file(p, as_attachment=True, attachment_filename=f)
