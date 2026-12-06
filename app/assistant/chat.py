# -*- coding: utf-8 -*-
"""Assistant 问答核心:排队/熔断/动态并行池/上游调用。
- 上游调用统一经平台网关 api.ai_post(platform/ai.py):
  Key/模型/接入点(ai_base)由 ai.py 集中管理,本模块不直连、不读 Key。
- 系统提示词与输出上限可在管理端调整(assistant.db settings,下一条提问即生效):
  sys_prompt(留空回落内置默认)、ai_max_tokens(100-4096)。
- 熔断语义(管理端可调,即时生效):
  等待排队数 >= breaker_pause() → 暂停接受新提问(enter_queue 返回 False);
  回落到 < breaker_resume() → 自动恢复(_release/_drop_wait 时检查)。
- 并行上限 ai_limit() 动态读取 assistant settings(ai_concurrency);
  reload_params() 重建执行池,旧池在途任务自然完成。
- job 契约(main.py 依赖):
  job_get→None|{state:'wait'/'done',qtext,answer,note,err,ts};
  job_set(user,state,qtext,answer='',note='',err='')。
- 回调契约(setup 传入):
  ctx_rounds()→int;ctx_load(user,rounds)→[(q,a)...];
  ctx_append(user,q,a);finalize(user,qtext,answer,usage,t0)→note字符串。
"""
import json
import threading
import time

import requests

AI_CONCURRENCY_DEFAULT = 32
BREAKER_PAUSE_DEFAULT = 64
BREAKER_RESUME_DEFAULT = 32
AI_CONCURRENCY = AI_CONCURRENCY_DEFAULT   # 兼容旧引用(显示用);运行值一律用 ai_limit()

RESULT_TTL = 3600        # 回答保留时长(秒);main.py 以 RESULT_TTL*2 判断“上次回答”按钮
BUSY_STALE = 300         # 排队超时(秒);/result 据此把僵尸 wait job 标记超时
API_TIMEOUT = 45         # 单次上游调用超时(秒)
MAX_TOKENS_DEFAULT = 1200
MAX_TOKENS = MAX_TOKENS_DEFAULT           # 兼容旧引用;运行值一律用 out_tokens()
MAX_TOKENS_MIN, MAX_TOKENS_MAX = 100, 4096

# 内置默认系统提示词(管理端「AI 提示词」留空保存时回落到此)
SYSTEM_PROMPT = ("你是课堂里的学习助手,面向中学生。请用简洁、准确、适合学生的中文回答, "
                 "正确使用 Markdown;数学公式用 $...$ 或 $$...$$;"
                 "不讨论与学习无关的娱乐话题,不提供违反校规或危险行为的指引。")

_HTTP = requests.Session()   # 复用连接池;Key/模型/base 由平台 ai.py 注入

_M = None
_LOG = None
_DB = None
_CB = {}

_pool = None
_pool_lock = threading.Lock()
_q_lock = threading.Lock()
_j_lock = threading.Lock()
_waiting = 0
_active = 0
_paused = False
_jobs = {}


def setup(m, log, db_path, callbacks):
    global _M, _LOG, _DB, _CB
    _M, _LOG, _DB, _CB = m, log, db_path, dict(callbacks or {})


# ---- 可调参数(assistant.db settings,列名 key/value,即时生效) ----
def _cfg_int(key, dflt):
    try:
        r = _M.dbq(_DB, "SELECT value FROM settings WHERE key=?", (key,))
        return int(str(r[0][0]).strip())
    except Exception:
        return dflt


def _cfg_str(key, dflt):
    try:
        r = _M.dbq(_DB, "SELECT value FROM settings WHERE key=?", (key,))
        v = str(r[0][0]).strip() if r else ""
        return v or dflt
    except Exception:
        return dflt


def ai_limit():
    return max(1, min(128, _cfg_int("ai_concurrency", AI_CONCURRENCY_DEFAULT)))


def breaker_pause():
    return max(2, min(500, _cfg_int("breaker_pause", BREAKER_PAUSE_DEFAULT)))


def breaker_resume():
    return max(1, min(500, _cfg_int("breaker_resume", BREAKER_RESUME_DEFAULT)))


def system_prompt():
    """生效的系统提示词:管理端可改,留空恢复内置默认。"""
    return _cfg_str("sys_prompt", SYSTEM_PROMPT)


def out_tokens():
    """生效的输出上限:管理端可改(100-4096,glm-4-flash 系列单次输出约 4095 封顶)。"""
    return max(MAX_TOKENS_MIN, min(MAX_TOKENS_MAX,
                                   _cfg_int("ai_max_tokens", MAX_TOKENS_DEFAULT)))


def reload_params():
    """管理端保存运行参数后调用:重建并行执行池(旧池在途任务自然完成)。"""
    try:
        _respawn_pool()
    except Exception:
        pass


