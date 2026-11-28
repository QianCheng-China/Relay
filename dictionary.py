# -*- coding: utf-8 -*-
"""
Relay Dictionary 模块：mobi/prc 词典查询
数据：data/dictionary/{dict.db, dict.log, dictsource/, last_extract_*.html}
管线（自带 MOBI/PalmDOC 解析器，零第三方依赖）：
  BOOKMOBI 解析 → 剥 trailing entries → PalmDOC 解压 → 剥 head/guide/frameset
  → 三级自适应词条切分（idx:entry / h1-h4 / hr+<b>）→ 清洗 → SQLite 入库
查询：精确 → 前缀 → 包含；首 3 条展开，其余 <details> 折叠；历史按用户存 10 条。

CTU 变更：bp 移至模块级；UI 文案精简。
"""
import html as _htmlmod
import os, re, sqlite3, threading, time
from datetime import datetime
from html import escape as esc
from urllib.parse import quote
from flask import Blueprint, redirect, request

M = None
DICT_DB = DICT_LOG = DICT_SRC = None
log = None

bp = Blueprint("dict", __name__)

SRC_EXTS = (".mobi", ".prc", ".azw", ".azw3")
MAX_FILE_MB = 120
IMPORT_COMMIT = 2000
MIN_BODY_TEXT = 10
MIN_ENTRIES = 10


def init(m, ast=None):
    global M, DICT_DB, DICT_LOG, DICT_SRC, log
    M = m
    DICT_DB = os.path.join(M.DIR_DICT, "dict.db")
    DICT_LOG = os.path.join(M.DIR_DICT, "dict.log")
    DICT_SRC = os.path.join(M.DIR_DICT, "dictsource")
    os.makedirs(DICT_SRC, exist_ok=True)
    log = M._mklog("relay.dict", DICT_LOG)
    init_db()


def init_db():
    M.dbq(DICT_DB, """CREATE TABLE IF NOT EXISTS books(
        book_id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT UNIQUE, entries INTEGER DEFAULT 0, imported_at TEXT DEFAULT '')""")
    M.dbq(DICT_DB, """CREATE TABLE IF NOT EXISTS entries(
        book_id INTEGER NOT NULL, headword TEXT NOT NULL,
        headword_norm TEXT NOT NULL, content_html TEXT NOT NULL)""")
    M.dbq(DICT_DB, """CREATE TABLE IF NOT EXISTS history(
        user TEXT NOT NULL, q TEXT NOT NULL, ts REAL NOT NULL)""")
    try:
        M.dbq(DICT_DB, "CREATE INDEX IF NOT EXISTS idx_norm ON entries(headword_norm)")
    except Exception:
        pass

# ================= MOBI / PalmDOC 解析器 =================
def _pdb_records(data):
    num = int.from_bytes(data[76:78], "big")
    offs = []
    for i in range(num):
        offs.append(int.from_bytes(data[78 + i * 8:82 + i * 8], "big"))
    offs.append(len(data))
    return [(offs[i], offs[i + 1]) for i in range(num)]


def _palmdec(data):
    out = bytearray()
    i, n = 0, len(data)
    while i < n:
        b = data[i]; i += 1
        if b == 0:
            out.append(0)
        elif b <= 8:
            out += data[i:i + b]; i += b
        elif b <= 0x7F:
            out.append(b)
        elif b <= 0xBF:
            if i >= n:
                break
            b2 = data[i]; i += 1
            dist = (((b << 8) | b2) >> 3) & 0x7FF
            ln = (b2 & 7) + 3
            for _ in range(ln):
                out.append(out[-dist])
        else:
            out.append(0x20)
            out.append(b ^ 0x80)
    return bytes(out)


def _trailing_entry_size(data, size):
    bitpos, result = 0, 0
    while size > 0:
        v = data[size - 1]
        result |= (v & 0x7F) << bitpos
        bitpos += 7
        size -= 1
        if (v & 0x80) or bitpos >= 28 or size == 0:
            return result
    return result


def _strip_extra(rec, flags):
    if not rec:
        return rec
    n = 0
    f = flags >> 1
    while f:
        if f & 1:
            n += _trailing_entry_size(rec, len(rec) - n)
            if n >= len(rec):
                return rec
        f >>= 1
    if flags & 1 and n < len(rec):
        n += (rec[len(rec) - n - 1] & 3) + 1
    if 0 < n < len(rec):
        return rec[:len(rec) - n]
    return rec


