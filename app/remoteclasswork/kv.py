# -*- coding: utf-8 -*-
"""Classworks KV 客户端(令牌/鉴权双模式)+ 当日数据缓存 + 写回。"""
import base64
import json
import os
import threading
import time
from datetime import datetime

DEF_BASE = "https://kv-service.wuyuan.dev"
REFRESH_URL = "https://openid.zero-cat.dev/api/accounts/refresh"
FETCH_TTL = 30

M = None
log = None
_db_path = None
sget = sset = None
hooks = {}
_sess = None
_sess_lock = threading.Lock()
_tok = {"val": "", "exp": 0}
_tok_lock = threading.Lock()
CACHE = {"ts": 0.0, "date": "", "data": None, "err": ""}
_cache_lock = threading.Lock()
_fetch_lock = threading.Lock()
CACHE_PATH = None


class KVError(RuntimeError):
    pass


class TokenDead(KVError):
    pass


def setup(m, logger, db_path, _sget, _sset, hook_map):
    global M, log, _db_path, sget, sset, hooks, CACHE_PATH
    M, log, _db_path, sget, sset, hooks = m, logger, db_path, _sget, _sset, hook_map
    CACHE_PATH = os.path.join(m.DATA_DIR, "cache.json")
    _load_cache()


def mode():
    return "token" if sget("rc_token") else "auth"


def token_exp(tok):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        obj = json.loads(base64.urlsafe_b64decode(p.encode()).decode("utf-8", "ignore"))
        return float(obj.get("exp") or 0)
    except Exception:
        return 0


def token_remaining():
    tok = sget("rc_token")
    if not tok:
        return None
    return token_exp(tok) - time.time()


def _http():
    global _sess
    with _sess_lock:
        if _sess is None:
            import requests as http
            _sess = http.Session()
    return _sess


def _auth_fetch():
    ns, pw, aid = sget("namespace"), sget("password"), sget("app_id")
    if not (ns and aid):
        raise KVError("缺少 namespace / appId")
    try:
        r = _http().post((sget("base_url") or DEF_BASE).rstrip("/") + "/apps/auth/token",
                         json={"namespace": ns, "password": pw, "appId": aid}, timeout=15)
    except Exception as e:
        raise KVError("鉴权失败：" + str(e)[:120])
    if r.status_code != 200:
        raise KVError("鉴权被拒(HTTP %d)" % r.status_code)
    tok = (r.json() or {}).get("token") or ""
    if not tok:
        raise KVError("响应缺少 token")
    with _tok_lock:
        _tok.update({"val": tok, "exp": token_exp(tok)})
    return tok


def _try_refresh():
    rt = sget("refresh_token")
    if not rt:
        return False
    try:
        r = _http().post(REFRESH_URL, json={"refresh_token": rt}, timeout=15)
        if r.ok:
            j = r.json() or {}
            tok = j.get("token") or j.get("access_token") or ""
            if tok:
                sset("rc_token", tok)
                with _tok_lock:
                    _tok.update({"val": tok, "exp": token_exp(tok)})
                return True
    except Exception:
        pass
    return False


def _get_token():
    with _tok_lock:
        if _tok["val"] and (_tok["exp"] == 0 or time.time() < _tok["exp"] - 60):
            return _tok["val"]
    if mode() == "token":
        return sget("rc_token")
    return _auth_fetch()


def _invalidate():
    with _tok_lock:
        _tok.update({"val": "", "exp": 0})


def kv_request(method, path, data=None, timeout=25, _tries=2):
    base = (sget("base_url") or DEF_BASE).rstrip("/")
    r = None
    for attempt in range(_tries + 1):
        tok = _get_token()
        try:
            r = _http().request(method, base + path, json=data,
                                headers={"Authorization": "Bearer " + tok}, timeout=timeout)
        except Exception as e:
            if attempt < _tries:
                time.sleep(2)
                continue
            raise KVError("网络错误：" + str(e)[:120])
        if r.status_code == 401:
            if attempt < _tries:
                _invalidate()
                if mode() == "token":
                    if not _try_refresh():
                        raise TokenDead("令牌已失效且无法续期")
                    time.sleep(1)
                    continue
                raise TokenDead("令牌已失效")
        if r.status_code == 429 and attempt < _tries:
            try:
                ra = float(r.headers.get("retry-after") or 3)
            except (TypeError, ValueError):
                ra = 3
            time.sleep(min(15, ra))
            continue
        return r
    raise KVError("重试后仍失败(HTTP %s)" % getattr(r, "status_code", "?"))


def _today():
    return datetime.now().strftime("%Y%m%d")


