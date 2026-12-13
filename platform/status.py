# -*- coding: utf-8 -*-
"""Relay 公共网络状态页(类 GitHub Status)。

位置: relay/platform/status.py

路由:
    /status       用户态 HTML 状态页(无需登录,平板/教师机均可访问)
    /status.json  同一快照的 JSON 输出(供脚本/第三方探测)

设计原则:
    - 只读展示,除 arp/解析探测外不做任何网络修改;
    - 数据来源与 /admin/dns 完全一致:
        wfd.status()          端到端 DNS 探测(hijack-ok/forwarded/timeout/no-dhcp)
        dns_server.dns_mode() 当前模式
        dns_server.dns_log_snapshot() 近期查询
        出站白名单解析        NRPT 绕行是否生效(解析到 192.168.137.x 即未生效)
    - 组件分级 ok/warn/down,汇总为整体横幅(全绿/部分异常/服务中断);
    - 页面 12 秒自动刷新,适合投在教室大屏。

整体横幅规则:
    down 仅当 DNS 链路 timeout(新客户端将无法弹门户);
    warn 当劫持被关闭(forwarded)或出站部分不可达等;
    其余全绿。

接入(共 3 处,见文末说明):
    1) relay/platform/__init__.py create_app() 中注册;
    2) hold/schedule 闸门放行名单加入 /status 与 /status.json;
    3) (可选)管理页 /admin/dns 加入口链接。
"""
import re
import socket
import subprocess
import time

from flask import jsonify

from . import config, db, ui
from .config import _NOWIN
from .logsetup import main as plog
from .network import wfd, dns_server

_START_TS = time.time()      # 模块导入≈进程启动(create_app 时加载)
_REFRESH_SEC = 12
_LOG_RECENT = 10

_STATE_CLS = {"ok": "green", "warn": "orange", "down": "red"}

_BANNER_TEXT = {"ok": "全部系统正常", "warn": "部分系统异常", "down": "服务中断"}
_BANNER_SUB = {
    "ok": "Relay 网络各组件运行正常,客户端连接后应自动弹出门户。",
    "warn": "存在需要关注的组件(见下),功能可能部分可用。",
    "down": "检测到关键组件故障,新客户端可能无法弹出门户。",
}

_STYLE = (
    "<style>"
    ".st-banner{border-radius:14px;padding:20px 22px;margin:0 0 14px;color:#fff}"
    ".st-banner.ok{background:#1a7f37}.st-banner.warn{background:#9a6700}"
    ".st-banner.down{background:#cf222e}"
    ".st-bt{font-size:20px;font-weight:700}"
    ".st-bs{font-size:13px;opacity:.92;margin-top:4px}"
    ".st-card{background:#fff;border:1px solid #e2e8f0;border-radius:12px;"
    "padding:6px 14px;margin-bottom:14px}"
    ".st-row{display:flex;align-items:center;gap:10px;padding:12px 2px;"
    "border-bottom:1px solid #eaecef}"
    ".st-row:last-child{border-bottom:0}"
    ".st-dot{width:10px;height:10px;border-radius:50%;flex:none}"
    ".st-dot.ok{background:#1a7f37}.st-dot.warn{background:#9a6700}"
    ".st-dot.down{background:#cf222e}"
    ".st-name{flex:1;min-width:0}"
    ".st-detail{font-size:12px;color:#6a737d;margin-top:2px}"
    ".st-meta{font-size:12px;color:#6a737d}"
    "</style>"
)


# ------------------------------------------------------------
# 数据采集
# ------------------------------------------------------------
def _portal_ip():
    return (db.get_setting("relay_portal_ip", "") or "192.168.137.1").strip()


def _ssid():
    return db.get_setting("relay_go_ssid",
                          getattr(config, "WFD_SSID_DEFAULT", "DIRECT-73D7"))


def _uptime_text():
    s = int(time.time() - _START_TS)
    h, rem = divmod(max(s, 0), 3600)
    m = rem // 60
    if h:
        return "%d 小时 %02d 分" % (h, m)
    return "%d 分钟" % max(m, 1)


def _client_count(gip):
    """热点/GO 网段在线客户端数(arp 表去重)。"""
    if not gip:
        return 0
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, timeout=6,
                             creationflags=_NOWIN).stdout
        txt = out.decode("gbk", "ignore")
    except Exception:
        return 0
    net = ".".join(str(gip).split(".")[:3])
    pat = re.compile(r"(%s\.\d+)\s+((?:[0-9a-fA-F]{2}[-:]){5}[0-9a-fA-F]{2})"
                     % re.escape(net))
    ips = set()
    for line in txt.splitlines():
        m = pat.search(line)
        if m:
            ips.add(m.group(1))
    return len(ips)


