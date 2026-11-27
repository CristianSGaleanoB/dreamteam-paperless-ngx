"""Compatibility import aliases for the active OCR connector.

The implementation resides in ocr_event_connector; retained G5 names preserve
existing imports without defining a second runtime ACL or transport.
"""

from documents.ocr_event_connector import OcrConnectorHttpClient as G5HttpClient
from documents.ocr_event_connector import OcrConnectorHttpError as G5ConnectorHttpError
from documents.ocr_event_connector import OcrDeliveryCoordinator as G5DjangoConnector
from documents.ocr_event_connector import OcrReceiptStore as G5ReceiptStore
from documents.ocr_event_connector import RemoteOcrFailed
from documents.ocr_event_connector import _digest
from documents.ocr_event_connector import _json
from documents.ocr_event_connector import configured_connector
from documents.ocr_event_connector import raise_for_failed_outcome

__all__ = [
    "G5ConnectorHttpError",
    "G5DjangoConnector",
    "G5HttpClient",
    "G5ReceiptStore",
    "RemoteOcrFailed",
    "_digest",
    "_json",
    "configured_connector",
    "raise_for_failed_outcome",
]
