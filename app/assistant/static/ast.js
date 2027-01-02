/* Assistant 前端逻辑。文件位置:apps/assistant/static/ast.js
   依赖页面元素:ast-log, ast-q, ast-send, ast-model, ast-web, ast-webL,
   ctx-bar, ctx-pct, ast-new, ast-rename, ast-del, .ast-side button[data-id]
   全局变量由模板注入:AST_MODELS(数组), AST_CONV(当前对话 id), AST_BASE('/assistant') */
(function () {
  var cid = window.AST_CONV || 0;
  var models = window.AST_MODELS || [];
  var base = window.AST_BASE || '/assistant';
  var lastId = 0, busy = false, pollT = 0;
  var log = document.getElementById('ast-log');
  var ta = document.getElementById('ast-q');
  var btn = document.getElementById('ast-send');
  var msel = document.getElementById('ast-model');
  var web = document.getElementById('ast-web');
  var webL = document.getElementById('ast-webL');
  var ctxB = document.getElementById('ctx-bar');
  var ctxP = document.getElementById('ctx-pct');

  function esc(s) {
    return (s + '').replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }
  function post(url, obj) {
    return fetch(base + url, {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(obj || {})}).then(function (r) { return r.json(); });
  }
  function get(url) {
    return fetch(base + url).then(function (r) { return r.json(); });
  }
  function addMsg(role, content, cls) {
    var d = document.createElement('div');
    d.className = 'ast-msg ' + cls;
    d.innerHTML = '<div class="who">' + (role === 'u' ? '我' : 'AI') + '</div>' +
      '<div class="body">' + esc(content) + '</div>';
    log.appendChild(d);
    log.scrollTop = log.scrollHeight;
  }
  function setBusy(v) {
    busy = v;
    btn.disabled = v;
    ta.disabled = v;
    btn.textContent = v ? '回答中…' : '发送';
  }
  function updCtx(used, win) {
    if (!ctxB || !ctxP) return;
    if (used && win) {
      var p = Math.min(100, Math.round(used / win * 100));
      ctxB.style.width = p + '%';
      ctxP.textContent = '上下文 ' + p + '% · ' + (used / 1000).toFixed(1) + 'k/' +
        (win / 1000).toFixed(0) + 'k';
    } else if (used) {
      ctxB.style.width = '0';
      ctxP.textContent = '上下文 约 ' + (used / 1000).toFixed(1) + 'k tokens';
    } else {
      ctxB.style.width = '0';
      ctxP.textContent = '';
    }
  }
  function onModel() {
    if (!msel) return;
    var info = models.filter(function (x) { return +x.id === +msel.value; })[0];
    if (webL) webL.style.display = (info && info.web) ? '' : 'none';
    post('/api/conv/svc', {conv: cid, svc: +msel.value});
  }
  function loadConv(id) {
    cid = id;
    var btns = document.querySelectorAll('.ast-side button[data-id]');
    for (var i = 0; i < btns.length; i++) {
      if (+btns[i].dataset.id === id) btns[i].classList.add('on');
      else btns[i].classList.remove('on');
    }
    log.innerHTML = '';
    get('/api/msgs?conv=' + id).then(function (d) {
      lastId = 0;
      (d.msgs || []).forEach(function (m) {
        lastId = Math.max(lastId, m.id);
        var cls = (m.role === 'u') ? 'u' : (m.note === 'trim' ? 'g' : (m.note === 'err' ? 'e' : 'a'));
        addMsg(m.role === 'u' ? 'u' : 'a', m.content, cls);
      });
      if (d.svc && msel) {
        for (var k = 0; k < msel.options.length; k++) {
          if (+msel.options[k].value === +d.svc) { msel.selectedIndex = k; break; }
        }
      }
      updCtx(d.ctx_used, d.ctx_win);
      poll();
    });
  }
  function poll() {
    clearTimeout(pollT);
    get('/api/poll?conv=' + cid + '&after=' + lastId).then(function (d) {
      (d.msgs || []).forEach(function (m) {
        if (m.id <= lastId) return;
        lastId = m.id;
        var cls = (m.note === 'trim') ? 'g' : ((m.note === 'err') ? 'e' : 'a');
        addMsg('a', m.content, cls);
      });
      setBusy(!!d.busy);
      if (d.ctx_used !== undefined) updCtx(d.ctx_used, d.ctx_win);
      pollT = setTimeout(poll, d.busy ? 1200 : 4000);
    }).catch(function () { pollT = setTimeout(poll, 4000); });
  }
  function send() {
    var q = ta.value.trim();
    if (!q || busy) return;
    post('/api/send', {q: q, conv: cid, web: (web && web.checked) ? 1 : 0,
      svc: msel ? +msel.value : 0}).then(function (d) {
        if (d.ok) {
          addMsg('u', d.q, 'u');
          ta.value = '';
          setBusy(true);
          poll();
        } else {
          addMsg('a', d.msg, 'e');
        }
      });
  }

  btn.addEventListener('click', send);
  ta.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
  });
  if (msel) msel.addEventListener('change', onModel);
  var navs = document.querySelectorAll('.ast-side button[data-id]');
  for (var i = 0; i < navs.length; i++) {
    navs[i].addEventListener('click', function () { if (!busy) loadConv(+this.dataset.id); });
  }
  var nb = document.getElementById('ast-new');
  if (nb) nb.addEventListener('click', function () {
    post('/api/conv/new').then(function (d) { if (d.id) location.reload(); });
  });
  var db = document.getElementById('ast-del');
  if (db) db.addEventListener('click', function () {
    if (!confirm('删除当前对话及其消息?')) return;
    post('/api/conv/del', {conv: cid}).then(function () { location.reload(); });
  });
  var rb = document.getElementById('ast-rename');
  if (rb) rb.addEventListener('click', function () {
    var t = prompt('对话标题');
    if (!t) return;
    post('/api/conv/rename', {conv: cid, title: t}).then(function () { location.reload(); });
  });

  var first = document.querySelector('.ast-side button[data-id]');
  if (first) loadConv(+first.dataset.id);
  else poll();
  if (ta) ta.focus();
})();
