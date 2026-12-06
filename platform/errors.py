# -*- coding: utf-8 -*-
from flask import request
from werkzeug.exceptions import HTTPException
from .logsetup import main as plog


def register(app):
    @app.errorhandler(Exception)
    def _err(e):
        if isinstance(e, HTTPException):
            return e
        try:
            plog().error("HTTP 500 path=%s", request.path,
                         exc_info=(type(e), e, e.__traceback__))
        except Exception:
            pass
        return ("<!doctype html><meta charset='utf-8'><title>错误</title>"
                "<body style='font-family:sans-serif;max-width:600px;margin:40px auto'>"
                "<h3>服务器内部错误</h3>"
                "<p>详情见 platform_data/log/relay.log</p>"
                "<p><a href='/'>返回</a></p></body>", 500)
