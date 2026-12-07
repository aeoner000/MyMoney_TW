"""依設定建立券商來源。"""

from __future__ import annotations

from mymoney.brokers.base import BrokerClient


def create_broker(name: str) -> BrokerClient:
    match name:
        case "mock":
            from mymoney.brokers.mock import MockBroker

            return MockBroker()
        case "taishin":
            from mymoney.brokers.taishin import TaishinBroker

            return TaishinBroker()
        case "kgi":
            from mymoney.brokers.kgi import KgiBroker

            return KgiBroker()
    raise ValueError(f"未知的券商來源：{name}（可用 mock、taishin、kgi）")


__all__ = ["BrokerClient", "create_broker"]
