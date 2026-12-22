"""Lightweight plug-in seams for third-party Data Connectors, Custom Desks, and Paper Broker Adapters."""

from bfc.plugins.base import (
    ConnectorReceipt,
    DataConnector,
    PaperBrokerAdapter,
    load_custom_desks_from_dir,
)

__all__ = [
    "ConnectorReceipt",
    "DataConnector",
    "PaperBrokerAdapter",
    "load_custom_desks_from_dir",
]
