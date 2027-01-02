# -*- coding: utf-8 -*-
"""Assistant 管理页:平台管理中心 iframe 内打开,路径 /admin/assistant(见 describe.json)。
与 Dictionary 管理页结构一致:独立最小页面(M.STYLE),不套 M.shell;只用 api 对象 M。"""
import time
from html import escape as esc

from flask import request

from . import chat, rating

M = None

ASTM_STYLE = (
    "<style>"
    ".astm textarea{width:100%;min-height:90px;padding:8px;border-radius:8px;"
    "border:1px solid #cbd5e1;font-family:inherit;font-size:13px;box-sizing:border-box}"
    ".astm .chk{margin-right:14px;font-size:13px}"
    ".astm input[type=number]{padding:5px 8px;border-radius:6px;"
    "border:1px solid #cbd5e1;font-size:13px}"
    ".astm td,.astm th{padding:5px 8px;font-size:13px}"
    "</style>")


def _fmt_ts(ts):
    try:
        return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        return "-"


def _handle(f):
    act = f.get("act", "")
    if act == "models":
        ids = [k[4:] for k in f if k.startswith("svc_")]
        M.set_setting("ast_user_models", ",".join(ids))
        return "已开放 %d 个模型" % len(ids)
    if act == "mod":
        chat._cfg_set("mod_q_on", "1" if f.get("q_on") else "0")
        chat._cfg_set("mod_a_on", "1" if f.get("a_on") else "0")
        chat._cfg_set("mod_q_prompt", f.get("q_prompt", ""))
        chat._cfg_set("mod_a_prompt", f.get("a_prompt", ""))
        return "审核配置已保存"
    if act == "unban":
        chat.set_ban(f.get("u", ""), False)
        return "已解除 %s" % f.get("u", "")
    if act == "reset":
        try:
            rating.reset_user(f.get("u", ""), float(f.get("v", 80)))
            return "已重置 %s" % f.get("u", "")
        except ValueError:
            return "分数格式错误"
    if act == "rconf":
        rating.cfg_set("ar_enabled", "1" if f.get("enabled") else "0")
        for k in ("alpha", "capabs", "caprel", "initial"):
            try:
                float(f.get(k, ""))
                rating.cfg_set("ar_" + k, f.get(k, ""))
            except ValueError:
                pass
        return "评分参数已保存"
    if act == "mix":
        return rating.mix_pending()
    return ""


def _sec_models():
    ids = chat._user_ok_ids()
    boxes = "".join(
        "<label class='chk'><input type='checkbox' name='svc_%d'%s> %s</label>" % (
            i, " checked" if i in ids else "", esc(n))
        for i, n in M.ai_svc_options("chat"))
    return ("<h4>开放给学生的模型</h4>"
            "<form method='post'><input type='hidden' name='act' value='models'>"
            + (boxes or "<p class='tip'>尚无对话型服务,请先在 AI 资源中添加</p>")
            + "<p><button class='mini'>保存</button></p></form>")


def _sec_mod():
    return ("<h4>审核</h4>"
            "<form method='post'><input type='hidden' name='act' value='mod'>"
            "<p><label class='chk'><input type='checkbox' name='q_on' value='1'%s> 提问审核"
            "</label><label class='chk'><input type='checkbox' name='a_on' value='1'%s> "
            "回答评分</label></p>"
            "<p class='tip'>提问审核提示词(留空用默认)</p>"
            "<textarea name='q_prompt'>%s</textarea>"
            "<p class='tip'>回答评分提示词(留空用默认)</p>"
            "<textarea name='a_prompt'>%s</textarea>"
            "<p><button class='mini'>保存</button></p></form>"
            % (" checked" if chat.mod_on("q") else "",
               " checked" if chat.mod_on("a") else "",
               esc(chat.mod_prompt("q")), esc(chat.mod_prompt("a"))))


