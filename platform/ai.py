# -*- coding: utf-8 -*-
"""平台 AI 网关:所有上游调用(Assistant 问答 / Rating / Resource 索引)
统一经此发出,Key/模型/接入点(ai_base)集中管理。

调用约定:
    resp = M.ai_post(session, payload, timeout)
    resp.raise_for_status()
    data = resp.json()
- payload 无需携带 model(此处统一注入);
- Key 未配置时抛 RuntimeError("AI Key 未配置…"),由调用方决定如何呈现。
"""
AI_BASE_DEFAULT = "https://open.bigmodel.cn/api/paas/v4"
AI_MODEL = "glm-4-flash"


def ai_post(session, payload, timeout):
    from . import db
    key = db.get_setting("ai_api_key", "")
    if not key:
        raise RuntimeError("AI Key 未配置(管理端→通用)")
    base = db.get_setting("ai_base", AI_BASE_DEFAULT).rstrip("/")
    try:
        payload = dict(payload)
        payload["model"] = db.get_setting("ai_model", AI_MODEL)
    except Exception:
        pass
    return session.post(
        base + "/chat/completions",
        json=payload,
        headers={"Authorization": "Bearer " + key,
                 "Content-Type": "application/json"},
        timeout=timeout)
