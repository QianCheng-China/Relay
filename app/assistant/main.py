# -*- coding: utf-8 -*-
import csv
import json
import os
import threading
import time
from datetime import datetime
from html import escape as esc
from flask import Blueprint, redirect, request

from . import chat, render, rating

M = None
log = None
AST_DB = QA_CSV = None
bp = Blueprint("assistant", __name__)

AI_WEBSEARCH_DEFAULT = True
CTX_ROUNDS_DEFAULT = 3
CTX_ROUNDS_MAX = 10
CTX_CHAR_BUDGET = 6000
CTX_MSG_CHARS = 1500
CTX_STORE_CHARS = 4000
CTX_DISPLAY_ROUNDS = 3
MAX_ANSWER, MAX_QUERY = 700, 500
REFRESH_SECONDS = 3
DRAFT_MAX_CHARS = 2000
_draft_lock = threading.Lock()
_csv_lock = threading.Lock()


def _ai_limit():
    """并行上限显示值(chat.py 补丁 A 应用后读 ai_limit,未应用回退常量)。"""
    f = getattr(chat, "ai_limit", None)
    if callable(f):
        try:
            return f()
        except Exception:
            pass
    return getattr(chat, "AI_CONCURRENCY", 32)


def init(m, ast=None):
    global M, log, AST_DB, QA_CSV
    M = m
    AST_DB = os.path.join(m.DATA_DIR, "assistant.db")
    QA_CSV = os.path.join(m.DATA_DIR, "relay_qa.csv")
    log = m._mklog("relay.assistant", os.path.join(m.DATA_DIR, "assistant.log"))
    _init_db()
    render.setup(log)
    chat.setup(M, log, AST_DB,
               {"ctx_load": ctx_load, "ctx_rounds": ctx_rounds,
                "ctx_append": ctx_append, "finalize": _finalize})
    rating.setup(M, AST_DB, chat, log)


def start_background():
    rating.start_background()   # 内部自带 enabled() 判断,默认关不启动


def ai_busy_state():
    """问答负载快照(兼容契约,供 Resource 索引器等外部模块探测):
    {"waiting":排队数, "active":进行中, "limit":并行上限, "paused":熔断中}。
    chat.py 重构后内部为 breaker_state()→(waiting, active, paused) 元组
    + ai_limit(),原字典接口由本函数恢复。"""
    w, a, paused = chat.breaker_state()
    return {"waiting": w, "active": a, "limit": chat.ai_limit(), "paused": paused}


