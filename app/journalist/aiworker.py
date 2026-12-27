# -*- coding: utf-8 -*-
"""AI 处理:概要/要点/标签(不改写正文)、主题匹配、逐段中英对照、每日计数、串行队列。
Key 与 Assistant/Resource 共用:单线程、篇间让步;Key 未配置/无效 → 全局静默 10 分钟后自动重试。"""
import json
import re
import time

from . import core, textproc

PROMPT = ("你是新闻编辑。只输出一个 JSON 对象,不要 markdown、不要解释。\n"
          "标题:<%s>\n正文:%s\n\n输出字段:\n"
          "- title_zh:中文标题,≤40 字;原文是中文则与原标题一致\n"
          "- summary:中文概要,100–150 字,只依据原文,不添加原文没有的信息\n"
          "- points:3–5 条中文要点,每条 ≤40 字\n"
          "- tags:3–6 个中文标签(名词)\n"
          '格式:{"title_zh":"…","summary":"…","points":["…"],"tags":["…"]}')


def _day():
    day = time.strftime("%Y-%m-%d")
    r = core.q("SELECT v FROM j_meta WHERE k='j_ai_day'")
    if not r or r[0][0] != day:
        core.setk("j_ai_day", day)
        core.setk("j_ai_n", 0)
        core.setk("j_trans_n", 0)


def summarize_one(aid):
    title, text, src_tags = core.q("SELECT title,text,tags FROM j_articles WHERE id=?", (aid,))[0]
    prompt = PROMPT % (title, text[:6000])
    d = None
    for attempt in (1, 2):
        c = core.ai_call(prompt, max_tokens=800, timeout=60)
        c = re.sub(r"^```(?:json)?|```$", "", c.strip(), flags=re.I | re.M).strip()
        try:
            d = json.loads(c[c.find("{"):c.rfind("}") + 1])
            break
        except Exception:
            if attempt == 2:
                raise
            prompt += "\n(上次输出不是合法 JSON,请严格输出 JSON)"
    ai_tags = [str(x)[:12] for x in (d.get("tags") or []) if x][:6]
    tags = list(dict.fromkeys(ai_tags + list(src_tags and json.loads(src_tags) or [])))[:8]
    tzh, summ = str(d.get("title_zh", ""))[:60], str(d.get("summary", ""))[:400]
    pts = [str(x)[:60] for x in (d.get("points") or []) if x][:5]
    core.q("UPDATE j_articles SET title_zh=?,summary=?,points=?,tags=?,topics=?,ai_state='ok',ai_err='' "
           "WHERE id=?", (tzh, summ, json.dumps(pts, ensure_ascii=False),
                         json.dumps(tags, ensure_ascii=False), json.dumps(match(title, tzh, summ, tags)), aid))
    core.bump("j_ai_n")


def match(title, tzh, summ, tags):
    """主题匹配:对 标题/中文标题/概要/标签 计关键词命中数,取前 j_topic_max 个。"""
    hay = " ".join([title or "", tzh or "", summ or ""] + list(tags or [])).lower()
    hits = []
    for tid, kw in core.q("SELECT id,kw FROM j_topics WHERE enabled=1"):
        ks = [k.strip().lower() for k in re.split(r"[,，\s]+", kw or "") if k.strip()]
        n = sum(1 for k in ks if k in hay)
        if n:
            hits.append((n, tid))
    hits.sort(reverse=True)
    return [tid for _n, tid in hits[:core.setting("j_topic_max", 3)]]


def retopic():
    for aid, title, tzh, summ, tags in core.q(
            "SELECT id,title,title_zh,summary,tags FROM j_articles WHERE ai_state='ok'"):
        core.q("UPDATE j_articles SET topics=? WHERE id=?",
               (json.dumps(match(title, tzh, summ, json.loads(tags or "[]"))), aid))


# ---------------- 逐段中英对照 ----------------
def request_translation(aid):
    """读者/管理页触发入队(队列上限 20)。返回 (ok, msg)。"""
    r = core.q("SELECT lang,trans,trans_state FROM j_articles WHERE id=?", (aid,))
    if not r:
        return False, "文章不存在"
    if r[0][0] != "en":
        return False, "只有英文文章提供中英对照"
    if r[0][1]:
        return True, "已有译文"
    if r[0][2] == "todo":
        return True, "已在翻译队列"
    if core.q("SELECT count(*) FROM j_articles WHERE trans_state='todo'")[0][0] >= 20:
        return False, "翻译队列已满,稍后再试"
    core.q("UPDATE j_articles SET trans_state='todo',trans_err='' WHERE id=?", (aid,))
    return True, "已加入翻译队列"


def trans_batch(n=10):
    """管理页批量:最近 n 篇英文文章入翻译队列。返回入队数。"""
    ids = [r[0] for r in core.q("SELECT id FROM j_articles WHERE lang='en' AND trans_state='' AND trans='' "
                                "ORDER BY fetched DESC LIMIT ?", (n,))]
    for aid in ids:
        core.q("UPDATE j_articles SET trans_state='todo' WHERE id=?", (aid,))
    return len(ids)


