# -*- coding: utf-8 -*-
"""Assistant 数据层:队列 + 并行池 + 熔断 + 对话存储 + 审核流水线 + 按对话选模型。
- 与 Dictionary 相同的约定:只用 loader 传入的 api 对象(模块全局 M),不导入 platform。
- 上下文=该对话全部消息;超窗按阶梯裁剪并缓存级别。
- Check-Q 同步、先于入队;Check-A 回答入库后执行,分数交 rating.add_score。
- 审核服务不可用 → fail-open(放行/记队列待补跑)。ban → accounts.ast_ban=1。
对外:init/start/submit/busy/job_conv/conv_*/msgs_*/check_q/check_a 等。"""
import json
import os
import sqlite3
import threading
import time
from collections import deque

import requests

M = None              # api 对象(init 时赋值)
log = None            # App 日志(init 时由 main 传入)
DB_PATH = ""
QMAX = 64
_HTTP = requests.Session()

SCHEMA = """
CREATE TABLE IF NOT EXISTS convs(id INTEGER PRIMARY KEY, user TEXT NOT NULL,
  title TEXT DEFAULT '', svc INTEGER DEFAULT 0, created REAL, updated REAL);
CREATE TABLE IF NOT EXISTS msgs(id INTEGER PRIMARY KEY, conv INTEGER NOT NULL,
  role TEXT NOT NULL, content TEXT NOT NULL, tokens INTEGER DEFAULT 0,
  web INTEGER DEFAULT 0, note TEXT DEFAULT '', ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS msgs_conv ON msgs(conv);
CREATE TABLE IF NOT EXISTS drafts(user TEXT, conv INTEGER, q TEXT, ts REAL,
  PRIMARY KEY(user, conv));
CREATE TABLE IF NOT EXISTS mod_log(id INTEGER PRIMARY KEY, ts REAL, user TEXT,
  kind TEXT, act TEXT, cats TEXT, score REAL, text TEXT, pend INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
"""

_cb_lock = threading.Lock()
_cb = {"fail": 0, "until": 0.0}
_q = deque()
_qlock = threading.Lock()
_jobs = {}
_run = {"n": 0}
_runlock = threading.RLock()
_disp = [False]
_trim = {}
_trimlock = threading.Lock()


def _conn():
    if not DB_PATH:
        raise RuntimeError("chat 未初始化")
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def _cfg(k, d):
    c = _conn()
    try:
        r = c.execute("SELECT value FROM settings WHERE key=?", (k,)).fetchone()
        return r["value"] if r else d
    finally:
        c.close()


def _cfg_set(k, v):
    c = _conn()
    try:
        c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))
        c.commit()
    finally:
        c.close()


def _seti(k, d):
    try:
        return int(M.get_setting(k, "") or d)
    except (TypeError, ValueError):
        return d


def conv_limit():
    return min(50, max(1, _seti("ast_convs", 10)))


def parallel():
    return min(8, max(1, _seti("ast_par", 4)))


def timeout():
    return min(300, max(30, _seti("ast_timeout", 120)))


# ---------------- 模型(服务)选择 ----------------
def _user_ok_ids():
    try:
        return {int(x) for x in (M.get_setting("ast_user_models", "") or "").split(",")
                if x.strip()}
    except Exception:
        return set()


def user_models():
    ids = _user_ok_ids()
    out = []
    for s in M.ai_svc_list(stype="chat", enabled_only=True):
        if s["id"] in ids:
            out.append({"id": s["id"], "name": s["name"], "web": s.get("web") or "",
                        "ctx": int(s.get("ctx_window") or 0)})
    return out


def _svc_by_id(sid):
    for m in user_models():
        if m["id"] == sid:
            return m
    return None


def _default_svc(user):
    r = M.dbq(M.COMMON_DB, "SELECT ast_last_svc FROM accounts WHERE username=?", (user,))
    if r and r[0] and r[0][0] in {m["id"] for m in user_models()}:
        return int(r[0][0])
    ms = user_models()
    return ms[0]["id"] if ms else 0


