"""外部平台连接器：飞书 / 钉钉 / 企业微信。"""

from .base import BaseConnector, ConnectorError
from .registry import PLATFORMS, get_connector, platform_status

__all__ = ["BaseConnector", "ConnectorError", "PLATFORMS", "get_connector", "platform_status"]