def _outbound():
    """出站白名单解析。解析到门户网段 = 本机也被劫持(NRPT 绕行未生效)。"""
    pip = _portal_ip()
    res = []
    for d in config.outbound_whitelist:
        try:
            ip = socket.gethostbyname(d)
            if ip == pip or ip.startswith("192.168.137."):
                res.append((d, ip, "bypass"))
            else:
                res.append((d, ip, "ok"))
        except Exception as e:
            res.append((d, "", str(e)[:40]))
    return res


def snapshot():
    """状态快照:HTML 与 JSON 共用同一份数据。"""
    st = wfd.status()
    mode = dns_server.dns_mode()
    dns_link = st.get("dns", "no-dhcp")
    go_state = st.get("state", "stopped")
    go_ip = st.get("go_ip")
    hotspot = bool(st.get("hotspot"))
    clients = _client_count(go_ip)
    outbound = _outbound()

    comps = []

    # 1 门户 Web 服务:页面能渲染即为活证
    comps.append({
        "name": "门户 Web 服务",
        "state": "ok",
        "text": "运行中",
        "detail": "Relay %s · 端口 %s"
                  % (getattr(config, "RELAY_VERSION", ""), config.HTTP_PORT),
    })

    # 2 DNS 解析链路(客户端视角,端到端;整体横幅的主驱动)
    dns_map = {
        "hijack-ok": ("ok", "劫持生效",
                      "模式 %s · 探测解析 → %s"
                      % (mode, st.get("dns_ans") or _portal_ip())),
        "forwarded": ("warn", "转发中(未劫持)",
                      "模式 %s · 探测域名解析到真实地址,检查 DNS 模式/接管开关"
                      % mode),
        "timeout": ("down", "无响应",
                    "53 端口探测超时,检查 DNS 服务与防火墙 53 规则"),
        "no-dhcp": ("warn", "等待网络就绪",
                    "直连网络尚未获得网关 IP"),
    }
    s, t, d = dns_map.get(dns_link, ("warn", "未知状态", str(dns_link)))
    comps.append({"name": "DNS 解析链路", "state": s, "text": t, "detail": d})

    # 3 直连网络(stopped 不算故障:热点方案属正常路径)
    if go_state == "running":
        comps.append({"name": "直连网络", "state": "ok", "text": "运行中",
                      "detail": "%s · 网关 %s · 在线客户端 %d"
                                % (_ssid(), go_ip or "-", clients)})
    elif go_state == "partial":
        comps.append({"name": "直连网络", "state": "warn", "text": "部分就绪",
                      "detail": "网关 %s · 客户端 %d" % (go_ip or "-", clients)})
    else:
        comps.append({"name": "直连网络", "state": "ok", "text": "未运行",
                      "detail": "未检测到 DIRECT 承载(如使用移动热点方案属正常)"})

    # 4 出站 API(AI 网关)
    ok_n = sum(1 for _, _, x in outbound if x == "ok")
    bp_n = sum(1 for _, _, x in outbound if x == "bypass")
    if outbound and ok_n == len(outbound):
        c_state, c_text = "ok", "全部连通"
    elif ok_n > 0:
        c_state, c_text = "warn", "部分不可达"
    else:
        c_state, c_text = "warn", "不可达(平台离线功能可用)"
    c_detail = "AI/NTP 白名单 %d 个域名" % len(outbound)
    if bp_n:
        c_detail += " · %d 个被本机劫持(NRPT 绕行未生效,教师机出站受影响)" % bp_n
    comps.append({"name": "出站 API(AI 网关)", "state": c_state,
                  "text": c_text, "detail": c_detail})

    # 5 移动热点(信息项,不参与整体告警)
    comps.append({
        "name": "移动热点",
        "state": "ok",
        "text": "运行中" if hotspot else "已停止",
        "detail": "运行时会占用 GO 槽位与连接上限;承载 DIRECT 时建议停止",
    })

    snap_log = dns_server.dns_log_snapshot()
    hij = sum(1 for *_, h in snap_log if h)
    queries = {"total": len(snap_log), "hijacked": hij,
               "forwarded": len(snap_log) - hij}

    states = [c["state"] for c in comps]
    overall = "down" if "down" in states else \
              ("warn" if "warn" in states else "ok")

    return {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "overall": overall,
        "uptime_s": int(time.time() - _START_TS),
        "uptime": _uptime_text(),
        "components": comps,
        "dns_mode": mode,
        "dns_link": dns_link,
        "go_state": go_state,
        "go_ip": go_ip,
        "ssid": _ssid(),
        "clients": clients,
        "hotspot": hotspot,
        "outbound": [{"domain": d0, "ip": ip, "status": s0}
                     for d0, ip, s0 in outbound],
        "queries": queries,
        "recent": [{"ts": ts, "src": src, "domain": dm, "hijack": bool(h)}
                   for ts, src, dm, h in list(reversed(snap_log))[:_LOG_RECENT]],
    }


