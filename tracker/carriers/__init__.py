# -*- coding: utf-8 -*-
"""承运商注册表。

新增一家物流：写一个 BaseCarrier 子类，import 进来，加进 CARRIER_CLASSES。
key 要和 excel_io.CARRIER_KEYWORDS 里的一致。
"""
from __future__ import annotations

from typing import Dict

from .base import BaseCarrier
from .gofo import GofoCarrier
from .speedx import SpeedXCarrier
from .swiftx import SwiftXCarrier
from .ups import UpsCarrier
from .usps import UspsCarrier
from .yanwen import YanWenCarrier

CARRIER_CLASSES = (GofoCarrier, UspsCarrier, YanWenCarrier, SwiftXCarrier, SpeedXCarrier, UpsCarrier)

CARRIERS: Dict[str, BaseCarrier] = {cls.key: cls() for cls in CARRIER_CLASSES}


def get(key: str):
    return CARRIERS.get((key or "").lower())


def labels() -> Dict[str, str]:
    return {k: c.label for k, c in CARRIERS.items()}
