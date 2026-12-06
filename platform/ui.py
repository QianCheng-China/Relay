# -*- coding: utf-8 -*-
from html import escape as esc
from .config import RELAY_VERSION, CODENAME, BUILD
from .session import current_user

STYLE = ("<style>"
         "*{box-sizing:border-box;font-family:'Segoe UI','Microsoft YaHei',sans-serif}"
         "body{max-width:760px;margin:0 auto;padding:12px;background:#f0f2f5;color:#1f2937;font-size:16px}"
         "h3,h4{margin:14px 0 8px}"
         "input,textarea{width:100%;padding:10px;margin:5px 0;border:1px solid #cbd5e1;border-radius:8px;font-size:16px}"
         "input[type=checkbox]{width:auto;min-width:0;margin:0 6px 0 0;vertical-align:-2px}"
         "select{width:auto;max-width:100%;padding:8px;border:1px solid #cbd5e1;"
         "border-radius:8px;font-size:15px;background:#fff}"
         "label.chk{display:inline-flex;align-items:center;gap:6px}"
         "button{width:100%;padding:12px;margin:6px 0;border:0;border-radius:8px;"
         "background:#2563eb;color:#fff;font-size:16px}"
         "button.mini{width:auto;padding:6px 12px;font-size:14px;background:#475569}"
         "a.btn,.btn{display:block;text-align:center;background:#fff;border:1px solid #cbd5e1;"
         "border-radius:10px;padding:12px;margin:8px 0;text-decoration:none;color:#1f2937}"
         "a.btn2,.btn2{display:inline-block;background:#fff;border:1px solid #cbd5e1;"
         "border-radius:8px;padding:8px 12px;margin:4px 6px 0 0;text-decoration:none;color:#1f2937}"
         ".btrow{display:flex;gap:8px;margin:10px 0}.btrow .btn{flex:1;margin:0}"
         ".card{display:block;background:#fff;border-radius:12px;padding:14px;margin:8px 0;"
         "text-decoration:none;color:#1f2937;box-shadow:0 1px 3px rgba(0,0,0,.08)}"
         "table{width:100%;border-collapse:collapse;background:#fff;font-size:14px}"
         "td,th{border:1px solid #cbd5e1;padding:6px}"
         ".tip{color:#64748b;font-size:14px}"
         ".err{background:#fee2e2;color:#991b1b;border-radius:8px;padding:10px}"
         ".chip{display:inline-block;background:#dbeafe;color:#1d4ed8;border-radius:10px;"
         "padding:2px 10px;font-size:13px}"
         ".chip.red{background:#fee2e2;color:#991b1b}.chip.green{background:#dcfce7;color:#166534}"
         ".mcard{display:flex;align-items:center;background:#fff;border-radius:14px;padding:16px;"
         "margin:8px 0;text-decoration:none;color:#1f2937;box-shadow:0 1px 3px rgba(0,0,0,.08)}"
         ".mcard .mn{font-size:17px;font-weight:600}"
         "details summary{cursor:pointer}"
         ".tabs{display:flex;flex-wrap:wrap;gap:4px;margin:10px 0}"
         ".tabs a{background:#fff;border:1px solid #cbd5e1;border-radius:8px;padding:6px 12px;"
         "text-decoration:none;color:#1f2937;font-size:15px}"
         ".tabs a.on{background:#2563eb;border-color:#2563eb;color:#fff}"
         ".queue{background:#eff6ff;color:#1d4ed8;border-radius:8px;padding:10px}"
         ".fadein{animation:fin .25s ease}"
         ".spinner{display:inline-block;width:14px;height:14px;border:2px solid #bfdbfe;"
         "border-top-color:#1d4ed8;border-radius:50%;animation:spin .8s linear infinite;vertical-align:-2px}"
         ".spinner.sm{width:10px;height:10px}"
         ".dots i{display:inline-block;width:4px;height:4px;border-radius:50%;background:#1d4ed8;"
         "margin-left:3px;animation:blink 1.2s infinite}"
         ".dots i:nth-child(2){animation-delay:.2s}.dots i:nth-child(3){animation-delay:.4s}"
         "@keyframes spin{to{transform:rotate(360deg)}}"
         "@keyframes blink{0%,80%,100%{opacity:.2}40%{opacity:1}}"
         ".md{line-height:1.7;word-break:break-word}.md p{margin:6px 0}"
         ".mathblk{display:block;text-align:center;margin:10px 0;overflow-x:auto}"
         ".mathin{display:inline-block;vertical-align:middle}"
         ".mathfall{background:#f1f5f9;border-radius:4px;padding:2px 6px}"
         ".ctx{background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:10px}"
         ".ctxq{font-weight:600;color:#1e3a8a;margin:8px 0 2px}"
         ".fname{font-size:17px;font-weight:600}"
         ".fmeta{color:#64748b;font-size:13px;margin-top:2px;word-break:break-all}"
         "a.litem{display:block;background:#fff;border-radius:10px;padding:12px;margin:8px 0;"
         "text-decoration:none;color:#1f2937;box-shadow:0 1px 3px rgba(0,0,0,.06)}"
         ".rowline{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;margin:8px 0}"
         ".slink{color:#2563eb;text-decoration:none;margin-right:6px}.slink.on{font-weight:700}"
         "</style>")

