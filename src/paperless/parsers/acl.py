"""
Retained historical multipart HTTP OCR parser.

Sends raster documents to the PaperlessAcl service over HTTP instead of
running OCRmyPDF/Tesseract in-process. Invisible to the registry unless
PAPERLESS_OCR_ACL_ENABLED is set: score() returns None otherwise, so the
legacy Tesseract path is untouched by default.

Active receipt-bound I7/I8 processing requires this original HTTP parser disabled
and uses the Django-to-C# event connector instead. This compatibility parser is
not the active ACL and does not provide its durable receipt/recovery guarantees.

Deliberately not marked ``uses_remote_service``: delegation is governed
by the ACL flag, not by the per-document ``allow_remote`` choice.
"""

from __future__ import annotations

import base64
import json
import logging
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any
from typing import Final
from typing import Self

import httpx
from django.conf import settings

from documents.parsers import ParseError
from documents.parsers import make_thumbnail_from_pdf
from documents.utils import compute_checksum
from paperless.config import OcrConfig
from paperless.version import __full_version_str__

if TYPE_CHECKING:
    import datetime
    from types import TracebackType

    from paperless.parsers import MetadataEntry
    from paperless.parsers import ParserContext

logger = logging.getLogger("paperless.parsing.acl")

_SUPPORTED_MIME_TYPES: Final[dict[str, str]] = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/tiff": ".tif",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/webp": ".webp",
    "image/heic": ".heic",
}


def _get(body: dict[str, Any], key: str) -> Any:
    """Case-insensitive lookup for the ACL JSON response.

    Args:
        body: Unchanged serialized event bytes whose identity is signed or checked.
        key: Metadata key from the source.
    """
    if key in body:
        return body[key]
    lowered = key.lower()
    for existing, value in body.items():
        if existing.lower() == lowered:
            return value
    return None


