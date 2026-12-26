# -*- coding: utf-8 -*-
"""管理页。/admin/dns 为网络主页:逐网卡策略 + 逐网络状态 + NetTrace 取证 + L10 开关。

本版要点(与新版 wfd.py / dns_server.py 配套):
 * 教师机所有网卡的 DNS 一律不动 —— wfd 不再接管/重设任何网卡 DNS;
 * 劫持策略按网卡设置(dns_net_<ifIndex> = hijack/list/pass),只作用于该网段
   连入的设备(门户地址实例);"网络适配器"表保存,即时生效、无需重启;
 * 全局 dns_mode 已弃用:旧表单提交只给提示,不再写入设置;
 * 127.0.0.1 实例固定"只劫持名单":教师机任何模式下正常上网;
 * 热点网段(ICS 持有 192.168.137.1)按设计"正常上网",显示为 ICS 转发。
"""
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from html import escape as esc
from flask import make_response, redirect, request, send_file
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
    amode = autostart.mode()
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
            "<p><span class='chip %s'>%s</span> <span class='tip'>%s</span> "
            "<form method='post' action='/admin/autostart' style='display:inline'>"
            "<input type='hidden' name='v' value='0'>"
            "<button class='mini'>关闭</button></form> "
            "<form method='post' action='/admin/autostart' style='display:inline'>"
            "<input type='hidden' name='v' value='1'>"
            "<button class='mini'>开启</button></form></p>"
            "<p class='tip'>Relay 以管理员运行时,「开启」会创建最高权限计划任务"
            "(DNS 接管/防火墙完整可用);非管理员运行时只能写 HKCU Run。</p>"
            % ("green" if asu else "red", "开启" if asu else "关闭", esc(amode))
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
            "<button class='mini'>添加</button></form> "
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


_DEV_TXT = {"hijack": "劫持", "list": "名单", "pass": "放行"}
_VIA_TXT = {"instance": "实例", "proxy": "厂商代理", "ics": "ICS 转发", "none": "—"}
_DNS_TXT = {"hijack-ok": "劫持", "forwarded": "转发", "timeout": "超时", "no-dns": "无DNS"}


def _net_cards(st):
    """逐网络状态(实例与探测):地址/DNS/策略/活跃度/健康/门户。"""
    rows = ""
    for n in (st.get("networks") or []):
        chip = "green" if n.get("healthy") else \
               ("orange" if n["dns"] == "forwarded" else "red")
        act = "活跃" if n["active"] else "静默"
        rows += ("<tr><td>%s<br><span class='tip'>%s</span></td>"
                 "<td><span class='chip %s'>%s</span>"
                 "<span class='tip'>(%s)</span></td>"
                 "<td class='tip'>%s</td>"
                 "<td>客户端 %d · 查询 %d · %s</td>"
                 "<td><span class='chip %s'>%s</span></td>"
                 "<td class='%s'>%s</td></tr>"
                 % (esc(n["ip"]), esc(n["alias"]), chip,
                    _DNS_TXT.get(n["dns"], "?"),
                    _VIA_TXT.get(n["via"], n["via"]),
                    _DEV_TXT.get(n.get("dev"), "?"),
                    n["clients"], n["q"], act,
                    "green" if n.get("healthy") else "red",
                    "健康" if n.get("healthy") else "异常",
                    "tip" if n["http"] not in (200, 302) else "chip",
                    "HTTP %s" % n["http"]))
    return rows or ("<tr><td colspan='6' class='tip'>"
                    "无(热点/DIRECT 均未就绪)</td></tr>")


