# -*- coding: utf-8 -*-
"""SpeedX（速达/SPX 系）—— 暂未支持。

2026-11 实测：
  - speedx.com / www.speedx.com / speedx.us 都是停放域名（返回 114 字节，
    只做 window.location = "/lander" 跳转）；
  - speedxlogistics.com 直接连不上（curl 退出码 000）；
  - 搜索到的全是 17TRACK 之类聚合站，没有找到官方查询入口。

所以要支持它，只需要用户提供一个他们在用的查询网址：
  1. 打开那个网址，F12 抄输入框 / 查询按钮 / 结果容器的 selector；
  2. 填进下面三个元组，把 enabled 改成 True；
  3. 在 carriers/__init__.py 的 CARRIER_CLASSES 里加上 SpeedXCarrier。
"""
from __future__ import annotations

from .base import BaseCarrier


class SpeedXCarrier(BaseCarrier):
    key = "speedx"
    label = "SpeedX"
    enabled = False          # 没有验证过的官方查询页，先不启用

    mode = "form"
    entry_url = ""           # TODO: 用户提供后填这里

    input_selectors = ()
    submit_selectors = ()
    result_selectors = ()
