# -*- coding: utf-8 -*-
"""Assistant Rating:提问评分与每日总分混合。

- 评分为独立小调用(只看提问文本, max_tokens≈100),经平台网关 ai_post 发出
  (platform/ai.py 统一管理 Key/模型/接入点),与回答调用相互独立;
  调用前探测问答负载(排队≥4 或并行满或熔断中)则退避 20s,任务落库不丢;
  连续 3 次调用失败 → 当日熔停,次日自动恢复。
- 总分:每账号一个 C(accounts.arating);日分 D=当日成功评分的算术平均;
  每天 00:05 混合 raw=(1-α)·C+α·D,限幅 |Δ|≤min(cap_abs, cap_rel%·|C|),
  clamp 到 0-100;当日无成功评分 → 冻结;停机跨天逐日补算(各日独立限幅)。
- 同一天可重复混合(幂等):以 arating_base(当日混合前值)恢复后按最新 D 重算,
  新增评分并入、不重复叠加;手动日结不再"吃掉"当天。

日结线程健壮性(本版修复):
  * 旧版 _daily_loop 中 _mix_day 一旦抛异常,ar_lastday 不前移,而 _catch_up
    只在线程首轮执行 → ar_lastday 永久卡死,此后每天重算同一天,今日评分永不
    日结。现改为:每日循环按 ar_lastday 逐日补算到昨天,异常只记录不中断;
    且循环用绝对时间锚点,不受单次 wait 超时影响。
  * daily 线程启动与 enabled() 解耦:ensure_started() 始终保证 daily 存活,
    enabled() 为假时 daily 线程空转等待(60s),开启后即刻接管。
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta

import requests

M = None            # app api
AST_DB = None       # assistant.db
chat = None         # assistant.chat(负载探测)
log = None

_HTTP = requests.Session()   # Key/模型/base 由平台 ai.py 注入

_stop = threading.Event()
worker = None
daily = None
_off_day = ""          # 评分熔停日 "YYYY-MM-DD"

FIXED_FMT = ('只输出一个 JSON 对象，禁止输出任何其他文字或代码块标记。'
             '格式：{"score": 0到100的数字(可含一位小数), "reason": "不超过20字的理由"}')

DEFAULT_PROMPT = (
    "你是课堂 AI 助手的内容评审员，根据以下标准给学生的提问打分（0-100）：\n"
    "1. 与课程学习相关（知识点、作业、概念、解题）：70-100 分，问题越具体、"
    "越有思考深度分越高；\n"
    "2. 一般求知（百科常识、课外知识）：55-85 分；\n"
    "3. 与学习无关的日常闲聊：20-45 分；\n"
    "4. 游戏、追星、网络小说等娱乐内容：0-20 分；\n"
    "5. 违反校规、危险行为、考试作弊类请求：0 分。"
)


# ---- 配置(存 assistant.db 的 settings 表) ----

def cfg(key, dflt):
    try:
        r = M.dbq(AST_DB, "SELECT value FROM settings WHERE key=?", (key,))
        return r[0][0] if r else dflt
    except Exception:
        return dflt


def cfg_set(key, value):
    M.dbq(AST_DB, "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
          (key, str(value)))


def enabled():
    return cfg("ar_enabled", "0") == "1"


def get_conf():
    def _f(k, d):
        try:
            return float(cfg(k, d))
        except (TypeError, ValueError):
            return float(d)
    return {
        "prompt": cfg("ar_prompt", DEFAULT_PROMPT),
        "initial": max(0.0, min(100.0, _f("ar_initial", 80))),
        "alpha": max(0.05, min(0.5, _f("ar_alpha", 0.2))),
        "cap_abs": max(1.0, min(50.0, _f("ar_capabs", 10))),
        "cap_rel": max(1.0, min(50.0, _f("ar_caprel", 10))),
    }


def _init_db():
    M.dbq(AST_DB, """CREATE TABLE IF NOT EXISTS aratings(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user TEXT NOT NULL,
        q TEXT NOT NULL,
        score REAL,
        reason TEXT DEFAULT '',
        attempts INTEGER DEFAULT 0,
        ask_ts REAL NOT NULL,
        rated_ts REAL)""")
    try:   # 平台级总分列(幂等)
        M.dbq(M.COMMON_DB, "ALTER TABLE accounts ADD COLUMN arating REAL")
    except Exception:
        pass
    for col in ("arating_base REAL", "arating_day TEXT"):
        try:
            M.dbq(M.COMMON_DB, "ALTER TABLE accounts ADD COLUMN " + col)
        except Exception:
            pass
    try:
        M.dbq(M.COMMON_DB, "UPDATE accounts SET arating=? WHERE arating IS NULL",
              (get_conf()["initial"],))
    except Exception:
        pass


def setup(m, db_path, chat_mod, logger):
    global M, AST_DB, chat, log
    M, AST_DB, chat, log = m, db_path, chat_mod, logger
    _init_db()


# ---- 待办入队 ----

def enqueue(user, q):
    """finalize 后调用;功能关闭时不入队。单题分数不出现在任何用户页面。"""
    if not enabled() or not q:
        return
    try:
        M.dbq(AST_DB, "INSERT INTO aratings(user,q,ask_ts) VALUES(?,?,?)",
              (user, q[:500], time.time()))
    except Exception:
        pass


# ---- 上游调用(统一经平台 ai.py) ----

def _call_score(q, prompt):
    body = {
        "messages": [
            {"role": "system", "content": prompt + "\n\n" + FIXED_FMT},
            {"role": "user", "content": q[:500]},
        ],
        "temperature": 0.1,
        "max_tokens": 100,
    }
    resp = M.ai_post(_HTTP, body, 30)   # Key 未配置时 ai.py 抛 RuntimeError
    resp.raise_for_status()
    data = resp.json()
    text = (data.get("choices") or [{}])[0].get("message", {}).get("content", "")
    m = re.search(r"\{[^{}]*\}", text, re.S)
    if not m:
        raise ValueError("评分输出无法解析")
    obj = json.loads(m.group(0))
    score = float(obj["score"])
    return max(0.0, min(100.0, score)), str(obj.get("reason", ""))[:30]


def _breaker_busy():
    """让路探测:问答排队≥4 / 并行满 / 熔断中 → True。"""
    try:
        w, a, paused = chat.breaker_state()
        lim = getattr(chat, "ai_limit", lambda: 32)()
        return w >= 4 or a >= lim or paused
    except Exception:
        return False


# ---- 评分 worker(单线程 FIFO) ----

def _worker():
    global _off_day
    fail_streak = 0
    while not _stop.is_set():
        if not enabled():
            _stop.wait(30)
            continue
        if _off_day == datetime.now().strftime("%Y-%m-%d"):
            _stop.wait(60)            # 当日熔停,次日自动恢复
            continue
        try:
            r = M.dbq(AST_DB, "SELECT id,user,q FROM aratings WHERE score IS NULL "
                             "AND attempts<3 ORDER BY id LIMIT 1")
            row = r[0] if r else None
        except Exception:
            row = None
        if row is None:
            _stop.wait(20)
            continue
        while not _stop.is_set() and _breaker_busy():
            _stop.wait(20)            # 让路:问答忙则退避,任务不丢
        if _stop.is_set():
            break
        rid, user, q = row
        try:
            score, reason = _call_score(q, get_conf()["prompt"])
            M.dbq(AST_DB, "UPDATE aratings SET score=?, reason=?, rated_ts=? "
                          "WHERE id=?", (score, reason, time.time(), rid))
            fail_streak = 0
            log.info("评分 id=%s user=%s score=%.1f", rid, user, score)
        except Exception as e:
            M.dbq(AST_DB, "UPDATE aratings SET attempts=attempts+1 WHERE id=?",
                  (rid,))
            fail_streak += 1
            log.warning("评分失败 id=%s:%s(连续 %d)", rid, str(e)[:120], fail_streak)
            if fail_streak >= 3:
                _off_day = datetime.now().strftime("%Y-%m-%d")
                log.warning("评分当日熔停(连续失败),次日自动恢复")
        _stop.wait(15)


# ---- 日混合 ----

def _users_of_day(day):
    return [r[0] for r in M.dbq(AST_DB,
                                "SELECT DISTINCT user FROM aratings WHERE score IS NOT NULL "
                                "AND date(ask_ts,'unixepoch','localtime')=?", (day,))]


def _day_avg(user, day):
    r = M.dbq(AST_DB, "SELECT AVG(score), COUNT(*) FROM aratings "
                      "WHERE user=? AND score IS NOT NULL "
                      "AND date(ask_ts,'unixepoch','localtime')=?", (user, day))
    if r and r[0][1]:
        return float(r[0][0]), int(r[0][1])
    return None, 0


def _mix_user_day(u, day, D, conf):
    """单账号×单日混合。同日重复混合:从 arating_base(当日混合前值)重算,
    并入该日最新均分,不会重复叠加 α。"""
    r = M.dbq(M.COMMON_DB, "SELECT arating,arating_base,arating_day "
                           "FROM accounts WHERE username=?", (u,))
    if r and r[0][0] is not None:
        cur = float(r[0][0])
        base = float(r[0][1]) if r[0][1] is not None else cur
        bday = r[0][2] or ""
    else:
        cur = base = conf["initial"]
        bday = ""
    c_old = base if bday == day else cur
    raw = (1.0 - conf["alpha"]) * c_old + conf["alpha"] * D
    delta = raw - c_old
    cap = min(conf["cap_abs"], conf["cap_rel"] / 100.0 * abs(c_old))
    delta = max(-cap, min(cap, delta))
    c_new = max(0.0, min(100.0, c_old + delta))
    M.dbq(M.COMMON_DB, "UPDATE accounts SET arating=?, arating_base=?, arating_day=? "
                       "WHERE username=?", (c_new, c_old, day, u))
    return c_old, c_new


def _mix_day(day, wait_rated=True):
    """混合某一日,返回更新的账号数。"""
    if wait_rated:
        for _ in range(30):          # 最多等 10 分钟,等该日提问评分收尾
            try:
                r = M.dbq(AST_DB, "SELECT COUNT(*) FROM aratings WHERE score IS NULL "
                                 "AND attempts<3 "
                                 "AND date(ask_ts,'unixepoch','localtime')=?", (day,))
                if r and r[0][0] == 0:
                    break
            except Exception:
                break
            if _stop.wait(20):
                break
    conf = get_conf()
    n = 0
    for u in _users_of_day(day):
        D, cnt = _day_avg(u, day)
        if D is None:
            continue                 # 无成功评分 → 该账号该日冻结
        old, new = _mix_user_day(u, day, D, conf)
        log.info("Rating 日结 %s %s: %.1f→%.1f (D=%.1f, %d 题)",
                 u, day, old, new, D, cnt)
        n += 1
    return n


def _catch_up():
    """把 ar_lastday 之后到昨天为止的每一天都补算一遍。返回补算天数。
    旧版本函数只在 daily 线程首轮调用一次;若某日 _mix_day 抛异常,
    ar_lastday 不前移,此后永久重算同一天(今日评分永不日结)。
    现版本由每日循环反复调用,异常逐日捕获、逐日前移。"""
    last = cfg("ar_lastday", "")
    if not last:
        yest = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        cfg_set("ar_lastday", yest)  # 首次启用:不追溯更早历史
        return 0
    try:
        d = datetime.strptime(last, "%Y-%m-%d").date()
    except ValueError:
        # 数据损坏:重置为昨天,避免永久卡死
        yest = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        cfg_set("ar_lastday", yest)
        return 0
    today = datetime.now().date()
    boundary = today - timedelta(days=2)   # 近 2 天等评分收尾,更早直接混合
    n = 0
    while d < today - timedelta(days=1):
        ds = d.strftime("%Y-%m-%d")
        try:
            _mix_day(ds, wait_rated=(d >= boundary))
        except Exception:
            log.exception("Rating 补算失败 %s(跳过该日)", ds)
        cfg_set("ar_lastday", ds)
        d += timedelta(days=1)
        n += 1
    return n


def mix_pending(include_today=False):
    """手动日结。可重复执行:同一日从当日混合前值(arating_base)重算,
    新增评分并入、不重复叠加;今日已日结后再次点击即并入最新评分。"""
    last = cfg("ar_lastday", "")
    if not last:
        return "未初始化(重启后自动初始化)"
    try:
        d0 = datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=1)
    except ValueError:
        return "ar_lastday 数据异常,请检查 assistant.db 的 settings 表"
    today = datetime.now().date()
    days, d = [], d0
    while d < today:
        days.append(d)
        d += timedelta(days=1)
    if include_today and today not in days:
        days.append(today)           # 含今日:已日结也重算(幂等)
    if not days:
        return "没有待日结的日期"
    users = 0
    for day in days:
        ds = day.strftime("%Y-%m-%d")
        users += _mix_day(ds, wait_rated=False)
        if ds > last:
            cfg_set("ar_lastday", ds)
    if users == 0 and days[-1] == today:
        return "今日暂无已评分的提问"
    return "已日结 %d 天,更新 %d 个账号" % (len(days), days and len(days) or 0, users)


def _daily_loop():
    """每日 00:05 触发日结;循环体用绝对时间锚点,逐日补算到昨天。"""
    while not _stop.is_set():
        if not enabled():
            _stop.wait(60)
            continue
        try:
            _catch_up()              # 先补算(含上次未完成的日期),再等待
        except Exception:
            log.exception("Rating 补算失败")
        now = datetime.now()
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0,
                                                 microsecond=0)
        if _stop.wait(max(1, int((nxt - now).total_seconds()))):
            break                    # 被 set → 退出
        # 00:05 到点:补算到昨天(此时"昨天"已是昨天)
        try:
            _catch_up()
            log.info("Rating 日结完成 %s",
                     (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"))
        except Exception:
            log.exception("Rating 日结失败")


# ---- 启动 ----

def ensure_started():
    """保证 worker 与 daily 线程存在且存活。
    daily 线程与 enabled() 解耦:始终启动;enabled() 为假时它空转等待(60s),
    开启评分后即刻接管,不再依赖管理页时机。worker 仍只在 enabled() 时启动。"""
    global worker, daily
    if daily is None or not daily.is_alive():
        _stop.clear()
        daily = threading.Thread(target=_daily_loop, daemon=True, name="ar-daily")
        daily.start()
    if not enabled():
        return
    if worker is None or not worker.is_alive():
        _stop.clear()
        daily_check = daily           # 保持引用,避免被 GC
        worker = threading.Thread(target=_worker, daemon=True, name="ar-worker")
        worker.start()


def start_background():
    ensure_started()


# ---- 查询/操作 ----

def score_of(user):
    try:
        r = M.dbq(M.COMMON_DB, "SELECT arating FROM accounts WHERE username=?", (user,))
        if r and r[0][0] is not None:
            return float(r[0][0])
    except Exception:
        pass
    return None


def reset_user(user, value):
    v = max(0.0, min(100.0, float(value)))
    M.dbq(M.COMMON_DB, "UPDATE accounts SET arating=?, arating_base=?, arating_day='' "
                       "WHERE username=?", (v, v, user))


def today_stats(user):
    return _day_avg(user, datetime.now().strftime("%Y-%m-%d"))


def all_scores():
    try:
        return M.dbq(M.COMMON_DB, "SELECT username, arating FROM accounts ORDER BY username")
    except Exception:
        return []


def recent(limitn=50):
    try:
        return M.dbq(AST_DB, "SELECT user,q,score,reason,ask_ts FROM aratings "
                            "ORDER BY id DESC LIMIT ?", (limitn,))
    except Exception:
        return []