def extract_text(path):
    """返回 MOBI 正文 HTML（支持未压缩与 PalmDOC；HUFF/CDIC 不支持）。"""
    if os.path.getsize(path) > MAX_FILE_MB * 1024 * 1024:
        raise ValueError("文件超过 %dMB" % MAX_FILE_MB)
    with open(path, "rb") as f:
        data = f.read()
    if data[60:68] != b"BOOKMOBI":
        raise ValueError("不是 MOBI/PRC 格式")
    recs = _pdb_records(data)
    if not recs or recs[0][1] <= recs[0][0]:
        raise ValueError("PDB 记录表异常")
    num = int.from_bytes(data[76:78], "big")
    if num > (len(data) - 78) // 8:
        raise ValueError("PDB 记录数异常")
    r0 = data[recs[0][0]:recs[0][1]]
    if len(r0) < 40:
        raise ValueError("record0 过短")
    compression = int.from_bytes(r0[0:2], "big")
    text_count = int.from_bytes(r0[8:10], "big")
    encoding = int.from_bytes(r0[28:32], "big")
    if compression == 17480:
        raise ValueError("HUFF/CDIC 压缩暂不支持，请使用 .mobi/.prc 源文件")
    if compression not in (1, 2):
        raise ValueError("不支持的压缩类型 %d" % compression)
    codec = "utf-8" if encoding in (65001, 0) else "cp1252"
    flags = 0
    if len(r0) >= 244 and r0[16:20] == b"MOBI":
        mobi_length = int.from_bytes(r0[20:24], "big")
        mobi_version = int.from_bytes(r0[104:108], "big") if len(r0) >= 108 else 0
        if mobi_length >= 0xE4 and mobi_version >= 5:
            flags = int.from_bytes(r0[242:244], "big") & 0xFFFF
    chunks = []
    for idx in range(1, min(text_count, len(recs) - 1) + 1):
        s, e = recs[idx]
        rec = data[s:e]
        if not rec:
            continue
        rec = _strip_extra(rec, flags)
        if compression == 2:
            rec = _palmdec(rec)
        chunks.append(rec.decode(codec, "ignore"))
    html = "".join(chunks)
    if len(html.strip()) < 200:
        raise ValueError("解压后正文过短")
    return html

# ================= 清洗与词条切分 =================
_TAG_RE = re.compile(r"<[^>]+>")


def _strip_tags(s):
    return _htmlmod.unescape(_TAG_RE.sub("", s or "")).strip()


def _prep(html):
    m = re.search(r"(?is)<body[^>]*>", html)
    if m:
        html = html[m.end():]
    html = re.sub(r"(?is)<head.*?</head>", "", html)
    html = re.sub(r"(?is)<guide.*?</guide>", "", html)
    html = re.sub(r"(?is)</?frameset[^>]*>", "", html)
    html = re.sub(r"(?is)</?frame[^>]*>", "", html)
    html = re.sub(r"(?is)<mbp:pagebreak\s*/?>", "", html)
    return html


def _clean_body(h):
    h = re.sub(r"(?is)<script.*?</script>", "", h)
    h = re.sub(r"(?is)<style.*?</style>", "", h)
    h = re.sub(r"(?is)<iframe.*?</iframe>", "", h)
    h = re.sub(r"(?is)<img[^>]*>", "", h)
    h = re.sub(r"(?is)</?a[^>]*>", "", h)
    h = re.sub(r"(?is)<link[^>]*>", "", h)
    h = re.sub(r"(?is)<meta[^>]*>", "", h)
    return h.strip()


def _valid(hw, body):
    if not hw or len(hw) > 60:
        return False
    if len(_strip_tags(body)) < MIN_BODY_TEXT:
        return False
    return True


def parse_entries(html):
    """三级自适应切分，返回 [(headword, body_html), ...]；同头词条目全部保留。"""
    html = _prep(html)
    # ① idx:entry / idx:orth
    ents = []
    for m in re.finditer(r"(?is)<idx:entry[^>]*>(.*?)</idx:entry>", html):
        blk = m.group(1)
        mo = re.search(r"(?is)<idx:orth[^>]*?value=[\"']([^\"']+)[\"']", blk)
        if mo:
            hw = _strip_tags(mo.group(1))
            body = _clean_body(blk)
            if _valid(hw, body):
                ents.append((hw, body))
        if len(ents) >= MIN_ENTRIES:
            return ents
    # ② h1-h4 标题分段
    ents = []
    heads = list(re.finditer(r"(?is)<h[1-4][^>]*>(.*?)</h[1-4]>", html))
    if len(heads) >= MIN_ENTRIES:
        for i, m in enumerate(heads):
            start = m.end()
            end = heads[i + 1].start() if i + 1 < len(heads) else len(html)
            hw = _strip_tags(m.group(1))
            body = _clean_body(html[start:end])
            if _valid(hw, body) and len(hw) <= 40:
                ents.append((hw, body))
        if len(ents) >= MIN_ENTRIES:
            return ents
    # ③ hr 分段 + 段首 <b>
    ents = []
    parts = re.split(r"(?i)<hr\s*/?>", html)
    if len(parts) >= MIN_ENTRIES:
        for part in parts:
            bm = re.search(r"(?is)<b[^>]*>(.*?)</b>", part)
            if bm:
                hw = _strip_tags(bm.group(1))
                body = _clean_body(part)
                if _valid(hw, body) and len(hw) <= 40:
                    ents.append((hw, body))
        if len(ents) >= MIN_ENTRIES:
            return ents
    return ents

