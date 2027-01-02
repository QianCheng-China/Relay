# -*- coding: utf-8 -*-
from types import SimpleNamespace

from . import config, db, session, ui, ai

from .logsetup import mklog


def build(meta):
    return SimpleNamespace(
        dbq=db.dbq,
        _mklog=mklog,
        COMMON_DB=config.COMMON_DB,
        get_setting=db.get_setting,
        set_setting=db.set_setting,
        APP_NAME=meta["key"],
        DATA_DIR=meta["data_dir"],
        BASE=config.BASE_DIR,
        # ---- AI 能力 ----
        ai_post=ai.ai_post,                  # (session, payload, timeout, task=None, svc=None, web=False)
        ai_embed=ai.ai_embed,                # 向量化
        ai_task_svc=ai.task_svc,             # 任务名 → 服务 dict
        ai_register_task=ai.register_task,   # App 注册自己的 AI 任务
        ai_svc_options=ai.ai_svc_options,    # [(id, name)] 下拉数据
        ai_svc_list=ai.svc_list,             # 服务 dict 列表(App 需要读 web/ctx 时用)
        ai_svc_get=ai.svc_get,               # 按 id 取服务 dict
        AI_MODEL=getattr(ai, "AI_MODEL", ""),  # 旧字段兼容,缺失时兜底

        STYLE=ui.STYLE,
        ANIM_STYLE=ui.ANIM_STYLE,
        FOOTER=ui.FOOTER,
        REOPEN_TIP=ui.REOPEN_TIP,
        back_btn=ui.back_btn,
        shell=ui.shell,
        login_page=ui.login_page,
        msg_page=ui.msg_page,
        current_user=session.current_user,
        device_id=session.device_id,
        admin_ok=session.admin_ok,
        admin_login_page=ui.admin_login_page,
        hold_page=session.hold_page,
        hold_loc_js=ui.hold_loc_js,
        whitelist_add=lambda d: (config.outbound_whitelist.append(d)
                                 if d and d not in config.outbound_whitelist else None),
        RELAY_VERSION=config.RELAY_VERSION,
        CODENAME=config.CODENAME,
        BUILD=config.BUILD,
    )
