# -*- coding: utf-8 -*-
"""Markdown / LaTeX(SVG) 渲染。ziamath 缺失或失败时回退为代码样式。"""
import re
import threading
from html import escape as esc

try:
    import markdown as _md
except ImportError:
    _md = None
try:
    import ziamath as _zm
except ImportError:
    _zm = None

log = None
_MATH_BLOCK_RE = re.compile(r'\$\$(.+?)\$\$', re.S)
_MATH_INLINE_RE = re.compile(r'(?<!\$)\$([^\$\n]+?)\$(?!\$)', re.S)
_MATH_TOKEN = "⟦M{}Q⟧"
_cache, _cache_lock = {}, threading.Lock()
_CACHE_MAX = 256


def setup(logger):
    global log
    log = logger


def _norm(text):
    text = text.replace("\\(", "$").replace("\\)", "$")
    text = text.replace("\\[", "$$").replace("\\]", "$$")
    return re.sub(r"\\boxed\{([^{}]*)\}", r"\1", text)


def latex_svg(expr):
    if _zm is None:
        return None
    with _cache_lock:
        if expr in _cache:
            return _cache[expr]
    try:
        svg = _zm.Latex(expr).svg()
    except Exception:
        log.exception("[LaTeX] 渲染失败 expr=%r", expr[:60])
        return None
    with _cache_lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.pop(next(iter(_cache)))
        _cache[expr] = svg
    return svg


def md_to_html(text):
    if not text:
        return ""
    text = _norm(text.strip())
    snippets = []

    def _stash(m, display):
        idx = len(snippets)
        snippets.append((m.group(1).strip(), display))
        return _MATH_TOKEN.format(idx)

    text = _MATH_BLOCK_RE.sub(lambda m: _stash(m, True), text)
    text = _MATH_INLINE_RE.sub(lambda m: _stash(m, False), text)
    text = esc(text)
    if _md is not None:
        try:
            html = _md.markdown(text, extensions=["nl2br"])
        except Exception:
            html = "".join("<p>%s</p>" % p for p in text.splitlines() if p.strip())
    else:
        html = "".join("<p>%s</p>" % p for p in text.splitlines() if p.strip())
    for idx, (expr, display) in enumerate(snippets):
        token = esc(_MATH_TOKEN.format(idx))
        svg = latex_svg(expr)
        if svg is None:
            repl = "<code class='mathfall'>%s</code>" % esc(expr)
        elif display:
            repl = "<span class='mathblk'>%s</span>" % svg
        else:
            repl = "<span class='mathin'>%s</span>" % svg
        html = html.replace(token, repl)
    return html


def selftest():
    out = []
    try:
        import ziamath
        out.append("ziamath %s" % getattr(ziamath, "__version__", "?"))
    except Exception as e:
        out.append("ziamath 导入失败:%r" % (e,))
        return out
    svg = latex_svg("x^2+\\frac{1}{2}")
    out.append("渲染测试:%s" % ("成功" if svg else "失败(见 assistant.log)"))
    return out