def _adapter_rows(st):
    """网络适配器表:每块有地址的网卡一行;角色运行时识别(不按名字写死)。
    只有"DIRECT 客户端侧 + 持有门户地址"的网卡提供策略下拉;热点行固定正常上网。"""
    role_txt = {"uplink": "上联", "client": "DIRECT 客户端侧",
                "hotspot": "热点", "other": "其它"}
    dev_opt = {"hijack": "劫持(白名单外全部门户)", "list": "仅劫持名单",
               "pass": "放行(正常上网)"}
    nets = {n["ip"]: n for n in (st.get("networks") or [])}
    rows = ""
    for a in (st.get("adapters") or []):
        dns = a.get("dns") or []
        dtxt = ", ".join(dns) if dns else "自动/未配置"
        if "127.0.0.1" in dns:
            dns_cell = "<span class='err'>%s(指向本机,旧版残留!)</span>" % esc(dtxt)
        else:
            dns_cell = "<span class='tip'>%s</span>" % esc(dtxt)
        if a["role"] == "client" and a["portal"]:
            opts = "".join("<option value='%s'%s>%s</option>"
                           % (dv, " selected" if a["dev"] == dv else "", dev_opt[dv])
                           for dv in ("hijack", "list", "pass"))
            dev_cell = ("<select name='dev_%d' style='padding:4px'>%s</select>"
                        % (a["idx"], opts))
        elif a["role"] == "hotspot":
            dev_cell = "<span class='tip'>正常上网(ICS 转发到教师机解析器)</span>"
        else:
            dev_cell = "<span class='tip'>—(无门户实例)</span>"
        n = nets.get(a["ip"])
        if n:
            stat = ("%s/%s/<span class='chip %s'>%s</span>/客户端 %d"
                    % (_DNS_TXT.get(n["dns"], n["dns"]),
                       _VIA_TXT.get(n["via"], n["via"]),
                       "green" if n.get("healthy") else "red",
                       "健康" if n.get("healthy") else "异常",
                       n["clients"]))
        else:
            stat = "<span class='tip'>无实例</span>"
        rows += ("<tr><td>%s<br><span class='tip'>ifIndex=%d</span></td>"
                 "<td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>"
                 % (esc(a["alias"]), a["idx"], role_txt.get(a["role"], a["role"]),
                    esc(a["ip"]), dns_cell, dev_cell, stat))
    return rows or ("<tr><td colspan='6' class='tip'>未发现网卡"
                    "(wfd.py 版本过旧时本表为空,不影响其它功能)</td></tr>")