# ---- 动态执行池 ----
def _get_pool():
    global _pool
    with _pool_lock:
        if _pool is None:
            from concurrent.futures import ThreadPoolExecutor
            _pool = ThreadPoolExecutor(max_workers=ai_limit(), thread_name_prefix="ai")
        return _pool


def _respawn_pool():
    global _pool
    with _pool_lock:
        old, _pool = _pool, None
    if old is not None:
        old.shutdown(wait=False)


# ---- 状态 ----
def breaker_state():
    with _q_lock:
        return _waiting, _active, _paused


def job_set(user, state, qtext, answer="", note="", err=""):
    with _j_lock:
        _jobs[user] = {"state": state, "qtext": qtext, "answer": answer,
                       "note": note, "err": err, "ts": time.time()}


def job_get(user):
    with _j_lock:
        j = _jobs.get(user)
        return dict(j) if j else None


def enter_queue():
    global _paused, _waiting
    with _q_lock:
        if _paused:
            return False                      # 已熔断 → 拒绝新提问
        if _waiting >= breaker_pause():       # 排队达到触发阈值 → 熔断
            _paused = True
            _LOG.warning("熔断:排队 %d ≥ %d,暂停接受新提问", _waiting, breaker_pause())
            return False
        _waiting += 1
        return True


def _take_slot():
    """worker 开跑:排队 → 并行。"""
    global _waiting, _active
    with _q_lock:
        _waiting = max(0, _waiting - 1)
        _active += 1


def _release():
    """worker 收尾:并行 -1;熔断中且排队 < 解除阈值 → 恢复。"""
    global _active, _paused
    with _q_lock:
        _active = max(0, _active - 1)
        if _paused and _waiting < breaker_resume():
            _paused = False
            _LOG.info("熔断解除:排队 %d < %d,恢复接受提问", _waiting, breaker_resume())


def _drop_wait():
    """提交失败时归还排队名额(enter_queue 已计数)。"""
    global _waiting, _paused
    with _q_lock:
        _waiting = max(0, _waiting - 1)
        if _paused and _waiting < breaker_resume():
            _paused = False


# ---- 上游调用(统一经平台网关 ai.py) ----
def _messages(user, qtext):
    msgs = [{"role": "system", "content": system_prompt()}]
    try:
        rounds = int(_CB.get("ctx_rounds", lambda: 0)())
    except Exception:
        rounds = 0
    if rounds > 0:
        try:
            for q, a in (_CB.get("ctx_load", lambda u, r: [])(user, rounds) or []):
                msgs.append({"role": "user", "content": q})
                msgs.append({"role": "assistant", "content": a})
        except Exception:
            pass
    msgs.append({"role": "user", "content": qtext})
    return msgs


def _call_api(msgs, allow_web):
    body = {"messages": msgs, "temperature": 0.7, "max_tokens": out_tokens()}
    if allow_web:
        body["tools"] = [{"type": "web_search",
                          "web_search": {"enable": True, "search_result_count": 5}}]
    resp = _M.ai_post(_HTTP, body, API_TIMEOUT)   # Key 未配置时 ai.py 抛 RuntimeError
    resp.raise_for_status()
    data = resp.json()
    text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    usage = data.get("usage") or {}
    tokens = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
    return (text or "").strip(), tokens


def _run(user, qtext, allow_web):
    _take_slot()
    t0 = time.time()
    try:
        msgs = _messages(user, qtext)
        note_extra = ""
        try:
            answer, tokens = _call_api(msgs, allow_web)
        except Exception:
            if not allow_web:
                raise
            note_extra = "（联网搜索暂不可用，已用本地知识回答）"
            answer, tokens = _call_api(msgs, False)   # 降级:无联网重答一次
        if not answer:
            raise RuntimeError("模型未返回内容")
        note = ""
        try:
            note = _CB.get("finalize", lambda *a: "")(user, qtext, answer, tokens, t0) or ""
        except Exception:
            _LOG.exception("finalize 回调失败")
        if note_extra:
            note = (note + " · " + note_extra).strip(" ·")
        job_set(user, "done", qtext, answer=answer, note=note)
        try:
            _CB.get("ctx_append", lambda *a: None)(user, qtext, answer)
        except Exception:
            pass
        _LOG.info("回答 user=%s len=%d tok=%d %.1fs", user, len(answer), tokens,
                  time.time() - t0)
    except Exception as e:
        job_set(user, "done", qtext, err=str(e)[:200] or "调用失败")
        _LOG.warning("回答失败 user=%s:%s", user, str(e)[:150])
    finally:
        _release()


def submit(user, qtext, allow_web):
    try:
        _get_pool().submit(_run, user, qtext, bool(allow_web))
    except Exception as e:
        _drop_wait()
        job_set(user, "done", qtext, err="提交失败:%s" % str(e)[:120])
        _LOG.warning("提交失败 user=%s:%s", user, str(e)[:150])
