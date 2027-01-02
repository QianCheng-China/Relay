# -*- coding: utf-8 -*-
"""Assistant Rating:总分混合(分数来源改为 chat.check_a)。
- 每次 Check-A 产出的分数经 add_score() 写入 aratings(已评分),参与当日混合。
- 总分:每账号一个 C(accounts.arating);日分 D=当日成功评分的算术平均;
  每天 00:05 混合 raw=(1-α)·C+α·D,限幅 |Δ|≤min(cap_abs, cap_rel%·|C|), clamp 0-100;
  当日无成功评分 → 冻结;停机跨天逐日补算(各日独立限幅)。
- 同一天可重复混合(幂等):以 arating_base(当日混合前值)重算。
- 日结健壮性:每日循环按 ar_lastday 逐日补算到昨天,异常逐日捕获、逐日前移。
对外:setup/add_score/ensure_started/mix_pending/score_of/reset_user/
     today_stats/all_scores/recent/get_conf/enabled。
"""
import threading
import time
from datetime import datetime, timedelta

M = None            # app api
AST_DB = None       # assistant.db
chat = None         # assistant.chat(未直接使用,保留参数兼容)
log = None

_stop = threading.Event()
worker = None
daily = None


# ---- 配置(存 assistant.db 的 settings 表) ----
def cfg(key, dflt):
    try:
        r = M.dbq(AST_DB, "SELECT value FROM settings WHERE key=?", (key,))
        return r[0][0] if r else dflt
    except Exception:
        return dflt


def cfg_set(key, value):
    M.dbq(AST_DB, "INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))


def enabled():
    return cfg("ar_enabled", "0") == "1"


def get_conf():
    def _f(k, d):
        try:
            return float(cfg(k, d))
        except (TypeError, ValueError):
            return float(d)

    return {
        "prompt": cfg("ar_prompt", ""),
        "initial": max(0.0, min(100.0, _f("ar_initial", 80))),
        "alpha": max(0.05, min(0.5, _f("ar_alpha", 0.2))),
        "cap_abs": max(1.0, min(50.0, _f("ar_capabs", 10))),
        "cap_rel": max(1.0, min(50.0, _f("ar_caprel", 10))),
    }


def _init_db():
    M.dbq(AST_DB, """CREATE TABLE IF NOT EXISTS aratings(
      id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT NOT NULL, q TEXT NOT NULL,
      score REAL, reason TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
      ask_ts REAL NOT NULL, rated_ts REAL)""")
    try:    # 平台级总分列(幂等)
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


# ---- 分数入口(由 chat.check_a 调用) ----
def add_score(user, q, score):
    """一次 Check-A 评分落地。写入 aratings(已评分),参与当日混合。"""
    if not enabled():
        return
    try:
        M.dbq(AST_DB, "INSERT INTO aratings(user,q,score,reason,ask_ts,rated_ts) "
              "VALUES(?,?,?,?,?,?)",
              (user, (q or "")[:500], max(0.0, min(100.0, float(score))), "",
               time.time(), time.time()))
        log.info("评分入账 user=%s score=%.1f", user, float(score))
    except Exception:
        log.exception("add_score 失败")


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
    """单账号×单日混合。同日重复混合:从 arating_base 重算,不重复叠加 α。"""
    r = M.dbq(M.COMMON_DB, "SELECT arating,arating_base,arating_day FROM accounts "
                           "WHERE username=?", (u,))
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
        for _ in range(30):    # 最多等 10 分钟,等该日评分收尾
            try:
                r = M.dbq(AST_DB, "SELECT COUNT(*) FROM aratings WHERE score IS NULL "
                                  "AND attempts<3 AND date(ask_ts,'unixepoch','localtime')=?",
                          (day,))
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
            continue    # 无成功评分 → 该账号该日冻结
        old, new = _mix_user_day(u, day, D, conf)
        log.info("Rating 日结 %s %s: %.1f→%.1f (D=%.1f, %d 题)", u, day, old, new, D, cnt)
        n += 1
    return n


def _catch_up():
    """把 ar_lastday 之后到昨天为止逐日补算。返回补算天数。"""
    last = cfg("ar_lastday", "")
    if not last:
        yest = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        cfg_set("ar_lastday", yest)    # 首次启用:不追溯更早历史
        return 0
    try:
        d = datetime.strptime(last, "%Y-%m-%d").date()
    except ValueError:
        yest = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        cfg_set("ar_lastday", yest)
        return 0
    today = datetime.now().date()
    boundary = today - timedelta(days=2)    # 近 2 天等评分收尾,更早直接混合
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
    """手动日结。可重复执行:同一日从 arating_base 重算,新增评分并入。"""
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
        days.append(today)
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
    return "已日结 %d 天,更新 %d 个账号" % (len(days), users)


def _daily_loop():
    """每日 00:05 触发日结;循环体用绝对时间锚点,逐日补算到昨天。"""
    while not _stop.is_set():
        if not enabled():
            _stop.wait(60)
            continue
        try:
            _catch_up()
        except Exception:
            log.exception("Rating 补算失败")
        now = datetime.now()
        nxt = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
        if _stop.wait(max(1, int((nxt - now).total_seconds()))):
            break
        try:
            _catch_up()
            log.info("Rating 日结完成 %s",
                     (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"))
        except Exception:
            log.exception("Rating 日结失败")


# ---- 启动 ----
def ensure_started():
    """保证 daily 线程存在且存活;与 enabled() 解耦,开启评分后即刻接管。"""
    global daily
    if daily is None or not daily.is_alive():
        _stop.clear()
        daily = threading.Thread(target=_daily_loop, daemon=True, name="ar-daily")
        daily.start()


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
        return M.dbq(M.COMMON_DB,
                     "SELECT username, arating FROM accounts ORDER BY username")
    except Exception:
        return []


def recent(limitn=50):
    try:
        return M.dbq(AST_DB, "SELECT user,q,score,reason,ask_ts FROM aratings "
                             "ORDER BY id DESC LIMIT ?", (limitn,))
    except Exception:
        return []
