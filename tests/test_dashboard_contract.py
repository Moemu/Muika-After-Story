"""面板设置视图与 Core 配置字段保持一致。"""

from muika.config import MASConfig
from muika.dashboard.settings import SettingsValues

INTERNAL_FIELDS = {
    "agent_template",
    "core_node_name",
    "core_priority",
    "gateway_url",
    "ipc_secret",
    "local_fallback",
    "persona_template",
}


def test_settings_view_matches_core_config_fields() -> None:
    """Core 配置新增字段时必须显式决定是否公开。"""
    expected = set(MASConfig.model_fields) - INTERNAL_FIELDS
    assert set(SettingsValues.model_fields) == expected