def _remember_svc(user, sid):
    try:
        M.dbq(M.COMMON_DB, "UPDATE accounts SET ast_last_svc=? WHERE username=?",
              (int(sid), user))
    except Exception:
        pass


def web_capable(sid):
    m = _svc_by_id(sid)
    return bool(m and m["web"])


def svc_ctx(sid):
    m = _svc_by_id(sid)
    return int(m["ctx"]) if m else 0


# ---------------- 封禁 ----------------
def _ban_col():
    for col in ("ast_ban INTEGER DEFAULT 0", "ast_last_svc INTEGER DEFAULT 0"):
        try:
            M.dbq(M.COMMON_DB, "ALTER TABLE accounts ADD COLUMN " + col)
        except Exception:
            pass


def is_banned(user):
    r = M.dbq(M.COMMON_DB, "SELECT ast_ban FROM accounts WHERE username=?", (user,))
    return bool(r and r[0] and r[0][0])


def set_ban(user, v):
    M.dbq(M.COMMON_DB, "UPDATE accounts SET ast_ban=? WHERE username=?",
          (1 if v else 0, user))


def banned_list():
    try:
        return M.dbq(M.COMMON_DB,
                     "SELECT username FROM accounts WHERE ast_ban=1 ORDER BY username")
    except Exception:
        return []


# ---------------- 对话 / 消息 / 草稿 ----------------
def conv_count(user):
    c = _conn()
    try:
        return c.execute("SELECT count(*) FROM convs WHERE user=?", (user,)).fetchone()[0]
    finally:
        c.close()


def conv_list(user):
    c = _conn()
    try:
        return [dict(r) for r in c.execute(
            "SELECT id,title,svc,updated FROM convs WHERE user=? ORDER BY updated DESC",
            (user,))]
    finally:
        c.close()


def conv_create(user, title="", svc=0):
    now = time.time()
    c = _conn()
    try:
        cur = c.execute("INSERT INTO convs(user,title,svc,created,updated) VALUES(?,?,?,?,?)",
                        (user, (title or "新对话")[:30], int(svc or 0), now, now))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def conv_get(cid, user):
    c = _conn()
    try:
        r = c.execute("SELECT * FROM convs WHERE id=? AND user=?", (cid, user)).fetchone()
        return dict(r) if r else None
    finally:
        c.close()


def conv_set_svc(cid, user, sid):
    c = _conn()
    try:
        c.execute("UPDATE convs SET svc=? WHERE id=? AND user=?", (int(sid), cid, user))
        c.commit()
    finally:
        c.close()


def conv_rename(cid, user, title):
    c = _conn()
    try:
        c.execute("UPDATE convs SET title=? WHERE id=? AND user=?", (title[:30], cid, user))
        c.commit()
    finally:
        c.close()


def conv_del(cid, user):
    c = _conn()
    try:
        if not c.execute("SELECT 1 FROM convs WHERE id=? AND user=?", (cid, user)).fetchone():
            return
        c.execute("DELETE FROM msgs WHERE conv=?", (cid,))
        c.execute("DELETE FROM drafts WHERE conv=? AND user=?", (cid, user))
        c.execute("DELETE FROM convs WHERE id=?", (cid,))
        c.commit()
    finally:
        c.close()


def conv_clear_all():
    c = _conn()
    try:
        c.execute("DELETE FROM msgs")
        c.execute("DELETE FROM drafts")
        c.execute("DELETE FROM convs")
        c.commit()
    finally:
        c.close()


def msg_add(cid, role, content, tokens=0, web=0, note=""):
    now = time.time()
    c = _conn()
    try:
        cur = c.execute(
            "INSERT INTO msgs(conv,role,content,tokens,web,note,ts) VALUES(?,?,?,?,?,?,?)",
            (cid, role, content, tokens, web, note, now))
        c.execute("UPDATE convs SET updated=? WHERE id=?", (now, cid))
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def msgs_all(cid):
    c = _conn()
    try:
        return [dict(r) for r in c.execute(
            "SELECT id,role,content,tokens,web,note,ts FROM msgs WHERE conv=? ORDER BY id",
            (cid,))]
    finally:
        c.close()


