# -*- coding: utf-8 -*-
"""MOBI/PalmDOC 解析器。
普通 MOBI/PalmDOC(压缩类型 1/2):内置零依赖解析。
HUFF/CDIC(含 AZW3/KF8,压缩类型 17480):调用 mobi 库(pip install mobi,纯 Python);
  AZW3/KF8 会被解包为 EPUB,再按 spine 顺序拼出 HTML。
"""
import html as _htmlmod
import os
import re
import tempfile
import zipfile
import xml.etree.ElementTree as ET

SRC_EXTS = (".mobi", ".prc", ".azw", ".azw3")
MAX_FILE_MB = 120
MIN_BODY_TEXT = 10
MIN_ENTRIES = 10
_TAG_RE = re.compile(r"<[^>]+>")
HUFF_COMPRESSION = 17480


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


def _epub_to_html(epub_path):
    """EPUB(由 mobi 库从 AZW3/KF8 解出)按 spine 顺序拼 HTML。"""
    with zipfile.ZipFile(epub_path) as z:
        root = ET.fromstring(z.read("META-INF/container.xml").decode("utf-8", "ignore"))
        ns = {"c": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rf = root.find(".//c:rootfile", ns)
        if rf is None:
            raise ValueError("EPUB 缺少 container.xml")
        opf_path = rf.get("full-path")
        opf_dir = os.path.dirname(opf_path)
        opf = ET.fromstring(z.read(opf_path).decode("utf-8", "ignore"))
        items = {}
        for it in opf.iter():
            tag = it.tag.rsplit("}", 1)[-1]
            if tag == "item" and it.get("id") and it.get("href"):
                items[it.get("id")] = it.get("href")
        order = []
        for it in opf.iter():
            if it.tag.rsplit("}", 1)[-1] == "itemref" and it.get("idref") in items:
                order.append(items[it.get("idref")])
        parts = []
        for href in order:
            p = (opf_dir + "/" + href) if opf_dir else href
            try:
                data = z.read(p)
            except KeyError:
                try:
                    data = z.read(os.path.normpath(p).replace("\\", "/"))
                except KeyError:
                    continue
            parts.append(data.decode("utf-8", "ignore"))
        return "".join(parts)


def _huff_via_lib(path):
    try:
        from mobi import extract
    except ImportError:
        raise ValueError("HUFF/CDIC(AZW3) 需要安装 mobi 库:pip install mobi")
    try:
        with tempfile.TemporaryDirectory() as td:
            _td, fp = extract(path, td)
            ext = os.path.splitext(fp)[1].lower()
            if ext == ".epub":
                return _epub_to_html(fp)
            with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                return f.read()
    except ValueError:
        raise
    except Exception as e:
        raise ValueError("HUFF/CDIC 解码失败:%s" % str(e)[:150])


def extract_text(path):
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
    if compression == HUFF_COMPRESSION:
        return _huff_via_lib(path)
    if compression not in (1, 2):
        raise ValueError("不支持的压缩类型 %d" % compression)
    text_count = int.from_bytes(r0[8:10], "big")
    encoding = int.from_bytes(r0[28:32], "big")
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
        raise ValueError("正文过短")
    return html


def strip_tags(s):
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
    return len(strip_tags(body)) >= MIN_BODY_TEXT


def parse_entries(html):
    """三级自适应切分;同头词条目全部保留(多音字)。"""
    html = _prep(html)
    ents = []
    for m in re.finditer(r"(?is)<idx:entry[^>]*>(.*?)</idx:entry>", html):
        blk = m.group(1)
        mo = re.search(r"(?is)<idx:orth[^>]*?value=[\"']([^\"']+)[\"']", blk)
        if mo:
            hw = strip_tags(mo.group(1))
            body = _clean_body(blk)
            if _valid(hw, body):
                ents.append((hw, body))
        if len(ents) >= MIN_ENTRIES:
            return ents
    ents = []
    heads = list(re.finditer(r"(?is)<h[1-4][^>]*>(.*?)</h[1-4]>", html))
    if len(heads) >= MIN_ENTRIES:
        for i, m in enumerate(heads):
            start = m.end()
            end = heads[i + 1].start() if i + 1 < len(heads) else len(html)
            hw = strip_tags(m.group(1))
            body = _clean_body(html[start:end])
            if _valid(hw, body) and len(hw) <= 40:
                ents.append((hw, body))
        if len(ents) >= MIN_ENTRIES:
            return ents
    ents = []
    for part in re.split(r"(?i)<hr\s*/?>", html):
        bm = re.search(r"(?is)<b[^>]*>(.*?)</b>", part)
        if bm:
            hw = strip_tags(bm.group(1))
            body = _clean_body(part)
            if _valid(hw, body) and len(hw) <= 40:
                ents.append((hw, body))
    return ents