def _load_cache():
    try:
        with open(CACHE_PATH, "r", encoding="utf-8") as f:
            j = json.load(f)
        CACHE.update({"ts": float(j.get("ts") or 0), "date": str(j.get("date") or ""),
                      "data": j.get("data")})
    except Exception:
        pass


def _persist():
    try:
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump({"ts": CACHE["ts"], "date": CACHE["date"], "data": CACHE["data"]},
                      f, ensure_ascii=False)
    except Exception:
        pass


def snapshot():
    with _cache_lock:
        return dict(CACHE)


def set_err(msg):
    with _cache_lock:
        CACHE["err"] = (msg or "")[:200]


def fetch_today(force=False, quick=False):
    """_cache_lock 不可重入:锁内判断 → 锁外请求 → 锁内回写。"""
    today = _today()
    with _cache_lock:
        fresh = (CACHE["data"] is not None and CACHE["date"] == today
                 and time.time() - CACHE["ts"] < FETCH_TTL)
        if fresh and not force:
            return dict(CACHE), CACHE.get("err") or ""
    if not _fetch_lock.acquire(timeout=15 if force else 0.2):
        return snapshot(), snapshot().get("err") or ""
    try:
        r = kv_request("GET", "/kv/classworks-data-" + today,
                       timeout=8 if quick else 25, _tries=1 if quick else 2)
        if r.status_code == 404:
            data = {"homework": {}, "attendance": {}}
        elif r.status_code == 200:
            data = r.json() or {}
        else:
            raise KVError("读取失败(HTTP %d)" % r.status_code)
        with _cache_lock:
            CACHE.update({"ts": time.time(), "date": today, "data": data, "err": ""})
            _persist()
            hooks["register_subjects"](list((data.get("homework") or {}).keys()))
        return dict(CACHE), ""
    except TokenDead as e:
        set_err(str(e))
        return snapshot(), str(e)
    except Exception as e:
        set_err(str(e))
        return snapshot(), CACHE["err"]


def ensure_fresh():
    with _cache_lock:
        empty = CACHE["data"] is None
        stale = CACHE["date"] != _today() or time.time() - CACHE["ts"] >= FETCH_TTL
    if empty:
        fetch_today(quick=True)
    elif stale:
        threading.Thread(target=fetch_today, daemon=True).start()


def save_subject(subject, content):
    key = "/kv/classworks-data-" + _today()
    try:
        r = kv_request("GET", key)
        if r.status_code == 200:
            data = r.json() or {}
        elif r.status_code == 404:
            data = {"homework": {}, "attendance": {}}
        else:
            return False, "读取失败(HTTP %d)" % r.status_code
        hw = dict(data.get("homework") or {})
        entry = dict(hw.get(subject) or {})
        entry["content"] = content
        hw[subject] = entry
        data["homework"] = hw
        pr = kv_request("POST", key, data)
        if pr.status_code not in (200, 201):
            return False, "写回失败(HTTP %d)" % pr.status_code
        with _cache_lock:
            CACHE.update({"ts": time.time(), "date": _today(), "data": data, "err": ""})
            _persist()
        hooks["register_subjects"]([subject])
        log.info("作业已写回 %s", subject)
        return True, ""
    except TokenDead as e:
        return False, str(e)
    except Exception as e:
        return False, "保存失败：" + str(e)[:150]


def test_connection():
    out = ["模式：" + ("令牌" if mode() == "token" else "鉴权")]
    try:
        tok = _get_token()
        exp = token_exp(tok) if mode() == "token" else _tok.get("exp", 0)
        if exp:
            rem = exp - time.time()
            out.append("令牌:%s" % ("已过期" if rem <= 0 else "剩余 %.1f 天" % (rem / 86400)))
        else:
            out.append("令牌:成功")
        r = kv_request("GET", "/kv/_keys")
        if r.status_code != 200:
            out.append("键名:失败(HTTP %d)" % r.status_code)
            return out
        try:
            keys = r.json()
        except Exception:
            keys = []
        if isinstance(keys, dict):
            keys = keys.get("keys") or keys.get("data") or []
        cwk = [k for k in keys if isinstance(k, str) and k.startswith("classworks-data-")]
        out.append("键名:共 %d(作业键 %d)" % (len(keys), len(cwk)))
        if cwk:
            latest = sorted(cwk)[-1]
            r2 = kv_request("GET", "/kv/" + latest)
            if r2.status_code == 200:
                out.append("试读 %s:成功(学科 %d)"
                           % (latest, len((r2.json() or {}).get("homework") or {})))
            else:
                out.append("试读:HTTP %d" % r2.status_code)
        else:
            out.append("尚无作业键")
    except Exception as e:
        out.append("失败:" + str(e)[:150])
    return out
