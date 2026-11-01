"""
Tests for paperless.parsers.acl.AclOcrParser.

The ACL parser must stay invisible to the registry while the delegation
flag is off (the default), win over Tesseract when enabled, and turn
typed ACL outcomes into text/archive results or ParseError.
"""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING
from unittest.mock import Mock

import httpx
import pytest
from django.test import override_settings

from documents.parsers import ParseError
from paperless.parsers import ParserContext
from paperless.parsers.acl import AclOcrParser
from paperless.parsers.registry import ParserRegistry
from paperless.parsers.tesseract import RasterisedDocumentParser

if TYPE_CHECKING:
    from pathlib import Path


def _registry() -> ParserRegistry:
    registry = ParserRegistry()
    registry.register_defaults()
    return registry


def _acl_success(*, text: str = "extracted text") -> dict:
    return {
        "isSuccess": True,
        "value": {
            "extractedText": text,
            "archiveFilename": "archive_test.pdf",
            "archiveChecksum": "abc123",
            "pageCount": 3,
            "archiveContentBase64": base64.b64encode(b"%PDF-1.4 mock").decode(),
        },
        "attempts": 1,
    }


@override_settings(OCR_ACL_ENABLED=False)
def test_score_returns_none_when_flag_off() -> None:
    assert AclOcrParser.score("application/pdf", "doc.pdf") is None


@override_settings(OCR_ACL_ENABLED=True)
def test_score_returns_20_when_flag_on() -> None:
    assert AclOcrParser.score("application/pdf", "doc.pdf") == 20


@override_settings(OCR_ACL_ENABLED=True)
def test_score_returns_none_for_unsupported_mime_type() -> None:
    assert AclOcrParser.score("text/plain", "doc.txt") is None


@pytest.mark.django_db()
@override_settings(OCR_ACL_ENABLED=False)
def test_registry_selects_tesseract_when_flag_off() -> None:
    parser_cls = _registry().get_parser_for_file("application/pdf", "doc.pdf")

    assert parser_cls is RasterisedDocumentParser


@pytest.mark.django_db()
@override_settings(OCR_ACL_ENABLED=True)
def test_registry_selects_acl_when_flag_on() -> None:
    parser_cls = _registry().get_parser_for_file("application/pdf", "doc.pdf")

    assert parser_cls is AclOcrParser


@pytest.mark.django_db()
@override_settings(OCR_ACL_ENABLED=True)
def test_registry_keeps_text_parser_for_plain_text() -> None:
    from paperless.parsers.text import TextDocumentParser

    parser_cls = _registry().get_parser_for_file("text/plain", "doc.txt")

    assert parser_cls is TextDocumentParser


@pytest.mark.django_db()
@override_settings(OCR_ACL_ENABLED=True)
def test_parse_maps_success_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"fake-pdf-bytes")
    response = Mock()
    response.json.return_value = _acl_success()
    post = Mock(return_value=response)
    monkeypatch.setattr(httpx, "post", post)

    with AclOcrParser() as parser:
        parser.configure(ParserContext())
        parser.parse(source, "application/pdf")

        assert parser.get_text() == "extracted text"
        assert parser.get_page_count(source, "application/pdf") == 3
        assert parser.get_archive_path() is not None
        assert parser.get_archive_path().read_bytes() == b"%PDF-1.4 mock"

    assert post.call_count == 1


@pytest.mark.django_db()
@override_settings(OCR_ACL_ENABLED=True)
def test_parse_raises_parse_error_on_typed_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"fake-pdf-bytes")
    response = Mock()
    response.json.return_value = {
        "isSuccess": False,
        "errorCode": "TIMEOUT",
        "errorMessage": "no response",
        "isRetryable": True,
    }
    monkeypatch.setattr(httpx, "post", Mock(return_value=response))

    with AclOcrParser() as parser:
        parser.configure(ParserContext())
        with pytest.raises(ParseError, match="TIMEOUT"):
            parser.parse(source, "application/pdf")


@pytest.mark.django_db()
@override_settings(OCR_ACL_ENABLED=True)
def test_parse_raises_parse_error_on_transport_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "doc.pdf"
    source.write_bytes(b"fake-pdf-bytes")

    def _boom(*args, **kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "post", _boom)

    with AclOcrParser() as parser:
        parser.configure(ParserContext())
        with pytest.raises(ParseError, match="ACL OCR request failed"):
            parser.parse(source, "application/pdf")