# ================= 导入 =================
_import_lock = threading.Lock()
_imp = {"state": "idle", "book": "", "count": 0, "err": "", "ts": 0.0}


def _set_imp(**kw):
    with _import_lock:
        _imp.update(kw)
        _imp["ts"] = time.time()


def _imp_snapshot():
    with _import_lock:
        return dict(_imp)


def _norm_hw(hw):
    return re.sub(r"\s+", " ", hw).strip().lower()


def _import_one(path):
    name = os.path.splitext(os.path.basename(path))[0]
    _set_imp(state="running", book=name, count=0, err="")
    try:
        html = extract_text(path)
        entries = parse_entries(html)
        if len(entries) < MIN_ENTRIES:
            dump = os.path.join(os.path.dirname(DICT_DB), "last_extract_%s.html" % name)
            try:
                with open(dump, "w", encoding="utf-8", errors="ignore") as f:
                    f.write(html[:200000])
                dump_name = os.path.basename(dump)
            except OSError:
                dump_name = "（写入失败）"
            raise ValueError(
                "仅解析出 %d 个词条（低于 %d），正文样例已存为 data/dictionary/%s"
                % (len(entries), MIN_ENTRIES, dump_name))
        conn = sqlite3.connect(DICT_DB, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        try:
            conn.execute("DELETE FROM entries WHERE book_id IN "
                         "(SELECT book_id FROM books WHERE name=?)", (name,))
            conn.execute("DELETE FROM books WHERE name=?", (name,))
            cur = conn.execute("INSERT INTO books(name, entries, imported_at) VALUES(?,0,?)",
                               (name, datetime.now().strftime("%Y-%m-%d %H:%M")))
            book_id = cur.lastrowid
            batch = []
            for hw, body in entries:
                batch.append((book_id, hw, _norm_hw(hw), body))
                if len(batch) >= IMPORT_COMMIT:
                    conn.executemany("INSERT INTO entries VALUES(?,?,?,?)", batch)
                    batch = []
            if batch:
                conn.executemany("INSERT INTO entries VALUES(?,?,?,?)", batch)
            conn.execute("UPDATE books SET entries=? WHERE book_id=?", (len(entries), book_id))
            conn.commit()
        finally:
            conn.close()
        _set_imp(state="done", book=name, count=len(entries), err="")
        log.info("词典导入完成 %s：%d 词条", name, len(entries))
    except Exception as e:
        log.exception("词典导入失败 %s", path)
        _set_imp(state="error", book=name, err=str(e)[:300])


def _scan_files(force=False):
    existing = set()
    try:
        existing = {r[0] for r in M.dbq(DICT_DB, "SELECT name FROM books")}
    except Exception:
        pass
    todo = []
    try:
        names = sorted(os.listdir(DICT_SRC))
    except OSError:
        return todo
    for fn in names:
        p = os.path.join(DICT_SRC, fn)
        ext = os.path.splitext(fn)[1].lower()
        if ext not in SRC_EXTS or not os.path.isfile(p):
            continue
        if not force and os.path.splitext(fn)[0] in existing:
            continue
        todo.append(p)
    return todo


def _import_worker(paths):
    for p in paths:
        _import_one(p)

# ================= 查询 =================
_BASE = ("SELECT e.headword, e.content_html, b.name FROM entries e "
         "JOIN books b ON b.book_id=e.book_id WHERE ")


def _search(q, cap=20):
    norm = _norm_hw(q)
    if not norm:
        return []
    out = []

    def _q(where, args):
        n = cap - len(out)
        if n <= 0:
            return
        rows = M.dbq(DICT_DB, _BASE + where + (" LIMIT %d" % n), args)
        for hw, body, book in rows:
            out.append((hw, body, book))

    _q("e.headword_norm=?", (norm,))
    if len(out) < cap:
        _q("e.headword_norm LIKE ? AND e.headword_norm<>?", (norm + "%", norm))
    if len(out) < cap:
        _q("e.headword_norm LIKE ? AND e.headword_norm NOT LIKE ? AND e.headword_norm<>?",
           ("%" + norm + "%", norm + "%", norm))
    return out

# ================= 查询历史 =================
def _hist_add(u, q):
    try:
        M.dbq(DICT_DB, "INSERT INTO history(user,q,ts) VALUES(?,?,?)", (u, q[:60], time.time()))
        M.dbq(DICT_DB, "DELETE FROM history WHERE user=? AND rowid NOT IN "
                       "(SELECT rowid FROM history WHERE user=? ORDER BY ts DESC LIMIT 10)", (u, u))
    except Exception:
        pass


def _hist_list(u):
    try:
        return [r[0] for r in M.dbq(DICT_DB, "SELECT q FROM history WHERE user=? "
                                            "ORDER BY ts DESC LIMIT 10", (u,))]
    except Exception:
        return []

# ================= 页面 =================
DICT_STYLE = ("<style>"
              ".dentry{background:#f4f6f8;border-radius:6px;padding:10px;margin:8px 0}"
              ".dentry .md{margin-top:6px}"
              "details.dentry summary{cursor:pointer;font-size:15px;color:#2b6cb0}"
              ".dentry .md b{color:#1a4c8b}.dentry .md i{color:#4a5568}"
              ".hist a{display:inline-block;background:#e2e8f0;border-radius:6px;"
              "padding:6px 10px;margin:4px 6px 0 0;text-decoration:none;color:#2d3748;font-size:15px}"
              "</style>")


def _shell(title, body, extra_head=""):
    u = M.current_user()
    js = M.hold_loc_js(u) if u else ""
    return (f"<!doctype html><html><head><meta charset='utf-8'>{extra_head}{M.STYLE}{M.ANIM_STYLE}"
            f"{DICT_STYLE}<title>{esc(title)}</title></head><body>{body}" + js + "</body></html>")


@bp.route("/dictionary")
def dict_home():
    u = M.current_user()
    if not u:
        return M.login_page()
    M.hold_page("dictionary")
    try:
        nb = M.dbq(DICT_DB, "SELECT COUNT(*) FROM books")[0][0]
        ne = M.dbq(DICT_DB, "SELECT IFNULL(SUM(entries),0) FROM books")[0][0]
    except Exception:
        nb, ne = 0, 0
    q = request.args.get("q", "").strip()
    body = (M.back_btn("/home") + "<h3>Dictionary</h3>"
            "<form method='get' action='/dictionary' style='display:flex;gap:6px'>"
            f"<input name='q' value='{esc(q)}' placeholder='输入单词或词语'>"
            "<button type='submit' style='width:auto;padding:10px 16px'>查询</button></form>"
            f"<p class='tip'>{nb} 部词典 · {ne:,} 词条</p>")
    if q:
        _hist_add(u, q)
        results = _search(q)
        if not results:
            body += "<p class='tip'>未找到“%s”</p>" % esc(q)
        else:
            parts = ["<p class='tip'>命中 %d 条</p>" % len(results)]
            for i, (hw, body_html, book) in enumerate(results):
                if i < 3:
                    parts.append("<div class='dentry'><div class='fname'>%s"
                                 "<span class='chip'>%s</span></div><div class='md'>%s</div></div>"
                                 % (esc(hw), esc(book), body_html))
                else:
                    summary = _strip_tags(body_html)[:80]
                    parts.append("<details class='dentry'><summary><b>%s</b> "
                                 "<span class='chip'>%s</span> — %s…</summary>"
                                 "<div class='md'>%s</div></details>"
                                 % (esc(hw), esc(book), esc(summary), body_html))
            body += "".join(parts)
    hist = _hist_list(u)
    if hist:
        links = "".join("<a href='/dictionary?q=%s'>%s</a>" % (quote(h, safe=""), esc(h))
                        for h in hist)
        body += "<h4>最近查询</h4><div class='hist'>" + links + "</div>"
    return _shell("Dictionary", body + M.REOPEN_TIP + M.FOOTER)


@bp.route("/admin/dictionary", methods=["GET", "POST"])
def admin_dict():
    if not M.admin_ok():
        return M.admin_login_page()
    msg = ""
    act = request.form.get("act")
    try:
        if act == "scan":
            todo = _scan_files(force=False)
            if not todo:
                msg = "没有待导入的新词典"
            elif _imp_snapshot()["state"] == "running":
                msg = "导入进行中，请稍候"
            else:
                threading.Thread(target=_import_worker, args=(todo,), daemon=True).start()
                msg = "已开始导入 %d 个词典" % len(todo)
        elif act == "reimport":
            todo = _scan_files(force=True)
            if not todo:
                msg = "没有词典文件"
            elif _imp_snapshot()["state"] == "running":
                msg = "导入进行中，请稍候"
            else:
                threading.Thread(target=_import_worker, args=(todo,), daemon=True).start()
                msg = "已重新导入 %d 个词典" % len(todo)
        elif act == "delbook":
            bid = request.form.get("id", "")
            M.dbq(DICT_DB, "DELETE FROM entries WHERE book_id=?", (bid,))
            M.dbq(DICT_DB, "DELETE FROM books WHERE book_id=?", (bid,))
            msg = "词典已删除"
        elif act == "clearhist":
            M.dbq(DICT_DB, "DELETE FROM history")
            msg = "查询历史已清空"
    except Exception as e:
        msg = "操作失败：%s" % e
    st = _imp_snapshot()
    st_line = "导入状态：%s" % st["state"]
    if st["state"] == "running":
        st_line += "（%s）" % st["book"]
    elif st["state"] == "done":
        st_line += "（%s：%d 词条）" % (st["book"], st["count"])
    elif st["state"] == "error":
        st_line += "（%s：%s）" % (st["book"], st["err"])
    books = M.dbq(DICT_DB, "SELECT book_id, name, entries, imported_at FROM books ORDER BY book_id")
    brows = ""
    for bid, nm, cnt, at in books:
        brows += ("<tr><td>%s</td><td style='text-align:right'>%s</td><td>%s</td><td>"
                  "<form method='post' action='/admin/dictionary' style='display:inline'>"
                  "<input type='hidden' name='act' value='delbook'>"
                  "<input type='hidden' name='id' value='%s'>"
                  "<button class='mini'>删除</button></form></td></tr>"
                  % (esc(nm), f"{int(cnt or 0):,}", esc(at or ""), bid))
    try:
        names = sorted(os.listdir(DICT_SRC))
    except OSError:
        names = []
    existing = {b[1] for b in books}
    frows = ""
    for fn in names:
        ext = os.path.splitext(fn)[1].lower()
        if ext not in SRC_EXTS:
            continue
        tag = "已导入" if os.path.splitext(fn)[0] in existing else "待导入"
        frows += "<tr><td>%s</td><td><span class='chip'>%s</span></td></tr>" % (esc(fn), tag)
    extra = "<meta http-equiv='refresh' content='5'>" if st["state"] == "running" else ""
    body = (M.back_btn("/admin")
            + ("<p class='err'>" + esc(msg) + "</p>" if msg else "")
            + "<p>" + esc(st_line) + "</p>"
              "<h4>操作</h4><p>"
              "<form method='post' action='/admin/dictionary' style='display:inline'>"
              "<input type='hidden' name='act' value='scan'>"
              "<button class='mini'>扫描并导入</button></form> "
              "<form method='post' action='/admin/dictionary' style='display:inline'>"
              "<input type='hidden' name='act' value='reimport'>"
              "<button class='mini'>重新导入全部</button></form> "
              "<form method='post' action='/admin/dictionary' style='display:inline'>"
              "<input type='hidden' name='act' value='clearhist'>"
              "<button class='mini'>清空查询历史</button></form></p>"
              "<p class='tip'>将 .mobi/.prc 文件放入 data/dictionary/dictsource/ 后点「扫描并导入」；"
              "解析失败会生成 last_extract_*.html</p>"
              "<h4>已装词典</h4><table border='1'><tr><th>名称</th><th>词条数</th><th>导入时间</th>"
              "<th></th></tr>"
            + (brows or "<tr><td colspan='4' class='tip'>暂无</td></tr>")
            + "</table>"
              "<h4>dictsource 目录</h4>"
              "<table border='1'>" + (frows or "<tr><td class='tip'>空</td></tr>") + "</table>"
              "<p class='tip'><a href='/admin'>返回管理中心</a> · <a href='/dictionary'>打开 Dictionary</a></p>"
            + M.FOOTER)
    return (f"<!doctype html><html><head><meta charset='utf-8'>{extra}{M.STYLE}"
            f"<title>Dictionary 管理</title></head><body><h3>Dictionary 管理</h3>{body}</body></html>")
