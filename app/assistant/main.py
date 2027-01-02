# -*- coding: utf-8 -*-
"""Assistant 主模块(用户端)。管理页见 admin.py,数据/队列见 chat.py,评分见 rating.py。
结构约定与 Dictionary 一致:
- 只通过 loader 传入的 api 对象(模块全局 M)使用平台能力,不导入 platform 模块;
- init(m, ast=None),可选 start_background();蓝图路由自带完整路径(注册时不加 url_prefix);
- 版本号与管理页路径以 describe.json 为准。"""
import json
import os
from html import escape as esc

from flask import Blueprint, request, send_file

from . import chat, rating
from .admin import register_admin

M = None
log = None
bp = Blueprint("assistant", __name__)
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")


def _j(d):
    return json.dumps(d, ensure_ascii=False)


@bp.route("/assistant/static/<path:fn>")
def ast_static(fn):
    if fn not in ("ast.css", "ast.js"):
        return "", 404
    p = os.path.join(STATIC_DIR, fn)
    if not os.path.exists(p):
        return "", 404
    return send_file(p)


def _shell(title, body):
    """与 Dictionary 的 _shell 相同:平台样式 + hold 定位脚本。"""
    u = M.current_user()
    hold = M.hold_loc_js(u) if u else ""
    return ("<!doctype html><html><head><meta charset='utf-8'>" + M.STYLE
            + M.ANIM_STYLE + "<title>" + esc(title) + "</title></head><body>"
            + body + hold + "</body></html>")


def _page(user):
    models = chat.user_models()
    convs = chat.conv_list(user)
    banned = chat.is_banned(user)
    if not convs and not banned:
        chat.conv_create(user, "新对话", chat._default_svc(user))
        convs = chat.conv_list(user)
    cur = convs[0] if convs else {"id": 0, "svc": 0}
    cid = cur["id"]
    svc = cur["svc"] or chat._default_svc(user)
    if cid and svc and svc != cur["svc"]:
        chat.conv_set_svc(cid, user, svc)
    used, win = chat.ctx_usage(cid, svc) if cid else (None, 0)
    opts = "".join("<option value='%d'%s>%s</option>" % (
        m["id"], " selected" if m["id"] == svc else "", esc(m["name"])) for m in models)
    model_sel = ("<select id='ast-model' class='ast-model'>%s</select>" % opts) if models \
        else "<span class='tip'>管理员尚未开放模型</span>"
    side = "".join("<button data-id='%d' class='%s' title='%s'>%s</button>" % (
        c["id"], "on" if c["id"] == cid else "", esc(c["title"]),
        esc(c["title"])) for c in convs)
    side = side or "<div class='tip' style='padding:8px'>暂无对话</div>"
    if banned:
        body = "<p class='err'>你已被限制使用 Assistant,请联系管理员解除。</p>"
    else:
        body = ("<div class='ast-conv'><div class='ast-side'>%s</div><div>"
                "<div class='ast-log' id='ast-log'></div>"
                "<div class='ast-inrow'>"
                "<textarea id='ast-q' placeholder='输入问题,Enter 发送,Shift+Enter 换行'>"
                "</textarea><button id='ast-send'>发送</button></div>"
                "<div class='ast-ctx'><div class='bar'><i id='ctx-bar'></i></div>"
                "<span class='pct' id='ctx-pct'></span></div>"
                "</div></div>" % side)
    top = ("<div class='ast-top'><label>模型 %s</label>"
           "<span id='ast-webL' class='ast-web' style='display:none'>"
           "<input type='checkbox' id='ast-web'> 联网搜索</span>"
           "<button id='ast-new' class='mini'>新对话</button>"
           "<button id='ast-rename' class='mini'>重命名</button>"
           "<button id='ast-del' class='mini' style='background:#dc2626;color:#fff'>删除"
           "</button></div>" % model_sel)
    head_extra = ("<link rel='stylesheet' href='/assistant/static/ast.css'>"
                  "<script>window.AST_CONV=%d;window.AST_MODELS=%s;"
                  "window.AST_BASE='/assistant';</script>"
                  "<script src='/assistant/static/ast.js' defer></script>"
                  % (cid, _j(models)))
    body = (M.back_btn("/home") + "<h3>Assistant</h3><div class='ast-wrap'>" + top
            + body + "</div>" + M.REOPEN_TIP + M.FOOTER)
    return _shell("Assistant", body).replace(
        "</head>", head_extra + "</head>", 1)


@bp.route("/assistant")
def ast_index():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("assistant")
    return _page(u)