class AclOcrParser:
    """
    Parser that delegates raster OCR to the external PaperlessAcl service.

    Implements the same structural contract as the other parsers
    (ParserProtocol): parse() stores results internally, accessors read
    them back. Failures arrive typed from the ACL and surface here as
    ParseError, which the consumption pipeline already handles.
    """

    name: str = "Paperless-ngx ACL OCR Parser"
    version: str = __full_version_str__
    author: str = "Paperless-ngx Contributors"
    url: str = "https://github.com/paperless-ngx/paperless-ngx"

    @classmethod
    def supported_mime_types(cls) -> dict[str, str]:
        """Return the historical raster media table advertised to the original parser registry."""
        return _SUPPORTED_MIME_TYPES

    @classmethod
    def score(
        cls,
        mime_type: str,
        filename: str,
        path: Path | None = None,
    ) -> int | None:
        """Participate only when the historical ACL flag is enabled and the declared media matches.

        Args:
            mime_type: Declared original source media identity.
            filename: Original logical source basename.
            path: Private original, canonical or checkpoint file path.
        """
        if mime_type in _SUPPORTED_MIME_TYPES and settings.OCR_ACL_ENABLED:
            # Same as the remote parser: ties keep the earlier-registered
            # parser, so an explicitly configured Azure remote still wins.
            # Beats Tesseract (10) whenever delegation is enabled.
            return 20
        return None

    @property
    def can_produce_archive(self) -> bool:
        """Advertise historical archive capability to original ingestion."""
        return True

    @property
    def requires_pdf_rendition(self) -> bool:
        """Report that this historical parser handles its own archive exchange."""
        return False

    def __init__(self, logging_group: object | None = None) -> None:
        """Allocate only the historical parser's private scratch/result state.

        Args:
            logging_group: Original parser logging context.
        """
        settings.SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
        self.tempdir = Path(
            tempfile.mkdtemp(prefix="paperless-acl-", dir=settings.SCRATCH_DIR),
        )
        self.archive_path: Path | None = None
        self.text: str | None = None
        self.date: datetime.datetime | None = None
        self.page_count: int | None = None
        self.mailrule_id: int | None = None
        self.log = logging_group or logger

    def __enter__(self) -> Self:
        """Return the historical parser facade for the original lifecycle."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Best-effort remove the historical parser's owned temporary directory.

        Args:
            exc_type: Original parser context-manager exception type.
            exc_val: Original parser exception value.
            exc_tb: Original parser exception traceback.
        """
        logger.debug("Cleaning up temporary directory %s", self.tempdir)
        shutil.rmtree(self.tempdir, ignore_errors=True)

    def configure(self, context: ParserContext) -> None:
        """Retain the original mail-rule context for historical request mapping.

        Args:
            context: Original parser lifecycle context.
        """
        self.mailrule_id = context.mailrule_id

    def parse(
        self,
        document_path: Path,
        mime_type: str,
        *,
        produce_archive: bool = True,
    ) -> None:
        """Send legacy-shaped multipart bytes/config to the historical v1 ACL endpoint and retain its returned text/archive.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
            produce_archive: Saved archive intent expected by this continuation.
        """
        document_path = Path(document_path)
        ocr_settings = OcrConfig()
        filename = document_path.name

        document = {
            "sourcePath": filename,
            "originalFilename": filename,
            "mimeType": mime_type,
            "checksum": compute_checksum(document_path),
            "sizeBytes": document_path.stat().st_size,
            "mailRuleId": self.mailrule_id,
        }
        config = {
            "language": ocr_settings.language,
            "mode": ocr_settings.mode.value,
            "outputType": ocr_settings.output_type.value,
            "produceArchive": produce_archive,
            "allowRemoteOcr": False,
            "dpi": ocr_settings.image_dpi or 300,
            "userArgs": json.dumps(ocr_settings.user_args)
            if ocr_settings.user_args
            else None,
        }

        endpoint = settings.OCR_ACL_ENDPOINT.rstrip("/")
        try:
            with Path(document_path).open("rb") as f:
                response = httpx.post(
                    f"{endpoint}/api/ocr/process",
                    files={"file": (filename, f, mime_type)},
                    data={
                        "document": json.dumps(document),
                        "config": json.dumps(config),
                    },
                    timeout=settings.OCR_ACL_TIMEOUT,
                )
            response.raise_for_status()
            body = response.json()
        except httpx.HTTPError as e:
            raise ParseError(f"ACL OCR request failed: {e}") from e
        except ValueError as e:
            raise ParseError(f"ACL OCR returned an invalid response: {e}") from e

        if not _get(body, "isSuccess"):
            raise ParseError(
                f"ACL OCR failed [{_get(body, 'errorCode')}]: "
                f"{_get(body, 'errorMessage')}",
            )

        value = _get(body, "value") or {}
        self.text = _get(value, "extractedText") or ""
        self.page_count = _get(value, "pageCount")

        archive_content = _get(value, "archiveContentBase64")
        if archive_content:
            self.archive_path = self.tempdir / "archive.pdf"
            self.archive_path.write_bytes(base64.b64decode(archive_content))
        else:
            self.archive_path = None

    def get_text(self) -> str:
        """Return historical response text or an empty string before content is available."""
        return self.text or ""

    def get_date(self) -> datetime.datetime | None:
        """Return the historical parser date projection, which this adapter leaves unset."""
        return self.date

    def get_archive_path(self) -> Path | None:
        """Return the historical downloaded archive path, or None when not supplied."""
        return self.archive_path

    def get_thumbnail(self, document_path: Path, mime_type: str) -> Path:
        """Use the original PDF preview helper over the historical archive or source.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
        """
        return make_thumbnail_from_pdf(
            self.archive_path or Path(document_path),
            self.tempdir,
        )

    def get_page_count(self, document_path: Path, mime_type: str) -> int | None:
        """Return historical reported page count only for PDF source.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
        """
        if mime_type == "application/pdf":
            return self.page_count
        return None

    def extract_metadata(
        self,
        document_path: Path,
        mime_type: str,
    ) -> list[MetadataEntry]:
        """Delegate PDF metadata inspection to the original helper; non-PDF returns no metadata.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
        """
        if mime_type != "application/pdf":
            return []

        from paperless.parsers.utils import extract_pdf_metadata

        return extract_pdf_metadata(Path(document_path), log=self.log)
