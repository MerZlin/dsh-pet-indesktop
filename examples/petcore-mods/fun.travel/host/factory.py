"""旅行青蛙扩展入口工厂。"""

from __future__ import annotations

from petcore.contracts.contributions import Contribution
from petcore.contracts.feature import FeatureDefinition

from .runtime import OWNER, TravelRuntime
from .settings_page import TravelSettingsPage


def create_host(_context):
    holder: dict[str, TravelRuntime] = {}

    def runtime_factory(context):
        runtime = TravelRuntime(context)
        holder["runtime"] = runtime
        return runtime

    return FeatureDefinition(
        owner=OWNER,
        contributions=(
            Contribution(
                kind="menu",
                id="open",
                data={
                    "label": "旅行手账",
                    "command": "open",
                    "order": 86,
                    "icon": "sparkles",
                },
            ),
            Contribution(
                kind="settings_page",
                id="travel",
                data={
                    "title": "旅行青蛙",
                    "order": 655,
                    "icon": "sparkles",
                },
            ),
        ),
        runtime_factory=runtime_factory,
        settings_factory=lambda host: TravelSettingsPage(
            host, runtime=holder.get("runtime")
        ),
    )