def msgs_after(cid, after):
    c = _conn()
    try:
        return [dict(r) for r in c.execute(
            "SELECT id,role,content,tokens,web,note,ts FROM msgs WHERE conv=? AND id>? "
            "ORDER BY id", (cid, after))]
    finally:
        c.close()


def recent_questions(limit=100):
    c = _conn()
    try:
        return [dict(r) for r in c.execute(
            "SELECT m.ts, c.user, c.id AS cid, c.title, substr(m.content,1,80) AS q "
            "FROM msgs m JOIN convs c ON c.id=m.conv WHERE m.role='u' "
            "ORDER BY m.id DESC LIMIT ?", (limit,))]
    finally:
        c.close()


def draft_get(user, cid):
    c = _conn()
    try:
        r = c.execute("SELECT q FROM drafts WHERE user=? AND conv=?", (user, cid)).fetchone()
        return r["q"] if r else ""
    finally:
        c.close()


def draft_set(user, cid, q):
    c = _conn()
    try:
        c.execute("INSERT OR REPLACE INTO drafts VALUES(?,?,?,?)",
                  (user, cid, q[:4000], time.time()))
        c.commit()
    finally:
        c.close()


def draft_clear(user, cid):
    c = _conn()
    try:
        c.execute("DELETE FROM drafts WHERE user=? AND conv=?", (user, cid))
        c.commit()
    finally:
        c.close()


# ---------------- 审核 ----------------
def mod_on(kind):
    return _cfg("mod_%s_on" % kind, "1") == "1"


def mod_prompt(kind):
    dflt = ("你是校园 AI 助手的提问审核员。判断学生的问题是否合规。只输出 JSON:"
            "{\"pass\":0或1,\"cats\":[类别],\"ban\":0或1}。"
            "违规类别:辱骂、暴力、色情、赌博、涉政、泄露他人隐私、索取他人信息。"
            "ban=1 的条件:出现字符串 CRH,或包含辱骂内容。"
            if kind == "q" else
            "你是校园 AI 助手的回答评审员。结合学生的问题和 AI 的回答打分(0-100,"
            "与课程学习越相关、越有思考深度分越高;娱乐闲聊低分;违规内容 0 分)。"
            "只输出 JSON:{\"score\":数字,\"cats\":[类别],\"ban\":0或1}。")
    return _cfg("mod_%s_prompt" % kind, dflt) or dflt


def mod_svc_ok(kind):
    return M.ai_task_svc("assistant_checkq" if kind == "q" else "assistant_checka") is not None


def _mod_parse(text):
    m = None
    i = text.find("{")
    j = text.rfind("}")
    if i >= 0 and j > i:
        m = text[i:j + 1]
    if not m:
        raise ValueError("审核输出无法解析")
    o = json.loads(m)
    if "score" in o:
        return {"score": float(o["score"]), "cats": o.get("cats") or [],
                "ban": int(o.get("ban") or 0)}
    return {"pass": int(o.get("pass", 1)), "cats": o.get("cats") or [],
            "ban": int(o.get("ban") or 0)}


def _mod_call(kind, text, tout=8):
    task = "assistant_checkq" if kind == "q" else "assistant_checka"
    body = {"messages": [
        {"role": "system", "content": mod_prompt(kind)},
        {"role": "user", "content": text[:1500]}], "temperature": 0.1, "max_tokens": 120}
    r = M.ai_post(_HTTP, body, tout, task=task)
    r.raise_for_status()
    d = r.json()
    txt = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    return _mod_parse(txt)