def _trace_rows(st):
    nt = st.get("nettrace") or {}
    lst = "".join("<p><a href='/admin/nettrace_dl?f=%s'>%s</a></p>"
                  % (esc(f), esc(f)) for f in nt.get("list", []))
    last = nt.get("last") or {}
    state = ("运行中(%s)" % last["reason"]) if last.get("running") else \
            ("完成:" + (last.get("zip") or "(无)")) if last.get("t") else "未运行"
    if last.get("err"):
        state += " <span class='err'>%s</span>" % esc(last["err"])
    return state, lst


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
                       "border-radius:10px;background:#fff'></iframe>"
                       % esc(meta["admin_path"]))
        return ui.shell("管理", ui.back_btn("/home") + "<h3>管理中心</h3>"
                        + bar + content + ui.FOOTER)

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
                db.dbq(db.COMMON_DB, "UPDATE accounts SET device_id='' WHERE username=?",
                       (u,))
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

    @app.route("/admin/nettrace_dl")
    def admin_nettrace_dl():
        if not admin_ok():
            return ui.admin_login_page()
        f = request.args.get("f", "")
        if not re.match(r"^nettrace_\d{8}_\d{6}\.zip$", f):
            return "bad name", 400
        p = os.path.join(config.DIR_LOG, f)
        if not os.path.exists(p):
            return "not found", 404
        try:
            return send_file(p, as_attachment=True, download_name=f)  # Flask >= 2.0
        except TypeError:
            return send_file(p, as_attachment=True, attachment_filename=f)  # Flask < 2.0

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
            elif act == "heal":
                _ok, msg = wfd.heal()
            elif act == "stophotspot":
                ok, out = wfd._run_ps1(["-StopHotspot"], timeout=30)
                msg = "移动热点已停止" if ok else "停止失败(详见日志)"
            elif act == "resetdns":
                ok, out = wfd._run_ps1(["-ResetDns"], timeout=30)
                msg = "DNS 已重置(DHCP)" if ok else "重置失败(详见日志)"
            elif act == "diag":
                wfd.diag()
                msg = "诊断已生成(platform_data/log/net_diag.txt)"
            elif act == "savenet2":
                pip = request.form.get("portal_ip", "").strip()
                db.set_setting("relay_portal_ip", pip[:15] if pip else "")
                db.set_setting("auto_nettrace",
                               "1" if request.form.get("auto_trace") == "1" else "0")
                msg = "设置已保存(门户覆盖=强制包含地址)"
            elif act == "netdev":
                # 逐网卡策略:dev_<ifIndex> = hijack/list/pass,保存即时生效
                n_ok, errs = 0, []
                for k, v in request.form.items():
                    if k.startswith("dev_") and v in ("hijack", "list", "pass"):
                        try:
                            ok2, m2 = wfd.set_net_dev(k[4:], v)
                        except AttributeError:
                            ok2, m2 = False, "wfd.py 版本过旧(缺少 set_net_dev)"
                        if ok2:
                            n_ok += 1
                        else:
                            errs.append(m2)
                if errs:
                    msg = "; ".join(errs)
                elif n_ok:
                    msg = "已保存 %d 块网卡的策略(即时生效,无需重启)" % n_ok
                else:
                    msg = "没有可保存的网卡(无客户端侧门户地址)"
            elif act == "mode":
                msg = "全局 DNS 模式已弃用:请在「网络适配器」表按网卡设置策略"
            elif act == "savehijack":
                db.set_setting("hijack_domains", request.form.get("domains", "")[:2000])
                msg = "劫持名单已保存(即时生效)"
            elif act == "addhijack":
                d = request.form.get("d", "").strip().lower()
                if d:
                    cur = db.get_setting("hijack_domains", "")
                    if d not in cur:
                        db.set_setting("hijack_domains", (cur + "\n" + d).strip())
                    msg = "已加入:%s" % d
            elif act == "nettrace":
                secs = 30 if request.form.get("short") else 60
                from .network import nettrace
                if nettrace.last().get("running"):
                    msg = "已有取证在运行,请稍候刷新"
                else:
                    threading.Thread(target=nettrace.run, args=(secs, "manual"),
                                     daemon=True).start()
                    msg = "抓包已启动(%ds),稍候刷新本页下载" % secs
            elif act == "killproxy":
                v = "1" if request.form.get("v") == "1" else "0"
                db.set_setting("kill_dns_proxy", v)
                wfd._fw_clear()
                wfd._fw_sync()
                msg = "L10 厂商代理阻断:%s" % ("开启" if v == "1" else "关闭")
            elif act == "cleanaddr":
                _ok, msg = wfd.clean_address(request.form.get("ip", ""),
                                             request.form.get("if", ""))
        st = wfd.status()
        _st_map = {"running": ("green", "运行中"), "partial": ("orange", "部分就绪"),
                   "stopped": ("red", "已停止")}
        st_chip, st_text = _st_map.get(st.get("state", "stopped"), ("red", "未知"))
        _dns_map = {"hijack-ok": ("green", "劫持"), "forwarded": ("orange", "转发"),
                    "timeout": ("red", "超时"), "no-dhcp": ("red", "无 DHCP")}
        dns_chip, dns_text = _dns_map.get(st.get("dns", "no-dhcp"), ("red", "未知"))
        logrows = ""
        for ts, ip, host, hij in reversed(dns_server.dns_log_snapshot()):
            logrows += ("<tr><td class='tip'>%s</td><td>%s</td><td>%s</td>"
                        "<td><span class='chip %s'>%s</span></td>"
                        "<td><form method='post' action='/admin/dns' "
                        "style='display:inline'>"
                        "<input type='hidden' name='act' value='addhijack'>"
                        "<input type='hidden' name='d' value='%s'>"
                        "<button class='mini'>劫持</button></form></td></tr>"
                        % (time.strftime("%H:%M:%S", time.localtime(ts)), esc(ip),
                           esc(host[:40]), "red" if hij else "green",
                           "劫持" if hij else "转发", esc(host)))
        macs = _clients(st.get("go_ip"))
        mrows = "".join("<tr><td>%s</td><td>%s</td></tr>" % (esc(a), esc(b))
                        for a, b in macs)
        orows = "".join("<tr><td>%s</td><td>%s</td><td class='%s'>%s</td></tr>"
                        % (esc(d), esc(ip), "tip" if s != "ok" else "chip", esc(s))
                        for d, ip, s in _probe_outbound())
        trace_state, trace_list = _trace_rows(st)
        exrows = ""
        for e in (st.get("extras") or []):
            exrows += ("<tr><td>%s</td><td>%s(ifIndex=%s)</td>"
                       "<td><form method='post' action='/admin/dns' "
                       "style='display:inline'>"
                       "<input type='hidden' name='act' value='cleanaddr'>"
                       "<input type='hidden' name='ip' value='%s'>"
                       "<input type='hidden' name='if' value='%s'>"
                       "<button class='mini'>清理</button></form></td></tr>"
                       % (esc(e["ip"]), esc(e["alias"]), esc(str(e["if"])),
                          esc(e["ip"]), esc(str(e["if"]))))
        body = (ui.back_btn("/admin")
                + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
                + "".join("<p class='err'>告警:%s</p>" % esc(a)
                          for a in (st.get("alerts") or []))
                + "<h3>网络</h3>"
                + ("<p>状态:<span class='chip %s'>%s</span> · DNS(聚合):"
                   "<span class='chip %s'>%s %s</span> · 移动热点:%s · "
                   "策略:按网卡 · L10:%s</p>"
                   % (st_chip, st_text, dns_chip, dns_text,
                      esc(st.get("dns_ans") or ""),
                      "开" if st.get("hotspot") else "关",
                      "<span class='chip green'>阻断厂商代理</span>"
                      if st.get("kill") else "<span class='chip red'>关</span>"))
                + ("<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='wfdon'>"
                   "<button class='mini'>启动链路</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='wfdoff'>"
                   "<button class='mini'>停止链路</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='heal'>"
                   "<button class='mini'>链路自愈</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='killproxy'>"
                   "<input type='hidden' name='v' value='%s'>"
                   "<button class='mini'>L10 %s</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='stophotspot'>"
                   "<button class='mini'>停止热点</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='resetdns'>"
                   "<button class='mini'>重置 DNS</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='diag'>"
                   "<button class='mini'>网络诊断</button></form>"
                   % ("0" if st.get("kill") else "1",
                      "关闭" if st.get("kill") else "开启"))
                + "<h4>网络适配器(教师机网卡 DNS 一律不动;策略只影响该网段连入的设备)</h4>"
                + "<form method='post' action='/admin/dns'>"
                  "<input type='hidden' name='act' value='netdev'>"
                  "<table><tr><th>适配器</th><th>角色</th><th>地址</th>"
                  "<th>教师机自身 DNS(本版不改动)</th><th>该网段设备解析</th>"
                  "<th>状态</th></tr>"
                + _adapter_rows(st)
                + "</table><p><button class='mini'>保存各网卡策略</button> "
                  "<span class='tip'>保存即时生效,无需重启;客户端侧网卡未设置时"
                  "默认劫持;角色为运行时识别,换机/重装后旧设置自动失效</span></p></form>"
                + "<h4>逐网络状态(实例与探测)</h4>"
                  "<table><tr><th>地址/网卡</th><th>DNS</th><th>策略</th>"
                  "<th>活跃度</th><th>健康</th><th>门户</th></tr>"
                + _net_cards(st) + "</table>"
                + ("<h4>NetTrace 取证</h4>"
                   "<p class='tip'>自动抓包(DIRECT 网络出现时):%s · 上次:%s</p>"
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='nettrace'>"
                   "<button class='mini'>抓包 60s</button></form> "
                   "<form method='post' action='/admin/dns' style='display:inline'>"
                   "<input type='hidden' name='act' value='nettrace'>"
                   "<input type='hidden' name='short' value='1'>"
                   "<button class='mini'>抓包 30s</button></form> "
                   "<form method='post' action='/admin/dns'>"
                   "<input type='hidden' name='act' value='savenet2'>"
                   "<p style='margin-top:8px'>自动抓包"
                   "<label class='chk'><input type='checkbox' name='auto_trace' "
                   "value='1'%s></label> · 门户地址强制包含"
                   "<input name='portal_ip' value='%s' placeholder='自动' "
                   "style='width:140px;display:inline-block;padding:6px'>"
                   "<button class='mini'>保存设置</button></p></form>"
                   % ("开" if st.get("auto_trace") else "关", trace_state,
                      " checked" if st.get("auto_trace") else "",
                      esc(db.get_setting("relay_portal_ip", ""))))
                + "<p class='tip'>取证包(判定 A/B/C 的依据:DHCP DNS 选项/"
                  "实例计数对比/抓包差值):</p>"
                + (trace_list or "<p class='tip'>尚无</p>")
                + ("<h4>非门户地址(可清理,如早期实验残留)</h4>"
                   "<table><tr><th>地址</th><th>网卡</th><th></th></tr>"
                   + exrows + "</table>" if exrows else "")
                + ("<h4>劫持名单(所有网卡策略下恒劫持)</h4>"
                   "<form method='post' action='/admin/dns'>"
                   "<input type='hidden' name='act' value='savehijack'>"
                   "<textarea name='domains' rows='4' "
                   "placeholder='自定义劫持域名,每行一个'>%s</textarea>"
                   "<button class='mini'>保存名单</button></form>"
                   "<p class='tip'>127.0.0.1 实例(教师机/代理转发共用)只劫持:"
                   "本名单 ∪ 探测名单 ∪ 移动端门户探测域,其余转发——"
                   "教师机任何模式下正常上网。门户地址实例按各网卡策略应答。"
                   "探测名单:%s</p>"
                   % (esc(db.get_setting("hijack_domains", "")),
                      esc("、".join(getattr(config, "PROBE_HOSTS", ()) or ()))))
                + "<h4>DNS 查询</h4><table><tr><th>时间</th><th>来源</th>"
                  "<th>域名</th><th>状态</th><th></th></tr>"
                + (logrows or "<tr><td colspan='5' class='tip'>暂无</td></tr>")
                + "</table>"
                + ("<h4>客户端(%d)</h4>" % len(macs))
                + "<table><tr><th>IP</th><th>MAC</th></tr>"
                + (mrows or "<tr><td colspan='2' class='tip'>无</td></tr>")
                + "</table>"
                + "<h4>出站连通</h4><table><tr><th>域名</th><th>解析</th>"
                  "<th>状态</th></tr>" + orows + "</table>"
                + "<p class='tip'><a href='/admin'>返回管理中心</a></p>"
                + ui.FOOTER)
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
