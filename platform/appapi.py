# -*- coding: utf-8 -*-
from types import SimpleNamespace
from . import config, db, session, ui, ai
from .logsetup import mklog


def build(meta):
    return SimpleNamespace(
        dbq=db.dbq, _mklog=mklog,
        COMMON_DB=config.COMMON_DB,
        get_setting=db.get_setting, set_setting=db.set_setting,
        APP_NAME=meta["key"], DATA_DIR=meta["data_dir"], BASE=config.BASE_DIR,
        ai_post=ai.ai_post, AI_MODEL=ai.AI_MODEL,
        STYLE=ui.STYLE, ANIM_STYLE=ui.ANIM_STYLE, FOOTER=ui.FOOTER,
        REOPEN_TIP=ui.REOPEN_TIP, back_btn=ui.back_btn, shell=ui.shell,
        login_page=ui.login_page, msg_page=ui.msg_page,
        current_user=session.current_user, device_id=session.device_id,
        admin_ok=session.admin_ok, admin_login_page=ui.admin_login_page,
        hold_page=session.hold_page, hold_loc_js=ui.hold_loc_js,
        whitelist_add=lambda d: (config.outbound_whitelist.append(d)
                                 if d and d not in config.outbound_whitelist else None),
        RELAY_VERSION=config.RELAY_VERSION, CODENAME=config.CODENAME, BUILD=config.BUILD,
    )
