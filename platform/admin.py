# -*- coding: utf-8 -*-
import re
import subprocess
import time
from datetime import datetime
from html import escape as esc
from flask import make_response, redirect, request
from . import config, db, loader, autostart
from .config import _NOWIN
from .session import admin_ok, admin_token
from . import ui
from .logsetup import main as plog
from .network import wfd, dns_server


def _accounts_rows():
    rows = db.dbq(db.COMMON_DB, "SELECT username, device_id FROM accounts "
                                "ORDER BY username LIMIT 200")
    out = ""
    for un, dev in rows:
        out += ("<tr><td>%s</td><td class='tip'>%s</td>"
                "<td><form method='post' action='/admin/users' style='display:inline'>"
                "<input type='hidden' name='act' value='changepass'>"
                "<input type='hidden' name='u' value='%s'>"
                "<input name='p' type='password' placeholder='新密码' "
                "style='width:110px;display:inline-block;padding:4px'>"
                "<button class='mini'>改密</button></form> "
                "<form method='post' action='/admin/users' style='display:inline'>"
                "<input type='hidden' name='act' value='resetbind'>"
                "<input type='hidden' name='u' value='%s'>"
                "<button class='mini'>重置绑定</button></form> "
                "<form method='post' action='/admin/users' style='display:inline'>"
                "<input type='hidden' name='act' value='del'>"
                "<input type='hidden' name='u' value='%s'>"
                "<button class='mini'>删</button></form></td></tr>"
                % (esc(un), esc((dev or "")[:14]), esc(un), esc(un), esc(un)))
    return out


def _general():
    ai_set = "已配置" if db.get_setting("ai_api_key", "") else "未配置"
    asu = autostart.enabled()
    model = db.get_setting("ai_model", "glm-4-flash")
    conn = []
    for k, dflt in (("threads", config.HTTP_THREADS), ("connection_limit", 1024),
                    ("channel_timeout", 120), ("backlog", 2048)):
        try:
            conn.append(int(db.get_setting("srv_" + k, "") or dflt))
        except (TypeError, ValueError):
            conn.append(dflt)
    cl, ccl, cct, cbk = conn
    return ("<h4>AI 服务</h4>"
            "<form method='post' action='/admin/aikey'>"
            "<input name='ai_api_key' type='password' placeholder='GLM API Key'>"
            "<input name='ai_model' value='%s' placeholder='模型名'>"
            "<button class='mini'>保存</button></form>"
            "<p class='tip'>Key:%s · 模型:%s</p>"
            % (esc(model), ai_set, esc(model))
            + "<h4>开机自启</h4>"
              "<p><span class='chip %s'>%s</span> "
              "<form method='post' action='/admin/autostart' style='display:inline'>"
              "<input type='hidden' name='v' value='0'>"
              "<button class='mini'>关闭</button></form> "
              "<form method='post' action='/admin/autostart' style='display:inline'>"
              "<input type='hidden' name='v' value='1'>"
              "<button class='mini'>开启</button></form></p>"
            % ("green" if asu else "red", "开启" if asu else "关闭")
            + "<h4>连接性能（waitress 启动参数，重启后生效）</h4>"
              "<form method='post' action='/admin/conn'>"
              "<p>线程数 <input name='threads' type='number' min='1' max='256' value='%d' "
              "style='width:70px;display:inline-block;padding:6px'> "
              "连接上限 <input name='connection_limit' type='number' min='16' value='%d' "
              "style='width:90px;display:inline-block;padding:6px'> "
              "超时(秒) <input name='channel_timeout' type='number' min='30' value='%d' "
              "style='width:70px;display:inline-block;padding:6px'> "
              "backlog <input name='backlog' type='number' min='64' value='%d' "
              "style='width:90px;display:inline-block;padding:6px'> "
              "<button class='mini'>保存</button></p></form>"
              "<p class='tip'>默认 %d / 1024 / 120 / 2048。多台平板同时登录出现卡顿或"
              "连接被断开时可上调线程数与连接上限。</p>"
            % (cl, ccl, cct, cbk, config.HTTP_THREADS)
            + "<h4>账号</h4>"
              "<form method='post' action='/admin/users'>"
              "<input type='hidden' name='act' value='add'>"
              "<input name='u' placeholder='账号'><input name='p' placeholder='密码'>"
              "<button class='mini'>添加</button></form>"
              "<form method='post' action='/admin/users'>"
              "<input type='hidden' name='act' value='bulk'>"
              "<textarea name='bulk' rows='4' placeholder='批量导入:每行「账号 密码」'></textarea>"
              "<button class='mini'>批量导入</button></form>"
              "<table><tr><th>账号</th><th>设备</th><th>操作</th></tr>"
            + _accounts_rows() + "</table>"
            + "<h4>维护</h4><p>"
              "<a class='btn2' href='/admin/dns'>网络</a> "
              "<form method='post' action='/admin/users' style='display:inline'>"
              "<input type='hidden' name='act' value='clearhold'>"
              "<button class='mini' style='background:#dc2626'>清空 Hold 数据</button></form> "
              "<a class='btn2' href='/logout'>退出管理</a></p>")


