# -*- coding: utf-8 -*-
"""Relay 平台包。
包名与标准库 platform 同名(main.py 已将 relay/ 置于 sys.path 首位)。
第三方库以标准库语义 `import platform` 时会拿到本包,
用 PEP 562 __getattr__ 透传标准库 platform 的属性,保证不破坏任何依赖。
导入顺序约定(依赖为 DAG,禁止颠倒):
config/logsetup → db → loader → network → hold/routes/errors/admin
network 子包内部互相引用用 `from . import xxx`,跨包只引用 platform/ 下真实文件子模块。
"""
import os as _os
import importlib.util as _iu

_stdlib = None


def _load_stdlib_platform():
    global _stdlib
    if _stdlib is None:
        import shutil as _sh
        libdir = _os.path.dirname(_os.path.abspath(_sh.__file__))
        p = _os.path.join(libdir, "platform.py")
        spec = _iu.spec_from_file_location("_platform_stdlib", p)
        m = _iu.module_from_spec(spec)
        spec.loader.exec_module(m)
        _stdlib = m
    return _stdlib


def __getattr__(name):
    try:
        return getattr(_load_stdlib_platform(), name)
    except Exception:
        raise AttributeError(name)


# ---- 平台装配 ----
from .config import HTTP_PORT, HTTP_THREADS
from .logsetup import main as plog
from . import db
from . import loader
from .network import wfd, dns_server, watchdog  # 先于 admin(admin 顶部导入 network 命中缓存)
from . import hold, routes, errors, admin
from waitress import serve



def create_app():
    from flask import Flask
    app = Flask(__name__)
    db.init_common_db()
    loader.load_all(app)
    from . import schedule
    schedule.register(app)
    from . import status            # ← 新增:公共状态页(无需登录)
    status.register(app)            # ← 新增
    hold.register(app)
    routes.register(app)
    errors.register(app)
    admin.register(app)
    return app


def _conn_params():
    """waitress 连接性能参数:common 设置 srv_*(管理端通用页可调,重启生效)。"""
    d = {"threads": HTTP_THREADS, "connection_limit": 1024,
         "channel_timeout": 120, "backlog": 2048}
    for k in d:
        try:
            v = db.get_setting("srv_" + k, "")
            if v:
                d[k] = max(1, int(v))
        except Exception:
            pass
    return d


def bootstrap():
    import atexit
    log = plog()
    log.info("=" * 46)
    db.migrate_legacy()
    wfd.cleanup_if_disabled()
    app = create_app()
    loader.start_backgrounds()
    atexit.register(wfd.shutdown)  # 退出时终止 GO 承载进程,防止孤儿网络
    wfd.autostart_if_enabled()
    dns_server.start()
    watchdog.start()
    cp = _conn_params()
    log.info("Relay 3.2 · CTU 60 http://0.0.0.0:%d (threads=%s conn=%s timeout=%s backlog=%s)",
             HTTP_PORT, cp["threads"], cp["connection_limit"],
             cp["channel_timeout"], cp["backlog"])
    serve(app, host="0.0.0.0", port=HTTP_PORT, **cp)
