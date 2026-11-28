from django.core.management import load_command_class

from documents import ocr_event_connector
from documents import ocr_g5_connector


def test_historical_connector_imports_share_the_current_implementation():
    assert ocr_g5_connector.G5ReceiptStore is ocr_event_connector.OcrReceiptStore
    assert (
        ocr_g5_connector.G5DjangoConnector is ocr_event_connector.OcrDeliveryCoordinator
    )
    assert ocr_g5_connector.G5HttpClient is ocr_event_connector.OcrConnectorHttpClient
    assert (
        ocr_g5_connector.G5ConnectorHttpError
        is ocr_event_connector.OcrConnectorHttpError
    )
    assert (
        ocr_g5_connector.configured_connector
        is ocr_event_connector.configured_connector
    )
    assert ocr_g5_connector._digest is ocr_event_connector._digest
    assert ocr_g5_connector._json is ocr_event_connector._json


def test_historical_receipt_command_uses_the_current_command():
    historical = load_command_class("documents", "ocr_g5_receipt")
    current = load_command_class("documents", "ocr_event_receipt")
    assert type(historical) is type(current)
    assert (
        historical.create_parser("manage.py", "ocr_g5_receipt")
        .parse_args(
            ["--intent", "/tmp/synthetic-intent.json", "--catalog", "/tmp/catalog"],
        )
        .wait_seconds
        == 180
    )