def retry_translation():
    core.q("UPDATE j_articles SET trans_state='todo',trans_err='' WHERE trans_state='err'")


def translate_one(aid):
    """正文 <p> 全局序号对齐翻译:按 ~2200 字符分块,一次 AI 调用/块;存 {段号: 译文}。"""
    pages = core.q("SELECT pages FROM j_articles WHERE id=?", (aid,))[0][0]
    body = "".join(json.loads(pages or "[]"))
    texts = [textproc.txt(m.group(1)) for m in textproc.P.finditer(body)]
    idxs = [i for i, t in enumerate(texts) if t]
    if not idxs:
        core.q("UPDATE j_articles SET trans_state='err',trans_err='无可译段落' WHERE id=?", (aid,))
        return "err"
    chunks, cur, curc = [], [], 0
    for i in idxs:
        L = len(texts[i])
        if cur and curc + L > 2200:
            chunks.append(cur)
            cur, curc = [], 0
        cur.append(i)
        curc += L
    if cur:
        chunks.append(cur)
    out, errs = {}, 0
    for ch in chunks:
        chars = sum(len(texts[i]) for i in ch)
        prompt = ("你是专业翻译。把数组中每项的 en(段落)译成中文:忠实原意、不增删,保留数字与专名。\n"
                  '只输出 JSON 数组,每项 {"i":段号,"zh":"译文"},数量与输入一致。\n输入:'
                  + json.dumps([{"i": i, "en": texts[i]} for i in ch], ensure_ascii=False))
        try:
            c = core.ai_call(prompt, max_tokens=min(4000, 300 + int(chars * 1.2)), temperature=0.2)
            arr = json.loads(c[c.find("["):c.rfind("]") + 1])
            for it in arr:
                if isinstance(it, dict) and "i" in it and "zh" in it:
                    out[str(int(it["i"]))] = str(it["zh"])[:2000]
        except RuntimeError as e:
            if str(e).startswith("nokey"):
                raise
            errs += 1
        except Exception:
            errs += 1
    if not out:
        core.q("UPDATE j_articles SET trans_state='err',trans_err=? WHERE id=?", ("%d 块全部失败" % errs, aid))
        return "err"
    core.q("UPDATE j_articles SET trans=?,trans_state='ok',trans_err=? WHERE id=?",
           (json.dumps(out, ensure_ascii=False), ("%d/%d 块失败" % (errs, len(chunks))) if errs else "", aid))
    core.bump("j_trans_n")
    return "ok"


def _fail(err_col, state_col, aid, e):
    """失败记账:ai_err/trans_err 形如 nN:信息;两次以内回到 todo,第三次置 err。"""
    prev = core.q("SELECT %s FROM j_articles WHERE id=?" % err_col, (aid,))[0][0] or ""
    n = int(prev[1:prev.find(":")]) if prev.startswith("n") and ":" in prev else 0
    core.q("UPDATE j_articles SET %s=?,%s=? WHERE id=?" % (state_col, err_col),
           ("todo" if n < 2 else "err", "n%d:%s" % (n + 1, str(e)[:80]), aid))


def _run_one(aid, fn, err_col, state_col, pause):
    """跑一篇:成功 → 篇间让步;nokey → 全局静默 10 分钟(文章保持 todo,自动重试);其它失败记账。"""
    core.set_state(ai="running", ai_aid=aid)
    try:
        fn(aid)
        core.set_state(ai_err="")
        time.sleep(pause)
        return "ok"
    except Exception as e:
        if str(e).startswith("nokey"):
            core.NOAI_UNTIL[0] = time.time() + 600
            core.set_state(ai_err="AI 不可用(10 分钟后自动重试):%s" % str(e)[6:86])
            return "nokey"
        _fail(err_col, state_col, aid, e)
        return "err"
    finally:
        core.set_state(ai="idle")


def ai_loop_once():
    """串行工人一步:概要队列优先(受每日上限;到上限则让位),其次翻译队列(独立上限)。"""
    if core.noai():
        return "idle"
    _day()
    row = core.q("SELECT id FROM j_articles WHERE ai_state='todo' ORDER BY fetched LIMIT 1")
    if row and core.setting("j_ai_n", 0) < core.setting("j_daily_cap", 200):
        return _run_one(row[0][0], summarize_one, "ai_err", "ai_state", 1.5)
    row = core.q("SELECT id FROM j_articles WHERE trans_state='todo' ORDER BY fetched LIMIT 1")
    if row and core.setting("j_trans_n", 0) < core.setting("j_trans_daily", 30):
        return _run_one(row[0][0], translate_one, "trans_err", "trans_state", 3.0)
    return "idle"