ANIM_STYLE = ("<style>@keyframes fin{from{opacity:0;transform:translateY(6px)}"
              "to{opacity:1;transform:none}}body{animation:fin .25s ease}</style>")

FOOTER = ("<p style='text-align:center;color:#94a3b8;font-size:13px;margin:20px 0 6px'>"
          "Relay %s · %s %s</p>" % (RELAY_VERSION, CODENAME, BUILD))

REOPEN_TIP = ""


def back_btn(path):
    return "<a class='btn' href='%s'>‹ 返回</a>" % path


def hold_loc_js(u):
    """滚动位置保持(按 路径+参数 分键):
    - 滚动停顿 1.5s 或离开页面时上报;
    - 载入后 300ms 与 window.load 各尝试恢复一次(大图页面二次兜底)。"""
    if not u:
        return ""
def hold_loc_js(u):
    """滚动位置保持(按 路径+参数 分键):
    - 滚动停顿 1.5s / 页面隐藏 / 离开页面 时上报(后两者为同步请求);
    - 载入后 300ms 与 window.load 各尝试恢复一次(大图页面二次兜底)。"""
    if not u:
        return ""
    return ("<script>(function(){"
            "var t=null,sent=false,"
            "pk=encodeURIComponent(location.pathname+location.search);"
            "function send(sync){var x=new XMLHttpRequest();"
            "x.open('POST','/hold/loc',!!sync);"
            "x.setRequestHeader('Content-Type','application/x-www-form-urlencoded');"
            "x.send('loc='+Math.round(window.scrollY||0)+'&p='+pk);}"
            "window.addEventListener('scroll',function(){if(t)return;"
            "t=setTimeout(function(){t=null;send();},1500);},false);"
            "window.addEventListener('pagehide',function(){send(true);},false);"
            "document.addEventListener('visibilitychange',function(){"
            "if(document.hidden)send(true);},false);"
            "function restore(){if(sent)return;"
            "var x=new XMLHttpRequest();x.open('GET','/hold/loc?get=1&p='+pk,true);"
            "x.onreadystatechange=function(){if(x.readyState!==4)return;"
            "var y=parseInt(x.responseText||'0');"
            "if(y>50){sent=true;window.scrollTo(0,y);}};x.send();}"
            "setTimeout(restore,300);"
            "window.addEventListener('load',function(){setTimeout(restore,50);},false);"
            "})();</script>")



def shell(title, body, extra_head=""):
    u = current_user()
    js = hold_loc_js(u) if u else ""
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            + extra_head + STYLE + ANIM_STYLE + "<title>" + esc(title) + "</title></head><body>"
            + body + REOPEN_TIP + FOOTER + js + "</body></html>")


def login_page(msg=""):
    body = ("<h3 style='text-align:center'>Relay Domestic</h3>"
            + ("<p class='err'>%s</p>" % esc(msg) if msg else "")
            + "<form method='post' action='/login'>"
              "<input name='u' placeholder='账号' required>"
              "<input name='p' type='password' placeholder='密码' required>"
              "<button>登录</button></form>")
    return shell("登录", body)


def admin_login_page(msg=""):
    body = ("<h3>管理员登录</h3>"
            + ("<p class='err'>%s</p>" % esc(msg) if msg else "")
            + "<form method='post' action='/admin'>"
              "<input name='p' type='password' placeholder='管理密码'>"
              "<button>进入</button></form>"
              "<p><a href='/home'>返回</a></p>")
    return shell("管理登录", body)


def msg_page(message, back="/home"):
    body = (back_btn(back) + "<h3>提示</h3>"
            "<p class='err'>%s</p>" % esc(str(message)))
    return shell("提示", body)