def _apps_tab():
    rows = ""
    for m in loader.APPS:
        if m["status"] == "ok":
            chip = "<span class='chip green'>正常</span>"
        else:
            chip = "<span class='chip red'>失败</span>"
        detail = ""
        if m["status"] != "ok":
            pre = esc((m["trace"] or m["err"] or "")[-900:])
            detail = ("<pre style='background:#fff;border:1px solid #e2e8f0;"
                      "border-radius:8px;padding:8px;font-size:12px;"
                      "white-space:pre-wrap'>%s</pre>" % pre)
        rows += ("<tr><td>%s</td><td>%s<br><span class='tip'>%s</span></td>"
                 "<td class='tip'>%s</td><td class='tip'>%s</td></tr>"
                 % (chip, esc(m["name"]), esc(m["key"]),
                    esc(m["version"] or "-"), esc(m["err"] or m["data_dir"])))
        if m["status"] != "ok":
            rows += "<tr><td></td><td colspan='3'>%s</td></tr>" % detail
    return ("<p class='tip'>apps.json:%s</p>"
            "<table><tr><th>状态</th><th>App</th><th>版本</th><th>加载信息</th></tr>%s</table>"
            % (esc("、".join(str(x) for x in _names())), rows))


def _names():
    from .loader import _read_names
    return _read_names()