def mod_log_add(user, kind, act, cats="", score=None, text="", pend=0):
    c = _conn()
    try:
        c.execute("INSERT INTO mod_log(ts,user,kind,act,cats,score,text,pend) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (time.time(), user, kind, act, cats, score, text[:500], pend))
        c.commit()
    finally:
        c.close()


def mod_log_list(limit=200):
    c = _conn()
    try:
        return [dict(r) for r in c.execute(
            "SELECT id,ts,user,kind,act,cats,score,text,pend FROM mod_log "
            "ORDER BY id DESC LIMIT ?", (limit,))]
    finally:
        c.close()


def check_q(user, q):
    """返回 (动作, 类别)。动作: ok / block / ban。"""
    if not mod_on("q"):
        return "ok", []
    if not mod_svc_ok("q"):
        mod_log_add(user, "q", "skip", text=q, pend=1)
        return "ok", []
    try:
        o = _mod_call("q", q, tout=6)
    except Exception as e:
        log.warning("Check-Q 失败(放行待补跑) user=%s: %s", user, str(e)[:120])
        mod_log_add(user, "q", "skip", text=q, pend=1)
        return "ok", []
    cats = ",".join(str(x) for x in o["cats"])[:60]
    if o["ban"]:
        mod_log_add(user, "q", "ban", cats, text=q)
        set_ban(user, True)
        return "ban", o["cats"]
    if not o["pass"]:
        mod_log_add(user, "q", "block", cats, text=q)
        return "block", o["cats"]
    mod_log_add(user, "q", "pass", cats, text=q)
    return "ok", o["cats"]


def _rating_add(user, score, text):
    try:
        from . import rating
        rating.add_score(user, text, float(score))
    except Exception:
        log.exception("rating.add_score 失败")


def _mod_replay():
    """补跑线程:审核服务恢复后补做 pend 记录。"""
    while True:
        time.sleep(60)
        try:
            if not mod_svc_ok("q") and not mod_svc_ok("a"):
                continue
            c = _conn()
            try:
                rows = c.execute("SELECT id,user,kind,text FROM mod_log WHERE pend=1 "
                                 "ORDER BY id LIMIT 10").fetchall()
            finally:
                c.close()
            for r in rows:
                if r["kind"] == "q":
                    if not mod_svc_ok("q"):
                        break
                    try:
                        o = _mod_call("q", r["text"], tout=8)
                    except Exception:
                        continue
                    cats = ",".join(str(x) for x in o["cats"])[:60]
                    if o["ban"]:
                        mod_log_add(r["user"], "q", "ban", cats, text=r["text"])
                        set_ban(r["user"], True)
                    elif not o["pass"]:
                        mod_log_add(r["user"], "q", "block", cats, text=r["text"])
                    else:
                        mod_log_add(r["user"], "q", "pass", cats, text=r["text"])
                else:
                    if not mod_svc_ok("a"):
                        break
                    try:
                        o = _mod_call("a", r["text"], tout=15)
                    except Exception:
                        continue
                    _rating_add(r["user"], o.get("score", 0), r["text"])
                    mod_log_add(r["user"], "a", "score", ",".join(
                        str(x) for x in o.get("cats") or [])[:60], o.get("score"),
                        text=r["text"])
                c = _conn()
                try:
                    c.execute("DELETE FROM mod_log WHERE id=?", (r["id"],))
                    c.commit()
                finally:
                    c.close()
        except Exception:
            log.exception("审核补跑异常")


def check_a(user, q, a):
    """回答后审核:分数入总分;服务不可用 → 记 pend 待补跑。"""
    if not mod_on("a"):
        return
    text = "问题:%s\n回答:%s" % (q, a)
    if not mod_svc_ok("a"):
        mod_log_add(user, "a", "skip", text=text, pend=1)
        return
    try:
        o = _mod_call("a", text, tout=15)
    except Exception as e:
        log.warning("Check-A 失败(待补跑) user=%s: %s", user, str(e)[:120])
        mod_log_add(user, "a", "skip", text=text, pend=1)
        return
    cats = ",".join(str(x) for x in o.get("cats") or [])[:60]
    _rating_add(user, o.get("score", 0), text)
    mod_log_add(user, "a", "score", cats, o.get("score"), text=text)
    if o.get("ban"):
        mod_log_add(user, "a", "ban", cats, text=text)
        set_ban(user, True)


# ---------------- 队列 / 并行池 / 熔断 ----------------
class _J:
    __slots__ = ("user", "conv", "q", "web", "svc", "t0", "state", "err")

    def __init__(self, user, conv, q, web, svc):
        self.user, self.conv, self.q, self.web, self.svc = user, conv, q, web, svc
        self.t0, self.state, self.err = time.time(), "queue", ""


class _Overrun(Exception):
    pass


def busy(user):
    return user in _jobs


def job_conv(user):
    j = _jobs.get(user)
    return j.conv if j else 0


def ai_busy_state():
    with _qlock:
        qlen = len(_q)
    with _runlock:
        rn = _run["n"]
    par = parallel()
    return {"running": rn, "queued": qlen, "limit": par,
            "busy": rn + qlen > 0, "q": qlen, "par": par}


_TRIM_STEPS = (0, 2, 4, 8, -2, -4, -8)


def _messages(job, drop=0):
    """构造请求消息;drop>0 去掉最旧的非系统消息 drop 条;drop<0 保留 1/|drop|。"""
    out = [{"role": "system", "content": _cfg("ast_prompt", "") or
            "你是课堂学习助手,回答准确、简洁、条理清晰。"}]
    c = _conn()
    try:
        rows = c.execute("SELECT role,content FROM msgs WHERE conv=? AND note='' "
                         "ORDER BY id", (job.conv,)).fetchall()
    finally:
        c.close()
    hist = [{"role": r["role"], "content": r["content"]} for r in rows]
    if drop > 0 and len(hist) > drop + 1:
        hist = hist[drop:]
    elif drop < 0:
        keep = max(1, len(hist) // (-drop))
        hist = hist[-keep:]
    return out + hist


def _call(messages, web, tout, svc):
    s = M.ai_svc_get(svc)
    if not s:
        raise RuntimeError("模型不存在")
    body = {"messages": messages}
    r = M.ai_post(_HTTP, body, tout, svc=s, web=web)
    if r.status_code != 200:
        txt = r.text[:200]
        if "context" in txt.lower() or "length" in txt.lower() or "maximum" in txt.lower():
            raise _Overrun()
        raise RuntimeError("HTTP %d" % r.status_code)
    d = r.json()
    ch = (d.get("choices") or [{}])[0].get("message") or {}
    ans = (ch.get("content") or "").strip()
    if not ans:
        raise RuntimeError("空回答")
    return ans, int((d.get("usage") or {}).get("total_tokens") or 0), \
        int((d.get("usage") or {}).get("prompt_tokens") or 0)


def _tok_add(user, tok):
    if not tok:
        return
    try:
        M.dbq(M.COMMON_DB,
              "UPDATE accounts SET tokens_total=tokens_total+? WHERE username=?",
              (tok, user))
    except Exception:
        pass


def _work(job):
    job.state = "run"
    ans = None
    try:
        svc = job.svc or _default_svc(job.user)
        if not svc:
            raise RuntimeError("未配置可用模型")
        key = (job.conv, svc)
        with _trimlock:
            start = _trim.get(key, 0)
        tok = ptok = None
        used = None
        steps = [start] + [x for x in _TRIM_STEPS if x != start]
        for step in steps:
            try:
                ans, tok, ptok = _call(_messages(job, step), job.web, timeout(), svc)
                used = step
                break
            except _Overrun:
                continue
        if ans is None:
            raise RuntimeError("问题超出模型窗口,请精简或更换模型")
        with _trimlock:
            _trim[key] = used
        if used and used > 0:
            msg_add(job.conv, "s", "已省略较早的对话内容", 0, 0, "trim")
        msg_add(job.conv, "a", ans, tok, 1 if job.web else 0, "")
        _tok_add(job.user, tok)
        if ptok:
            _cfg_set("ctx_last_%d" % job.conv, ptok)
        job.state = "done"
        with _cb_lock:
            _cb["fail"] = 0
    except Exception as e:
        job.err = str(e)[:200]
        job.state = "err"
        msg_add(job.conv, "a", job.err, 0, 0, "err")
        with _cb_lock:
            _cb["fail"] += 1
            if _cb["fail"] >= 3:
                _cb["until"] = time.time() + 120
        log.warning("Assistant 回答失败 user=%s: %s", job.user, job.err)
    finally:
        _jobs.pop(job.user, None)
        try:
            if job.state == "done" and ans:
                check_a(job.user, job.q, ans)
        except Exception:
            log.exception("Check-A 异常")


def _worker(job):
    while True:
        with _runlock:
            if _run["n"] < parallel():
                _run["n"] += 1
                break
        time.sleep(0.2)
    try:
        _work(job)
    finally:
        with _runlock:
            _run["n"] -= 1


def _dispatcher():
    while True:
        try:
            job = _q.popleft()
        except IndexError:
            time.sleep(0.3)
            continue
        threading.Thread(target=_worker, args=(job,), daemon=True).start()


def submit(user, conv, q, web=False, svc=0):
    q = (q or "").strip()
    if not q:
        return False, "问题为空"
    if is_banned(user):
        return False, "你已被限制使用 Assistant"
    if user in _jobs:
        return False, "上一个问题仍在回答中"
    if time.time() < _cb["until"]:
        return False, "AI 服务繁忙,请稍后再试"
    with _qlock:
        if len(_q) >= QMAX:
            return False, "排队已满,请稍后再试"
        job = _J(user, conv, q, web, svc)
        _jobs[user] = job
        _q.append(job)
    msg_add(conv, "u", q)
    return True, job


def ctx_usage(conv, svc):
    """返回 (已用 tokens 或 None, 窗口 tokens 或 0)。"""
    used = None
    try:
        v = _cfg("ctx_last_%d" % conv, "")
        used = int(v) if v else None
    except (TypeError, ValueError):
        used = None
    return used, svc_ctx(svc)


# ---------------- 初始化 / 启动 ----------------
def init(m, logger):
    """由 main.init 调用:建库、迁移旧 ctx、注册 AI 任务。"""
    global M, log, DB_PATH
    M, log = m, logger
    DB_PATH = os.path.join(M.DATA_DIR, "assistant.db")
    os.makedirs(M.DATA_DIR, exist_ok=True)
    c = _conn()
    c.executescript(SCHEMA)
    try:
        c.execute("ALTER TABLE convs ADD COLUMN svc INTEGER DEFAULT 0")
    except Exception:
        pass
    tabs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "ctx" in tabs:
        try:
            rows = c.execute("SELECT user,role,content,ts FROM ctx ORDER BY ts").fetchall()
            by = {}
            for r in rows:
                by.setdefault(r["user"], []).append(r)
            now = time.time()
            for u, rs in by.items():
                cur = c.execute(
                    "INSERT INTO convs(user,title,svc,created,updated) VALUES(?,?,?,?,?)",
                    (u, "历史对话", 0, now, now))
                cid = cur.lastrowid
                c.executemany("INSERT INTO msgs(conv,role,content,ts) VALUES(?,?,?,?)",
                              [(cid, r["role"], r["content"], r["ts"]) for r in rs])
            c.execute("DROP TABLE ctx")
            c.commit()
            log.info("Assistant:旧 ctx 已迁移为历史对话")
        except Exception:
            log.exception("Assistant ctx 迁移失败")
    for t in ("jobs", "rating"):
        if t in tabs:
            c.execute("DROP TABLE IF EXISTS %s" % t)
    try:
        c.execute("PRAGMA journal_mode=WAL")
    except Exception:
        pass
    c.commit()
    c.close()
    _ban_col()
    try:
        M.ai_register_task("assistant_checkq", "Assistant 审核·提问")
        M.ai_register_task("assistant_checka", "Assistant 审核·回答")
    except Exception:
        log.exception("Assistant 注册 AI 任务失败")
    for k, d in (("mod_q_on", "1"), ("mod_a_on", "1"), ("ast_prompt", "")):
        if _cfg(k, None) is None:
            _cfg_set(k, d)


def start():
    """启动调度线程与补跑线程(幂等)。"""
    if not _disp[0]:
        _disp[0] = True
        threading.Thread(target=_dispatcher, daemon=True).start()
        threading.Thread(target=_mod_replay, daemon=True).start()
    try:
        from . import rating
        rating.ensure_started()
    except Exception:
        log.exception("rating 启动失败")