# ------------------------------------------------------------
# HTML 渲染
# ------------------------------------------------------------
def _row(c):
    return ("<div class='st-row'>"
            "<span class='st-dot %s'></span>"
            "<div class='st-name'>%s<div class='st-detail'>%s</div></div>"
            "<span class='chip %s'>%s</span>"
            "</div>"
            % (c["state"], c["name"], c["detail"],
               _STATE_CLS[c["state"]], c["text"]))


def _activity(snap):
    q = snap["queries"]
    rows = ""
    for e in snap["recent"]:
        rows += ("<tr><td class='tip'>%s</td><td>%s</td><td>%s</td>"
                 "<td><span class='chip %s'>%s</span></td></tr>"
                 % (time.strftime("%H:%M:%S", time.localtime(e["ts"])),
                    e["src"], e["domain"][:40],
                    "red" if e["hijack"] else "green",
                    "劫持" if e["hijack"] else "转发"))
    return ("<h4>查询活动</h4>"
            "<p class='st-meta'>近期 %d 条:劫持 %d · 转发 %d · 显示最近 %d 条</p>"
            "<table><tr><th>时间</th><th>来源</th><th>域名</th><th>处理</th></tr>"
            % (q["total"], q["hijacked"], q["forwarded"], _LOG_RECENT)
            + (rows or "<tr><td colspan='4' class='tip'>暂无查询</td></tr>")
            + "</table>")


def _outbound_html(snap):
    rows = "".join(
        "<tr><td>%s</td><td>%s</td><td><span class='chip %s'>%s</span></td></tr>"
        % (o["domain"], o["ip"] or "-",
           "green" if o["status"] == "ok"
           else ("orange" if o["status"] == "bypass" else "red"),
           {"ok": "连通", "bypass": "被劫持"}.get(o["status"],
                                                 o["status"][:24]))
        for o in snap["outbound"])
    return ("<h4>出站连通</h4>"
            "<table><tr><th>域名</th><th>解析</th><th>状态</th></tr>"
            + (rows or "<tr><td colspan='3' class='tip'>白名单为空</td></tr>")
            + "</table>")


def _page():
    snap = snapshot()
    ov = snap["overall"]
    body = (ui.back_btn("/home")
            + _STYLE
            + ("<div class='st-banner %s'><div class='st-bt'>%s</div>"
               "<div class='st-bs'>%s · 快照 %s · 已持续运行 %s · "
               "%d 秒后自动刷新</div></div>"
               % (ov, _BANNER_TEXT[ov], _BANNER_SUB[ov], snap["time"],
                  snap["uptime"], _REFRESH_SEC))
            + "<div class='st-card'>"
            + "".join(_row(c) for c in snap["components"])
            + "</div>"
            + "<div class='st-card'>" + _activity(snap) + "</div>"
            + "<div class='st-card'>" + _outbound_html(snap) + "</div>"
            + ("<p class='st-meta'>管理入口:<a href='/admin/dns'>网络管理</a> · "
               "接口:<a href='/status.json'>/status.json</a></p>")
            + ("<script>setTimeout(function(){location.reload()},%d)</script>"
               % (_REFRESH_SEC * 1000)))
    return ui.shell("网络状态", body)


# ------------------------------------------------------------
# 路由(公开,不要求登录)
# ------------------------------------------------------------
def register(app):

    @app.route("/status")
    def status_page():
        try:
            return _page()
        except Exception:
            plog().exception("status page error")
            try:
                return ui.msg_page("网络状态暂不可用,请稍后重试")
            except Exception:
                return "status unavailable", 500

    @app.route("/status.json")
    def status_json():
        try:
            return jsonify(snapshot())
        except Exception:
            plog().exception("status json error")
            return jsonify({"overall": "down", "error": "snapshot failed"}), 500