def _clients(gip):
    if not gip:
        return []
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, timeout=6,
                             creationflags=_NOWIN).stdout
        txt = out.decode("gbk", "ignore")
    except Exception:
        return []
    net = ".".join(gip.split(".")[:3])
    rows = []
    for line in txt.splitlines():
        m = re.search(r"(%s\.\d+)\s+((?:[0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2})"
                      % re.escape(net), line)
        if m:
            rows.append((m.group(1), m.group(2).replace("-", ":").lower()))
    return rows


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
        tabs = [("general", "通用"), ("schedule", "时间管理"), ("apps", "App 加载")] + \
            [(m["key"], m["admin_title"]) for m in loader.ok_apps()]
        if tab not in [t[0] for t in tabs]:
            tab = "general"
        bar = "<div class='tabs'>" + "".join(
            "<a class='%s' href='/admin?tab=%s'>%s</a>"
            % ("on" if t[0] == tab else "", t[0], esc(t[1])) for t in tabs) + "</div>"
        if tab == "general":
            content = _general()
        elif tab == "schedule":
            content = ("<iframe src='/admin/schedule' style='width:100%;height:78vh;"
                       "border:0;border-radius:10px;background:#fff'></iframe>")
        elif tab == "apps":
            content = _apps_tab()
        else:
            meta = next(m for m in loader.ok_apps() if m["key"] == tab)
            content = ("<iframe src='%s' style='width:100%%;height:78vh;border:0;"
                       "border-radius:10px;background:#fff'></iframe>" % esc(meta["admin_path"]))
        return ui.shell("管理", ui.back_btn("/home") + "<h3>管理中心</h3>" + bar + content
                        + ui.FOOTER)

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
                u = request.form.get("u", "").strip()
                db.dbq(db.COMMON_DB, "UPDATE accounts SET device_id='' WHERE username=?", (u,))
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
                               (parts[0], parts[1], datetime.now().strftime("%Y-%m-%d %H:%M")))
                        n += 1
                plog().info("批量导入 %d 账号", n)
            elif act == "clearhold":
                db.dbq(db.COMMON_DB, "UPDATE accounts SET last_url='', last_loc='', "
                                     "last_loc_ts=0, hold_key=''")
                db.dbq(db.COMMON_DB, "DELETE FROM locs")
                db.ip_session_clear()
        except Exception:
            plog().exception("admin_users 失败")
        return redirect("/admin", 302)

    @app.route("/admin/aikey", methods=["POST"])
    def admin_aikey():
        if not admin_ok():
            return ui.admin_login_page()
        k = request.form.get("ai_api_key", "").strip()
        m = request.form.get("ai_model", "").strip()
        if k:
            db.set_setting("ai_api_key", k[:200])
        if m:
            db.set_setting("ai_model", m[:60])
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
        n = 0
        for k, lo in (("threads", 1), ("connection_limit", 16),
                      ("channel_timeout", 30), ("backlog", 64)):
            try:
                v = int(request.form.get(k, ""))
                if v >= lo:
                    db.set_setting("srv_" + k, v)
                    n += 1
            except (TypeError, ValueError):
                pass
        plog().info("连接性能已保存 %d 项(重启后生效)", n)
        return redirect("/admin", 302)

    @app.route("/admin/dns", methods=["GET", "POST"])
    def admin_dns():
        if not admin_ok():
            return ui.admin_login_page()
        msg = ""
        if request.method == "POST":
            act = request.form.get("act", "")
            if act == "wfdon":
                _ok, msg = wfd.start()
            elif act == "wfdoff":
                _ok, msg = wfd.stop()
            elif act == "savenet":
                s = request.form.get("ssid", "").strip() or config.WFD_SSID_DEFAULT
                if not s.lower().startswith("direct-"):
                    s = "DIRECT-" + s
                p = request.form.get("pass", "").strip() or config.WFD_PASS_DEFAULT
                if len(p) < 8:
                    msg = "密码至少 8 字符,未保存"
                else:
                    db.set_setting("relay_go_ssid", s[:32])
                    db.set_setting("relay_go_pass", p[:63])
                    msg = "已保存,重启网络后生效"
            elif act == "mode":
                m = request.form.get("mode", "probe")
                if m in ("probe", "hijack", "pass"):
                    db.set_setting("dns_mode", m)
                    msg = "DNS 模式:%s" % m
            elif act == "savehijack":
                db.set_setting("hijack_domains", request.form.get("domains", "")[:2000])
                msg = "已保存"
            elif act == "addhijack":
                d = request.form.get("d", "").strip().lower()
                if d:
                    cur = db.get_setting("hijack_domains", "")
                    if d not in cur:
                        db.set_setting("hijack_domains", (cur + "\n" + d).strip())
                        msg = "已加入:%s" % d
        st = wfd.status()
        mode = dns_server.dns_mode()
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
        macs = _clients(st["ip"])
        mrows = "".join("<tr><td>%s</td><td>%s</td></tr>" % (esc(a), esc(b)) for a, b in macs)
        orows = "".join("<tr><td>%s</td><td>%s</td><td class='%s'>%s</td></tr>"
                        % (esc(d), esc(ip), "tip" if s != "ok" else "chip", esc(s))
                        for d, ip, s in _probe_outbound())
        body = (ui.back_btn("/admin") + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
                + "<h3>网络</h3>"
                + ("<h4>Relay 直连网络</h4>"
                   "<p><span class='chip %s'>%s</span> · SSID:%s · GO IP:%s</p>"
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='wfdon'>"
                   "<button class='mini'>启动</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='wfdoff'>"
                   "<button class='mini'>停止</button></form></p>"
                   "<form method='post' action='/admin/dns'>"
                   "<input type='hidden' name='act' value='savenet'>"
                   "<input name='ssid' value='%s' placeholder='SSID'>"
                   "<input name='pass' type='password' value='%s' placeholder='密码(≥8位)'>"
                   "<button class='mini'>保存</button></form>"
                   "<p class='tip'>组网需 10~40 秒。客户端 DNS 自动指向本机,连接后自动弹出门户。</p>"
                   % ("green" if st["run"] else "red", "运行中" if st["run"] else "已停止",
                      esc(st["ssid"]), esc(st["ip"] or "待组网"), esc(st["ssid"]),
                      esc(db.get_setting("relay_go_pass", "") or "")))
                + ("<h4>DNS</h4>"
                   "<p>劫持仅对 Relay 网络客户端生效,教师机不受影响。</p>"
                   "<form method='post' action='/admin/dns'>"
                   "<input type='hidden' name='act' value='mode'>"
                   "<select name='mode' style='width:100%%;padding:10px'>"
                   "<option value='probe' %s>probe(探测/名单)</option>"
                   "<option value='hijack' %s>hijack(全部)</option>"
                   "<option value='pass' %s>pass(转发)</option>"
                   "</select><button class='mini'>切换</button></form>"
                   "<form method='post' action='/admin/dns'>"
                   "<input type='hidden' name='act' value='savehijack'>"
                   "<textarea name='domains' rows='4' placeholder='自定义劫持域名,每行一个'></textarea>"
                   "<button class='mini'>保存</button></form>"
                   % ("selected" if mode == "probe" else "",
                      "selected" if mode == "hijack" else "",
                      "selected" if mode == "pass" else ""))
                + "<h4>DNS 查询</h4>"
                  "<table><tr><th>时间</th><th>来源</th><th>域名</th><th>状态</th><th></th></tr>"
                + (logrows or "<tr><td colspan='5' class='tip'>暂无</td></tr>")
                + "</table>"
                + ("<h4>客户端(%d)</h4>" % len(macs))
                + "<table><tr><th>IP</th><th>MAC</th></tr>"
                + (mrows or "<tr><td colspan='2' class='tip'>无</td></tr>")
                + "</table>"
                + "<h4>出站连通</h4>"
                  "<table><tr><th>域名</th><th>解析</th><th>状态</th></tr>"
                + orows
                + "</table>"
                + "<p class='tip'><a href='/admin'>返回管理中心</a></p>" + ui.FOOTER)
        return ui.shell("网络", body)

    def _probe_outbound():
        import socket
        res = []
        for d in config.outbound_whitelist:
            try:
                res.append((d, socket.gethostbyname(d), "ok"))
            except Exception as e:
                res.append((d, "", str(e)[:40]))
        return res