def _sec_rating():
    conf = rating.get_conf()
    return ("<h4>评分与日结</h4>"
            "<form method='post'><input type='hidden' name='act' value='rconf'>"
            "<p><label class='chk'><input type='checkbox' name='enabled' value='1'%s> "
            "启用评分</label> 初始 <input type='number' name='initial' step='0.1' "
            "value='%.1f' style='width:70px'> α <input type='number' name='alpha' "
            "step='0.01' value='%.2f' style='width:70px'> 绝对限幅 <input type='number' "
            "name='capabs' step='0.1' value='%.1f' style='width:70px'> 相对限幅%% "
            "<input type='number' name='caprel' step='0.1' value='%.1f' style='width:70px'> "
            "<button class='mini'>保存</button></p></form>"
            "<form method='post' style='display:inline'>"
            "<input type='hidden' name='act' value='mix'>"
            "<button class='mini'>立即日结</button></form>"
            % (" checked" if rating.enabled() else "", conf["initial"], conf["alpha"],
               conf["cap_abs"], conf["cap_rel"]))


def _sec_scores():
    rows = "".join(
        "<tr><td>%s</td><td>%s</td><td>"
        "<form method='post' style='display:inline'>"
        "<input type='hidden' name='act' value='reset'>"
        "<input type='hidden' name='u' value='%s'>"
        "<input name='v' style='width:60px' placeholder='分数'>"
        "<button class='mini'>重置</button></form></td></tr>"
        % (esc(u), "-" if s is None else "%.1f" % s, esc(u))
        for u, s in rating.all_scores())
    return ("<h4>分数</h4><table border='1'><tr><th>账号</th><th>总分</th><th>重置为</th>"
            "</tr>" + (rows or "<tr><td colspan='3' class='tip'>无</td></tr>") + "</table>")


def _sec_bans():
    rows = "".join(
        "<tr><td>%s</td><td>"
        "<form method='post' style='display:inline'>"
        "<input type='hidden' name='act' value='unban'>"
        "<input type='hidden' name='u' value='%s'>"
        "<button class='mini'>解除</button></form></td></tr>" % (esc(r[0]), esc(r[0]))
        for r in chat.banned_list())
    return ("<h4>限制名单</h4><table border='1'><tr><th>账号</th><th></th></tr>"
            + (rows or "<tr><td colspan='2' class='tip'>无</td></tr>") + "</table>")


def _sec_log():
    rows = "".join(
        "<tr><td class='tip'>%s</td><td>%s</td><td>%s/%s</td><td>%s</td>"
        "<td class='tip'>%s</td></tr>"
        % (_fmt_ts(r["ts"]), esc(r["user"]), r["kind"], r["act"],
           "-" if r["score"] is None else "%.0f" % r["score"], esc((r["cats"] or "")[:30]))
        for r in chat.mod_log_list(50))
    return ("<h4>审核日志</h4><table border='1'><tr><th>时间</th><th>账号</th>"
            "<th>类型/动作</th><th>分数</th><th>类别</th></tr>"
            + (rows or "<tr><td colspan='5' class='tip'>无</td></tr>") + "</table>")


def register(api, blueprint):
    global M
    M = api

    @blueprint.route("/admin/assistant", methods=["GET", "POST"])
    def ast_admin():
        if not M.admin_ok():
            return M.admin_login_page()
        msg = _handle(request.form) if request.method == "POST" else ""
        body = (M.back_btn("/admin") + "<h3>Assistant</h3><div class='astm'>"
                + ("<p class='err'>%s</p>" % esc(msg) if msg else "")
                + _sec_models() + _sec_mod() + _sec_rating()
                + _sec_scores() + _sec_bans() + _sec_log() + "</div>"
                + "<p class='tip'><a href='/admin'>返回管理中心</a> · "
                  "<a href='/assistant'>打开 Assistant</a></p>" + M.FOOTER)
        return ("<!doctype html><html><head><meta charset='utf-8'>" + M.STYLE
                + ASTM_STYLE + "<title>Assistant</title></head><body>" + body
                + "</body></html>")