def _init_db():
    M.dbq(AST_DB, "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    M.dbq(AST_DB, "CREATE TABLE IF NOT EXISTS drafts("
                  "user TEXT PRIMARY KEY, q TEXT NOT NULL, ts REAL NOT NULL)")
    M.dbq(AST_DB, "CREATE TABLE IF NOT EXISTS ctx("
                  "user TEXT NOT NULL, q TEXT NOT NULL, a TEXT NOT NULL, ts REAL NOT NULL)")
    M.dbq(AST_DB, "CREATE TABLE IF NOT EXISTS jobs("
                  "user TEXT PRIMARY KEY, state TEXT NOT NULL, qtext TEXT NOT NULL,"
                  "answer TEXT DEFAULT '', note TEXT DEFAULT '', err TEXT DEFAULT '',"
                  "ts REAL NOT NULL)")


def sget(key, default):
    r = M.dbq(AST_DB, "SELECT value FROM settings WHERE key=?", (key,))
    return r[0][0] if r else default


def sset(key, value):
    M.dbq(AST_DB, "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))


# ---- 上下文 ----
def ctx_rounds():
    try:
        v = int(sget("ctx_rounds", str(CTX_ROUNDS_DEFAULT)))
    except (TypeError, ValueError):
        v = CTX_ROUNDS_DEFAULT
    return max(0, min(CTX_ROUNDS_MAX, v))


def ctx_append(user, q, a):
    try:
        M.dbq(AST_DB, "INSERT INTO ctx(user,q,a,ts) VALUES(?,?,?,?)",
              (user, q[:MAX_QUERY], a[:CTX_STORE_CHARS], time.time()))
    except Exception as e:
        log.warning("ctx 写入失败 %s", e)


def ctx_load(user, rounds):
    if rounds <= 0 or not user:
        return []
    try:
        rows = M.dbq(AST_DB, "SELECT q,a FROM ctx WHERE user=? ORDER BY rowid DESC LIMIT ?",
                     (user, rounds))
    except Exception:
        return []
    turns, budget = [], CTX_CHAR_BUDGET
    for q, a in reversed(rows):
        q, a = q[:CTX_MSG_CHARS], a[:CTX_MSG_CHARS]
        cost = len(q) + len(a) + 16
        if cost > budget:
            break
        turns.append((q, a))
        budget -= cost
    return turns


def ctx_clear(user):
    try:
        M.dbq(AST_DB, "DELETE FROM ctx WHERE user=?", (user,))
    except Exception:
        pass


def ctx_count(user):
    try:
        return int(M.dbq(AST_DB, "SELECT COUNT(*) FROM ctx WHERE user=?", (user,))[0][0])
    except Exception:
        return 0


# ---- 落盘 ----
def _qa_log(user, q, ans, tokens, allow_web):
    with _csv_lock:
        new = not os.path.exists(QA_CSV)
        with open(QA_CSV, "a", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["时间", "账号", "提问", "回答", "tokens", "联网"])
            w.writerow([datetime.now().isoformat(timespec="seconds"), user, q, ans,
                        tokens, "是" if allow_web else "否"])


def _finalize(user, qtext, answer, usage, t0):
    try:
        rating.enqueue(user, qtext)        # 评分待办(功能关闭时内部直接返回)
    except Exception:
        pass
    try:
        ans = answer.strip()
        if len(ans) > MAX_ANSWER:
            ans = ans[:MAX_ANSWER] + "……"
        tokens = usage or max(1, int((len(qtext) + len(answer)) / 1.6) + 40)
        now = datetime.now().strftime("%Y-%m-%d %H:%M")
        M.dbq(M.COMMON_DB, "UPDATE accounts SET last_seen=?, last_query=?, "
                           "tokens_total=tokens_total+? WHERE username=?",
              (now, qtext[:80], tokens, user))
        _qa_log(user, qtext, ans, tokens, allow_web=_ask_web.get(user, False))
        return "%d s" % max(1, int(time.time() - t0))
    except Exception:
        log.exception("问答记录写入失败")
        return ""


_ask_web = {}


# ---- Hold:草稿 ----
def draft_save(user, q):
    try:
        with _draft_lock:
            M.dbq(AST_DB, "INSERT OR REPLACE INTO drafts(user,q,ts) VALUES(?,?,?)",
                  (user, q[:DRAFT_MAX_CHARS], time.time()))
    except Exception as e:
        log.warning("草稿保存失败 %s", e)


def draft_load(user):
    try:
        r = M.dbq(AST_DB, "SELECT q FROM drafts WHERE user=?", (user,))
        return r[0][0] if r and r[0][0] else ""
    except Exception:
        return ""


def draft_clear(user):
    try:
        with _draft_lock:
            M.dbq(AST_DB, "DELETE FROM drafts WHERE user=?", (user,))
    except Exception:
        pass


# ---- 页面 ----
def web_checkbox():
    if sget("websearch", "1" if AI_WEBSEARCH_DEFAULT else "0") != "1":
        return ""
    return ("<label class='chk tip'><input type='checkbox' name='web' value='1'>"
            "联网搜索</label>")


_DRAFT_JS = ("<script>(function(){"
             "var ta=document.getElementById('q');if(!ta)return;"
             "var timer=null,submitting=false;"
             "function save(sync){var x=new XMLHttpRequest();"
             "x.open('POST','/hold/draft',!!sync);"
             "x.setRequestHeader('Content-Type','application/x-www-form-urlencoded');"
             "x.send('q='+encodeURIComponent(ta.value));}"
             "ta.addEventListener('input',function(){if(timer)clearTimeout(timer);"
             "timer=setTimeout(function(){save();},800);});"
             "var f=document.getElementById('askform');"
             "if(f)f.addEventListener('submit',function(){submitting=true;});"
             "document.addEventListener('visibilitychange',function(){"
             "if(document.hidden&&!submitting)save(true);});"
             "window.addEventListener('pagehide',function(){if(!submitting)save(true);});"
             "})();</script>")

# 等待页轮询:每 2s 一次轻量 XHR(无整页刷新、无闪屏);回答就绪后仅刷新一次
_WAIT_JS = ("<script>(function(){"
            "function p(){var x=new XMLHttpRequest();"
            "x.open('GET','/result/check',true);"
            "x.onload=function(){if(x.status==200){"
            "try{var d=JSON.parse(x.responseText);}catch(e){return;}"
            "if(d.done){location.reload();return;}}"
            "setTimeout(p,2000);};"
            "x.onerror=function(){setTimeout(p,2000);};"
            "x.send();}"
            "setTimeout(p,2000);})();</script>")


def _ctx_html(user):
    rounds = ctx_rounds()
    if rounds <= 0 or not user:
        return ""
    total = ctx_count(user)
    turns = ctx_load(user, min(rounds, CTX_DISPLAY_ROUNDS))
    if not turns:
        return "<p class='tip'>已积累 %d 轮上下文</p>" % total if total else ""
    parts = ["<h4>上下文（共 %d 轮）</h4><div class='ctx'>" % total]
    for q, a in turns:
        parts.append("<p class='ctxq'>%s</p><div class='md'>%s</div>"
                     % (esc(q), render.md_to_html(a)))
    parts.append("</div>")
    return "".join(parts)


def qa_page(user, ans_html=None, qtext="", note=None, ta_text=None,
            extra_head="", waiting=False):
    w, a, paused = chat.breaker_state()
    lim = _ai_limit()
    rounds = ctx_rounds()
    qline = ("排队 %d · 并行 %d/%d" % (w, a, lim)
             + (" · 上下文 %d 轮" % rounds if rounds else "")
             + (" · 已暂停" if paused else ""))
    j = chat.job_get(user)
    if waiting:
        ah = ("<div class='fadein'><p class='queue'><span class='spinner'></span>正在回答"
              "<span class='dots'><i></i><i></i><i></i></span></p></div>")
    else:
        ah = ("<h4>回答</h4><div class='md fadein'>" + ans_html + "</div>") if ans_html else ""
    nh = ("<p class='tip'>" + esc(note) + "</p>") if note else ""
    qh = ("<h4>问题</h4><pre>" + esc(qtext) + "</pre>") if (qtext and (ans_html or waiting)) else ""
    ta = esc(ta_text if ta_text is not None else draft_load(user))
    wcb = web_checkbox()
    ctxb = ("<button class='mini' formaction='/clearctx' formmethod='post'>"
            "清除上下文</button>") if rounds > 0 else ""
    # 用户端唯一可见的评分信息:当前总分(每日至多变一次),单题分数不出现在任何页面
    rchip = ""
    try:
        if rating.enabled():
            rs = rating.score_of(user)
            if rs is not None:
                rchip = ("<span class='chip' style='margin-left:8px'>"
                         "Assistant Rating：%.1f</span>" % rs)
    except Exception:
        rchip = ""
    has_result = bool(j) and (time.time() - j["ts"] < chat.RESULT_TTL * 2)
    # 「上次回答」:与「清除上下文」同为 mini 按钮,放在其旁边(同一行右侧)
    btn_last = ("<button class='mini' type='button' "
                "onclick=\"location.href='/result'\">上次回答</button>") if has_result else ""
    row = ""
    if wcb or ctxb or btn_last:
        row = ("<div class='rowline' style='margin:4px 0'>"
               "<span>%s</span><span>%s%s</span></div>"
               % (wcb, ctxb, (" " + btn_last) if btn_last else ""))
    return (f"<!doctype html><html><head><meta charset='utf-8'>{extra_head}{M.STYLE}"
            f"{M.ANIM_STYLE}<title>Assistant</title></head><body>{M.back_btn('/home')}"
            f"<h3>Assistant{rchip}</h3>"
            "<form method='post' action='/ask' id='askform'>"
            f"<textarea name='q' id='q' rows='3' placeholder='输入问题'>{ta}</textarea>"
            + row +
            "<button type='submit'>发送</button></form>"
            + f"<p class='queue'>{esc(qline)}</p>{qh}{ah}{nh}"
            + _ctx_html(user) + M.REOPEN_TIP + M.FOOTER
            + M.hold_loc_js(user) + _DRAFT_JS + "</body></html>")


# ---- 路由 ----
@bp.route("/assistant")
def chat_home():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("assistant")
    j = chat.job_get(u)
    extra = ""
    if j and j["state"] == "wait" and (time.time() - j["ts"] < chat.BUSY_STALE):
        extra = _WAIT_JS + ("<meta http-equiv='refresh' content='1;url=/result'>")
    return qa_page(u, extra_head=extra)


@bp.route("/ask", methods=["POST", "GET"])
def ask():
    u = M.current_user()
    if not u:
        return M.login_page()
    src = request.values if request.method == "GET" else request.form
    qtext = (src.get("q") or "").strip()
    if not qtext:
        return redirect("/result", 303) if chat.job_get(u) else redirect("/assistant", 303)
    j = chat.job_get(u)
    if j and j["state"] == "wait" and (time.time() - j["ts"] < chat.BUSY_STALE):
        return redirect("/result", 303)
    if not chat.enter_queue():
        w, a, _ = chat.breaker_state()
        return qa_page(u, ans_html="<p class='err'>系统繁忙（排队 %d · 并行 %d/%d）</p>"
                                   % (w, a, _ai_limit()), qtext=qtext, ta_text=qtext)
    draft_clear(u)
    allow_web = (src.get("web") == "1") and sget("websearch", "1") == "1"
    _ask_web[u] = allow_web
    chat.job_set(u, "wait", qtext)
    chat.submit(u, qtext, allow_web)
    log.info("提问 user=%s len=%d web=%s", u, len(qtext), allow_web)
    return redirect("/result", 303)


@bp.route("/hold/draft", methods=["POST"])
def hold_draft():
    u = M.current_user()
    if not u:
        return "", 204
    q = request.form.get("q") or ""
    draft_save(u, q[:DRAFT_MAX_CHARS])
    return "", 204


@bp.route("/clearctx", methods=["POST"])
def clearctx():
    u = M.current_user()
    if not u:
        return M.login_page()
    ctx_clear(u)
    return redirect("/assistant", 303)


@bp.route("/result")
def result():
    u = M.current_user()
    if not u:
        return M.login_page()
    j = chat.job_get(u)
    if j is None:
        return redirect("/assistant", 303)
    if j["state"] == "wait":
        if time.time() - j["ts"] > chat.BUSY_STALE:
            chat.job_set(u, "done", j["qtext"], err="请求超时，请重新发送。")
            j = chat.job_get(u)
        else:
            # 等待页:不再用 meta refresh 整页轮询(闪屏),
            # 改为 _WAIT_JS 后台探测,回答就绪后仅刷新一次
            return qa_page(u, qtext=j["qtext"], waiting=True, extra_head=_WAIT_JS)
    M.hold_page("assistant")
    if j.get("err"):
        return qa_page(u, ans_html="<p class='err'>" + esc(j["err"]) + "</p>", qtext=j["qtext"])
    return qa_page(u, ans_html=render.md_to_html(j["answer"]) if j["answer"] else "",
                   qtext=j["qtext"], note=j["note"] or None)


@bp.route("/result/check")
def result_check():
    """等待页轻量探测:仅返回是否就绪,不渲染页面。"""
    u = M.current_user()
    if not u:
        return json.dumps({"done": False}), 200, {"Content-Type": "application/json"}
    j = chat.job_get(u)
    if j is None:
        return json.dumps({"done": False}), 200, {"Content-Type": "application/json"}
    if j["state"] == "wait":
        if time.time() - j["ts"] > chat.BUSY_STALE:
            chat.job_set(u, "done", j["qtext"], err="请求超时，请重新发送。")
            return json.dumps({"done": True}), 200, {"Content-Type": "application/json"}
        return json.dumps({"done": False}), 200, {"Content-Type": "application/json"}
    return json.dumps({"done": True}), 200, {"Content-Type": "application/json"}


# ---- 管理 ----
@bp.route("/admin/assistant", methods=["GET", "POST"])
def admin_assistant():
    if not M.admin_ok():
        return M.admin_login_page()
    msg = ""
    act = request.form.get("act")
    test_out = None
    try:
        if act == "webtoggle":
            cur = sget("websearch", "1" if AI_WEBSEARCH_DEFAULT else "0")
            sset("websearch", "0" if cur == "1" else "1")
            msg = "已切换"
        elif act == "ctxset":
            try:
                v = int(request.form.get("ctx", ""))
            except ValueError:
                v = -1
            if 0 <= v <= CTX_ROUNDS_MAX:
                sset("ctx_rounds", v)
                msg = "上下文 %d 轮" % v
            else:
                msg = "轮数无效"
        elif act == "ctxclear":
            ctx_clear(request.form.get("u", "").strip())
            msg = "已清除"
        elif act == "ctxclear_all":
            M.dbq(AST_DB, "DELETE FROM ctx")
            msg = "已清空"
        elif act == "zerotok":
            M.dbq(M.COMMON_DB, "UPDATE accounts SET tokens_total=0 WHERE username=?",
                  (request.form.get("u", "").strip(),))
            msg = "已清零"
        elif act == "zerotok_all":
            M.dbq(M.COMMON_DB, "UPDATE accounts SET tokens_total=0")
            msg = "已清零"
        elif act == "rendertest":
            test_out = render.selftest()
        elif act == "runsave":
            try:
                lim = int(request.form.get("lim", ""))
                pau = int(request.form.get("pau", ""))
                res = int(request.form.get("res", ""))
            except ValueError:
                lim = pau = res = 0
            if not (1 <= lim <= 128):
                msg = "并行上限需在 1-128"
            elif not (2 <= pau <= 500) or not (1 <= res <= 500):
                msg = "熔断阈值需在 1-500"
            elif pau <= res:
                msg = "触发阈值必须大于解除阈值"
            else:
                sset("ai_concurrency", lim)
                sset("breaker_pause", pau)
                sset("breaker_resume", res)
                getattr(chat, "reload_params", lambda: None)()
                msg = "运行参数已保存，即时生效"
        elif act == "aiset":
            # AI 提示词 + 输出上限(与评分提示词无关;保存后下一条提问生效)
            try:
                mt = int(request.form.get("maxtok", ""))
            except (TypeError, ValueError):
                mt = 0
            if not (100 <= mt <= 4096):
                msg = "输出上限需在 100-4096"
            else:
                sset("ai_max_tokens", mt)
                sset("sys_prompt", request.form.get("sys_prompt", "").strip()[:8000])
                msg = "AI 提示词与输出上限已保存（下一条提问生效）"
        elif act == "arsave":
            on = "1" if request.form.get("on") == "1" else "0"
            prompt = request.form.get("prompt", "").strip() or rating.DEFAULT_PROMPT

            def _fl(k, d, lo, hi):
                try:
                    v = float(request.form.get(k, ""))
                except (TypeError, ValueError):
                    v = d
                return max(lo, min(hi, v))

            rating.cfg_set("ar_enabled", on)
            rating.cfg_set("ar_prompt", prompt[:4000])
            rating.cfg_set("ar_initial", _fl("initial", 80, 0, 100))
            rating.cfg_set("ar_alpha", _fl("alpha", 0.2, 0.05, 0.5))
            rating.cfg_set("ar_capabs", _fl("capabs", 10, 1, 50))
            rating.cfg_set("ar_caprel", _fl("caprel", 10, 1, 50))
            if on == "1":
                rating.ensure_started()
            msg = "评分设置已保存"
        elif act == "arreset":
            u = request.form.get("u", "").strip()
            try:
                v = float(request.form.get("v", "80"))
            except (TypeError, ValueError):
                v = 80.0
            if u:
                rating.reset_user(u, v)
                msg = "已重置 %s" % u
        elif act == "armix":
            msg = rating.mix_pending(include_today=True)
    except Exception as e:
        msg = "操作失败：%s" % e
    ws = "开" if sget("websearch", "1") == "1" else "关"
    cr = ctx_rounds()
    acc = ""
    try:
        for u2, t, lq in M.dbq(M.COMMON_DB, "SELECT username, tokens_total, last_query "
                                            "FROM accounts ORDER BY username"):
            acc += ("<tr><td>%s</td><td style='text-align:right'>%s</td><td class='tip'>%s</td>"
                    "<td><form method='post' action='/admin/assistant' style='display:inline'>"
                    "<input type='hidden' name='act' value='zerotok'>"
                    "<input type='hidden' name='u' value='%s'>"
                    "<button class='mini'>清零</button></form></td></tr>"
                    % (esc(u2), f"{int(t or 0):,}", esc(lq or ""), esc(u2)))
    except Exception:
        pass
    rec = "<table border='1'>"
    try:
        with open(QA_CSV, "r", encoding="utf-8-sig") as f:
            allr = list(csv.reader(f))
        head = allr[0] if allr else []
        rec += "<tr>" + "".join("<th>%s</th>" % esc(h) for h in head) + "</tr>"
        for row in (allr[-100:] if len(allr) > 100 else allr[1:]):
            rec += "<tr>%s</tr>" % "".join(
                "<td>%s</td>" % esc((c[:60] + "…") if len(c) > 60 else c) for c in row)
    except OSError:
        pass
    rec += "</table>"
    test_html = ("<h4>渲染自检</h4><pre>" + esc("\n".join(test_out)) + "</pre>") \
        if test_out is not None else ""
    # 运行参数(显示以 settings 为准,与 chat 补丁解耦)
    lim_v = int(sget("ai_concurrency", "32") or 32)
    pau_v = int(sget("breaker_pause", "64") or 64)
    res_v = int(sget("breaker_resume", "32") or 32)
    runsec = ("<h4>运行参数（即时生效）</h4>"
              "<form method='post' action='/admin/assistant'>"
              "<input type='hidden' name='act' value='runsave'>"
              "<p>AI 并行上限 <input name='lim' type='number' min='1' max='128' value='%d' "
              "style='width:70px;display:inline-block;padding:6px'> "
              "熔断触发（排队 ≥）<input name='pau' type='number' min='2' max='500' value='%d' "
              "style='width:70px;display:inline-block;padding:6px'> "
              "熔断解除（排队 &lt;）<input name='res' type='number' min='1' max='500' value='%d' "
              "style='width:70px;display:inline-block;padding:6px'> "
              "<button class='mini'>保存</button></p></form>"
              "<p class='tip'>排队人数达到触发阈值即暂停接受新提问（用户看到“系统繁忙”），"
              "回落到解除阈值以下自动恢复；触发必须大于解除。</p>"
              % (lim_v, pau_v, res_v))
    # AI 提示词与输出上限(随每次询问发送;清空保存 = 恢复内置默认)
    syssec = ("<h4>AI 提示词与输出上限</h4>"
              "<form method='post' action='/admin/assistant'>"
              "<input type='hidden' name='act' value='aiset'>"
              "<h4>系统提示词（随每次询问发送；清空保存 = 恢复默认）</h4>"
              "<textarea name='sys_prompt' rows='6'>%s</textarea>"
              "<p>输出上限 max_tokens "
              "<input name='maxtok' type='number' min='100' max='4096' value='%d' "
              "style='width:90px;display:inline-block;padding:6px'> "
              "<button class='mini'>保存</button></p>"
              "<p class='tip'>保存后对下一条提问即时生效，无需重启；"
              "此处为回答所用的系统提示词，与评分提示词互不影响。"
              "上限范围 100-4096（当前模型单次输出约 4095 封顶，超限会被上游拒绝）。</p></form>"
              % (esc(chat.system_prompt()), chat.out_tokens()))
    # Rating
    conf = rating.get_conf()
    ar_on = rating.enabled()
    arows = ""
    try:
        for u2, sc in rating.all_scores():
            D, n = rating.today_stats(u2)
            v0 = sc if sc is not None else conf["initial"]
            arows += ("<tr><td>%s</td><td style='text-align:right'>%s</td><td class='tip'>%s</td>"
                      "<td><form method='post' action='/admin/assistant' style='display:inline'>"
                      "<input type='hidden' name='act' value='arreset'>"
                      "<input type='hidden' name='u' value='%s'>"
                      "<input name='v' type='number' step='0.1' min='0' max='100' value='%.1f' "
                      "style='width:70px;display:inline-block;padding:4px'>"
                      "<button class='mini'>重置</button></form></td></tr>"
                      % (esc(u2), ("%.1f" % sc) if sc is not None else "—",
                         ("%.1f（%d 题）" % (D, n)) if D is not None else "今日无",
                         esc(u2), v0))
    except Exception:
        pass
    rrows = ""
    try:
        for u2, q2, sc, reason, ts in rating.recent(50):
            rrows += ("<tr><td>%s</td><td class='tip'>%s</td>"
                      "<td style='text-align:right'>%s</td><td class='tip'>%s</td>"
                      "<td class='tip'>%s</td></tr>"
                      % (esc(u2), esc(q2[:40]), "—" if sc is None else "%.1f" % sc,
                         esc(reason or ""),
                         datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")))
    except Exception:
        pass
    arsec = ("<h4>Assistant Rating</h4>"
             "<form method='post' action='/admin/assistant'>"
             "<input type='hidden' name='act' value='arsave'>"
             "<label class='chk'><input type='checkbox' name='on' value='1'%s> 启用评分</label>"
             "<h4>评分标准（只评判提问文本）</h4>"
             "<textarea name='prompt' rows='6'>%s</textarea>"
             "<h4>计分参数</h4>"
             "<p>初始分 <input name='initial' type='number' step='0.1' min='0' max='100' "
             "value='%.1f' style='width:72px;display:inline-block;padding:6px'> "
             "α（新数据权重）<input name='alpha' type='number' step='0.05' min='0.05' max='0.5' "
             "value='%.2f' style='width:72px;display:inline-block;padding:6px'> "
             "日浮动绝对上限 <input name='capabs' type='number' step='0.5' min='1' max='50' "
             "value='%.1f' style='width:72px;display:inline-block;padding:6px'> "
             "日浮动相对上限%% <input name='caprel' type='number' step='1' min='1' max='50' "
             "value='%.1f' style='width:72px;display:inline-block;padding:6px'> "
             "<button class='mini'>保存</button></p></form>"
             % (" checked" if ar_on else "", esc(conf["prompt"]),
                conf["initial"], conf["alpha"], conf["cap_abs"], conf["cap_rel"]))
    arsec += ("<p class='tip'>总分每日 00:05 更新：C ← (1-α)·C + α·当日均分 D；"
              "单日变动不超过 min(绝对上限, 相对上限×当前分)；无询问日冻结。"
              "「立即日结」可重复点击：同一天按当日混合前值重算，新增评分并入，不会重复叠加。"
              "评分为后台独立小调用，问答繁忙时自动让路，连续失败当日熔停。</p>"
              "<form method='post' action='/admin/assistant' style='display:inline'>"
              "<input type='hidden' name='act' value='armix'>"
              "<button class='mini'>立即日结（含今日）</button></form>"
              "<h4>全员分数</h4><table border='1'><tr><th>账号</th><th>当前分</th>"
              "<th>今日均分（题数）</th><th>重置到</th></tr>"
              + (arows or "<tr><td colspan='4' class='tip'>暂无账号</td></tr>")
              + "</table><h4>评分记录（最近 50）</h4><table border='1'>"
                "<tr><th>账号</th><th>提问</th><th>分数</th><th>理由</th><th>时间</th></tr>"
              + (rrows or "<tr><td colspan='5' class='tip'>暂无</td></tr>") + "</table>")
    body = (M.back_btn("/admin") + ("<p class='err'>" + esc(msg) + "</p>" if msg else "") +
            "<h4>账号</h4><table border='1'><tr><th>账号</th><th>tokens</th>"
            "<th>最近提问</th><th></th></tr>" + (acc or "<tr><td colspan='4' class='tip'>暂无</td></tr>") +
            "</table><form method='post' action='/admin/assistant'>"
            "<input type='hidden' name='act' value='zerotok_all'>"
            "<button class='mini'>全部 Token 清零</button></form>" +
            "<p>联网搜索【%s】<form method='post' action='/admin/assistant' "
            "style='display:inline'><input type='hidden' name='act' value='webtoggle'>"
            "<button class='mini'>切换</button></form> "
            "上下文 <b>%d</b> 轮<form method='post' action='/admin/assistant' "
            "style='display:inline'><input type='hidden' name='act' value='ctxset'>"
            "<input name='ctx' type='number' min='0' max='%d' value='%d' style='width:64px'>"
            "<button class='mini'>保存</button></form> "
            "<form method='post' action='/admin/assistant' style='display:inline'>"
            "<input type='hidden' name='act' value='ctxclear_all'>"
            "<button class='mini'>清空上下文</button></form> "
            "<form method='post' action='/admin/assistant' style='display:inline'>"
            "<input type='hidden' name='act' value='ctxclear'>"
            "<input name='u' placeholder='账号' style='width:120px'>"
            "<button class='mini'>清除</button></form></p>"
            % (ws, cr, CTX_ROUNDS_MAX, cr) +
            runsec + syssec + arsec +
            "<h4>渲染自检</h4><form method='post' action='/admin/assistant'>"
            "<input type='hidden' name='act' value='rendertest'>"
            "<button class='mini'>立即自检</button></form>" + test_html +
            "<h4>询问记录</h4>" + rec +
            "<p class='tip'><a href='/admin'>返回管理中心</a></p>" + M.FOOTER)
    return (f"<!doctype html><html><head><meta charset='utf-8'>{M.STYLE}"
            f"<title>Assistant</title></head><body><h3>Assistant</h3>{body}</body></html>")