@bp.route("/assistant/api/msgs")
def ast_msgs():
    u = M.current_user()
    if not u:
        return _j({"ok": 0})
    cid = int(request.args.get("conv", 0) or 0)
    c = chat.conv_get(cid, u)
    if not c:
        return _j({"ok": 0})
    used, win = chat.ctx_usage(cid, c["svc"])
    return _j({"ok": 1, "msgs": chat.msgs_all(cid), "svc": c["svc"],
               "ctx_used": used, "ctx_win": win})


@bp.route("/assistant/api/poll")
def ast_poll():
    u = M.current_user()
    if not u:
        return _j({"ok": 0})
    cid = int(request.args.get("conv", 0) or 0)
    after = int(request.args.get("after", 0) or 0)
    c = chat.conv_get(cid, u)
    d = {"ok": 1, "busy": bool(chat.busy(u) and chat.job_conv(u) == cid), "msgs": []}
    if c:
        d["msgs"] = chat.msgs_after(cid, after)
        d["ctx_used"], d["ctx_win"] = chat.ctx_usage(cid, c["svc"])
    return _j(d)


@bp.route("/assistant/api/send", methods=["POST"])
def ast_send():
    u = M.current_user()
    if not u:
        return _j({"ok": 0, "msg": "未登录"})
    d = request.get_json(force=True, silent=True) or {}
    q = (d.get("q") or "").strip()
    cid = int(d.get("conv", 0) or 0)
    web = bool(d.get("web"))
    svc = int(d.get("svc") or 0)
    if not q:
        return _j({"ok": 0, "msg": "问题为空"})
    if chat.is_banned(u):
        return _j({"ok": 0, "msg": "你已被限制使用 Assistant"})
    conv = chat.conv_get(cid, u)
    if not conv:
        return _j({"ok": 0, "msg": "对话不存在"})
    if svc and svc != conv["svc"]:
        if not chat._svc_by_id(svc):
            return _j({"ok": 0, "msg": "模型不可用"})
        chat.conv_set_svc(cid, u, svc)
        chat._remember_svc(u, svc)
    svc = svc or conv["svc"] or chat._default_svc(u)
    if not svc:
        return _j({"ok": 0, "msg": "未配置可用模型"})
    if web and not chat.web_capable(svc):
        web = False
    act, _cats = chat.check_q(u, q)
    if act == "ban":
        return _j({"ok": 0, "msg": "你已被限制使用 Assistant"})
    if act == "block":
        return _j({"ok": 0, "msg": "该问题不符合使用规范,未提交"})
    ok, r = chat.submit(u, cid, q, web, svc)
    if not ok:
        return _j({"ok": 0, "msg": str(r)})
    return _j({"ok": 1, "q": q})


@bp.route("/assistant/api/conv/new", methods=["POST"])
def ast_conv_new():
    u = M.current_user()
    if not u:
        return _j({"ok": 0})
    if chat.conv_count(u) >= chat.conv_limit():
        return _j({"ok": 0, "msg": "对话数已达上限"})
    return _j({"ok": 1, "id": chat.conv_create(u, "新对话", chat._default_svc(u))})


@bp.route("/assistant/api/conv/del", methods=["POST"])
def ast_conv_del():
    u = M.current_user()
    if not u:
        return _j({"ok": 0})
    d = request.get_json(force=True, silent=True) or {}
    chat.conv_del(int(d.get("conv", 0) or 0), u)
    return _j({"ok": 1})


@bp.route("/assistant/api/conv/rename", methods=["POST"])
def ast_conv_rename():
    u = M.current_user()
    if not u:
        return _j({"ok": 0})
    d = request.get_json(force=True, silent=True) or {}
    chat.conv_rename(int(d.get("conv", 0) or 0), u, (d.get("title") or "新对话")[:30])
    return _j({"ok": 1})


@bp.route("/assistant/api/conv/svc", methods=["POST"])
def ast_conv_svc():
    u = M.current_user()
    if not u:
        return _j({"ok": 0})
    d = request.get_json(force=True, silent=True) or {}
    cid, svc = int(d.get("conv", 0) or 0), int(d.get("svc") or 0)
    if chat.conv_get(cid, u) and chat._svc_by_id(svc):
        chat.conv_set_svc(cid, u, svc)
        chat._remember_svc(u, svc)
    return _j({"ok": 1})


def init(m, ast=None):
    """loader 约定(与 Dictionary 相同):init(m, ast=None);ast 为 assistant 模块本身,忽略。"""
    global M, log
    M = m
    os.makedirs(m.DATA_DIR, exist_ok=True)
    log = m._mklog("relay.assistant", os.path.join(m.DATA_DIR, "assistant.log"))
    chat.init(m, log)
    rating.setup(m, os.path.join(m.DATA_DIR, "assistant.db"), chat, log)
    register_admin(m, bp)


def start_background():
    """loader 可选约定:启动调度/补跑/日结线程(幂等)。"""
    chat.start()
