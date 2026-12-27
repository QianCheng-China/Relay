# -*- coding: utf-8 -*-
"""Journalist 入口(loader 契约:meta["mod"].init(build(meta), ast=ast) → bp → start_background())。
模块划分(依赖单向 main → worker/pages/adminpage → sources/aiworker → textproc → core):
    core       全局对象/数据库/HTTP/JSON/平台接口      textproc  正文提取、分页、图片本地化
    sources    rss/page/json 列表、文章获取、抓取、预设   aiworker  AI 概要、主题匹配、逐段对照、队列
    worker     后台循环、立即抓取、清理                 pages     读者页面与接口
    adminpage  管理页
"""
from . import core, textproc, sources, aiworker, worker  # noqa: F401
from .core import bp  # noqa: F401  loader 取 bp
from . import pages, adminpage  # noqa: F401  路由在此注册


def init(api, ast=None):
    core.init(api)


def start_background():
    worker.start()
