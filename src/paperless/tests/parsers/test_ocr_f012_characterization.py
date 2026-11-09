"""OCR-F012 characterization: PDF text extraction, normalization and detection.

Reconstructed 2026-11-04 from the current legacy source; this is not the historical
``test_ocr_f012_characterization.py`` recorded in
``specs/ocr-migration-design/verification/f012-local-characterization.md``.
Expectations are derived from ``paperless/parsers/utils.py`` and
``RasterisedDocumentParser.extract_text`` and pin existing behavior, quirks included.
All PDFs are synthetic and generated in ``tmp_path``.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pikepdf
import pytest

from paperless.models import ModeChoices
from paperless.parsers.utils import PDF_TEXT_MIN_LENGTH
from paperless.parsers.utils import extract_pdf_text
from paperless.parsers.utils import pdf_born_digital_text
from paperless.parsers.utils import post_process_text

if TYPE_CHECKING:
    from collections.abc import Callable
    from unittest.mock import MagicMock

    from pytest_mock import MockerFixture

    from paperless.parsers.tesseract import RasterisedDocumentParser

    WritePdf = Callable[..., Path]

PDF_LAYER_TEXT = "pdf layer text"


@pytest.fixture()
def write_pdf(tmp_path: Path) -> WritePdf:
    """Return a factory writing a synthetic Helvetica PDF, one string per page.

    ``None`` produces a page without content. ``tagged`` sets ``/MarkInfo /Marked true``,
    the predicate ``is_tagged_pdf`` inspects; it does not make the file accessible.
    """

    def _write(
        pages: list[str | None],
        *,
        tagged: bool = False,
        name: str = "synthetic.pdf",
    ) -> Path:
        pdf = pikepdf.new()
        font = pdf.make_indirect(
            pikepdf.Dictionary(
                Type=pikepdf.Name.Font,
                Subtype=pikepdf.Name.Type1,
                BaseFont=pikepdf.Name.Helvetica,
            ),
        )
        for text in pages:
            page = pdf.add_blank_page(page_size=(612, 792))
            page.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            if text is not None:
                assert text.isascii()
                assert not any(char in text for char in "()\\")
                page.Contents = pdf.make_stream(
                    f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii"),
                )
        if tagged:
            pdf.Root.MarkInfo = pikepdf.Dictionary(Marked=True)
        path = tmp_path / name
        pdf.save(path, deterministic_id=True)
        return path

    return _write


@pytest.fixture()
def log(mocker: MockerFixture) -> MagicMock:
    return mocker.MagicMock(spec=logging.Logger)


class TestBornDigitalThreshold:
    """``utils.py:26,164-166``: untagged text needs > 50 characters; tagged text only needs content."""

    def test_threshold_constant(self) -> None:
        assert PDF_TEXT_MIN_LENGTH == 50

    @pytest.mark.parametrize(
        ("length", "tagged", "expected_born_digital"),
        [
            pytest.param(49, False, False, id="untagged-49"),
            pytest.param(50, False, False, id="untagged-50"),
            pytest.param(51, False, True, id="untagged-51"),
            pytest.param(49, True, True, id="tagged-49"),
            pytest.param(50, True, True, id="tagged-50"),
            pytest.param(51, True, True, id="tagged-51"),
        ],
    )
    def test_real_pdf_boundary(
        self,
        write_pdf: WritePdf,
        length: int,
        tagged: bool,  # noqa: FBT001
        expected_born_digital: bool,  # noqa: FBT001
    ) -> None:
        path = write_pdf(["a" * length], tagged=tagged)

        text, born_digital = pdf_born_digital_text(path)

        assert text == "a" * length
        assert born_digital is expected_born_digital


class TestPaddingIsNotText:
    """``utils.py:105,114-130,164-165``: layout padding normalizes to None, so tagging cannot qualify it."""

    @pytest.mark.parametrize(
        ("page", "tagged"),
        [
            pytest.param(None, True, id="tagged-blank"),
            pytest.param("     ", True, id="tagged-spaces"),
            pytest.param(None, False, id="untagged-blank"),
            pytest.param("     ", False, id="untagged-spaces"),
        ],
    )
    def test_padding_only_pdf(
        self,
        write_pdf: WritePdf,
        page: str | None,
        tagged: bool,  # noqa: FBT001
    ) -> None:
        path = write_pdf([page], tagged=tagged)

        raw = extract_pdf_text(path)

        assert raw is not None
        assert raw.strip() == ""
        assert pdf_born_digital_text(path) == (None, False)


class TestNormalization:
    """``utils.py:114-130``: horizontal whitespace collapses, line breaks survive, NUL is replaced last."""

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            pytest.param("a\r\nb", "a\r\nb", id="crlf-preserved"),
            pytest.param("a\rb", "a\rb", id="cr-preserved"),
            pytest.param("a\t \tb", "a b", id="tabs-collapse"),
            pytest.param("a\x0cb", "a b", id="internal-formfeed-collapses"),
            pytest.param(
                "a\N{NO-BREAK SPACE}\N{EM SPACE}b",
                "a b",
                id="unicode-spaces-collapse",
            ),
            pytest.param("a\r\n \t b", "a\r\nb", id="indent-after-crlf-removed"),
            pytest.param("a  \nb", "a \nb", id="space-before-newline-survives"),
            pytest.param("  a  ", "a", id="outer-padding-stripped"),
            pytest.param("\n\n a \n\n", "a", id="outer-newlines-stripped"),
            pytest.param("a\0b", "a b", id="nul-becomes-space"),
            pytest.param("a \0 b", "a   b", id="nul-replaced-after-collapse"),
            pytest.param("\0", " ", id="nul-only-becomes-space-not-none"),
        ],
    )
    def test_post_process_text(self, source: str, expected: str) -> None:
        assert post_process_text(source) == expected


class TestExtractPdfTextCommand:
    """``utils.py:89-111``: pdftotext invocation, output decoding and failure handling."""

    @staticmethod
    def _fake_pdftotext(mocker: MockerFixture, output: bytes) -> MagicMock:
        def _run(arguments: list[str], **_: object) -> None:
            Path(arguments[-1]).write_bytes(output)

        return mocker.patch("documents.utils.run_subprocess", side_effect=_run)

    def test_command_line(
        self,
        mocker: MockerFixture,
        tmp_path: Path,
        log: MagicMock,
    ) -> None:
        run = self._fake_pdftotext(mocker, b"text")
        path = tmp_path / "doc.pdf"

        assert extract_pdf_text(path, log=log) == "text"

        arguments = run.call_args.args[0]
        assert arguments[:-1] == [
            "pdftotext",
            "-q",
            "-layout",
            "-enc",
            "UTF-8",
            str(path),
        ]
        assert run.call_args.kwargs == {"logger": log}

    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            pytest.param(b"", None, id="empty-output-is-none"),
            pytest.param(b"\x0c", "\x0c", id="layout-only-output-stays-raw"),
            pytest.param(b"\xef\xbb\xbfab\x00c", "abc", id="utf8-bom-and-nul"),
            pytest.param(
                b"\xff\xfe" + "ab".encode("utf-16-le"),
                "ab",
                id="utf16-le-bom",
            ),
        ],
    )
    def test_output_decoding(
        self,
        mocker: MockerFixture,
        tmp_path: Path,
        log: MagicMock,
        output: bytes,
        expected: str | None,
    ) -> None:
        self._fake_pdftotext(mocker, output)

        assert extract_pdf_text(tmp_path / "doc.pdf", log=log) == expected
        log.warning.assert_not_called()

    def test_invalid_utf8_is_replaced_with_warning(
        self,
        mocker: MockerFixture,
        tmp_path: Path,
        log: MagicMock,
    ) -> None:
        self._fake_pdftotext(mocker, b"a\xffb")

        assert (
            extract_pdf_text(tmp_path / "doc.pdf", log=log)
            == "a\N{REPLACEMENT CHARACTER}b"
        )
        log.warning.assert_called_once()

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                subprocess.CalledProcessError(1, "pdftotext"),
                id="nonzero-exit",
            ),
            pytest.param(FileNotFoundError("pdftotext"), id="missing-executable"),
        ],
    )
    def test_command_failure_returns_none_with_warning(
        self,
        mocker: MockerFixture,
        tmp_path: Path,
        log: MagicMock,
        error: Exception,
    ) -> None:
        mocker.patch("documents.utils.run_subprocess", side_effect=error)

        assert extract_pdf_text(tmp_path / "doc.pdf", log=log) is None
        log.warning.assert_called_once()

    def test_missing_output_file_returns_none_with_warning(
        self,
        mocker: MockerFixture,
        tmp_path: Path,
        log: MagicMock,
    ) -> None:
        mocker.patch("documents.utils.run_subprocess")

        assert extract_pdf_text(tmp_path / "doc.pdf", log=log) is None
        log.warning.assert_called_once()


class TestInvalidPdfInput:
    """``utils.py:56-65,89-111`` with the real pdftotext and pikepdf."""

    def test_corrupt_pdf(self, tmp_path: Path, log: MagicMock) -> None:
        path = tmp_path / "corrupt.pdf"
        path.write_bytes(b"not a pdf")

        assert extract_pdf_text(path, log=log) is None
        log.warning.assert_called_once()
        assert pdf_born_digital_text(path) == (None, False)

    def test_missing_pdf(self, tmp_path: Path, log: MagicMock) -> None:
        path = tmp_path / "missing.pdf"

        assert extract_pdf_text(path, log=log) is None
        log.warning.assert_called_once()
        assert pdf_born_digital_text(path) == (None, False)


class TestSidecarSelection:
    """``tesseract.py:235-263``: a complete sidecar wins; REDO, a skip marker or no sidecar uses the PDF."""

    @pytest.mark.parametrize(
        "mode",
        [ModeChoices.AUTO, ModeChoices.FORCE, ModeChoices.OFF],
    )
    def test_complete_sidecar_wins_outside_redo(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
        mode: ModeChoices,
    ) -> None:
        tesseract_parser.settings.mode = mode
        sidecar = tmp_path / "sidecar.txt"
        sidecar.write_text("sidecar   text\n")

        text = tesseract_parser.extract_text(sidecar, write_pdf([PDF_LAYER_TEXT]))

        assert text == "sidecar text"

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"", id="empty"),
            pytest.param(b"  \n \x0c ", id="whitespace"),
            pytest.param(b"\x00\x00", id="nul-only"),
        ],
    )
    def test_blank_complete_sidecar_returns_none_without_pdf_fallback(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
        content: bytes,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.AUTO
        sidecar = tmp_path / "sidecar.txt"
        sidecar.write_bytes(content)

        assert (
            tesseract_parser.extract_text(sidecar, write_pdf([PDF_LAYER_TEXT])) is None
        )

    def test_sidecar_nul_is_removed_before_normalization(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.AUTO
        sidecar = tmp_path / "sidecar.txt"
        sidecar.write_bytes(b"a\x00b  c")

        text = tesseract_parser.extract_text(sidecar, write_pdf([PDF_LAYER_TEXT]))

        assert text == "ab c"

    def test_skip_marker_discards_sidecar(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.AUTO
        sidecar = tmp_path / "sidecar.txt"
        sidecar.write_text("new ocr text\n[OCR skipped on page(s) 1]\n")

        text = tesseract_parser.extract_text(sidecar, write_pdf([PDF_LAYER_TEXT]))

        assert text == PDF_LAYER_TEXT

    def test_redo_ignores_complete_sidecar(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.REDO
        sidecar = tmp_path / "sidecar.txt"
        sidecar.write_text("sidecar text\n")

        text = tesseract_parser.extract_text(sidecar, write_pdf([PDF_LAYER_TEXT]))

        assert text == PDF_LAYER_TEXT

    @pytest.mark.parametrize(
        "sidecar_name",
        [pytest.param(None, id="no-sidecar"), pytest.param("absent.txt", id="absent")],
    )
    def test_missing_sidecar_uses_pdf_text(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
        sidecar_name: str | None,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.AUTO
        sidecar = None if sidecar_name is None else tmp_path / sidecar_name

        text = tesseract_parser.extract_text(sidecar, write_pdf([PDF_LAYER_TEXT]))

        assert text == PDF_LAYER_TEXT

    def test_fallback_returns_text_of_every_page(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.AUTO
        sidecar = tmp_path / "sidecar.txt"
        sidecar.write_text("[OCR skipped on page(s) 1, 3]\n")
        pdf = write_pdf(["old text page", None, "new text page"])

        text = tesseract_parser.extract_text(sidecar, pdf)

        assert text is not None
        assert "old text page" in text
        assert "new text page" in text

    @pytest.mark.parametrize(
        "sidecar_content",
        [
            pytest.param(None, id="no-sidecar"),
            pytest.param("[OCR skipped on page(s) 1]", id="skipped"),
        ],
    )
    def test_missing_pdf_returns_none(
        self,
        tesseract_parser: RasterisedDocumentParser,
        tmp_path: Path,
        sidecar_content: str | None,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.AUTO
        sidecar = None
        if sidecar_content is not None:
            sidecar = tmp_path / "sidecar.txt"
            sidecar.write_text(sidecar_content)

        assert tesseract_parser.extract_text(sidecar, tmp_path / "missing.pdf") is None

    def test_sidecar_read_error_propagates(
        self,
        tesseract_parser: RasterisedDocumentParser,
        write_pdf: WritePdf,
        tmp_path: Path,
        mocker: MockerFixture,
    ) -> None:
        tesseract_parser.settings.mode = ModeChoices.AUTO
        sidecar = tmp_path / "sidecar.txt"
        sidecar.write_text("sidecar text")
        mocker.patch(
            "paperless.parsers.tesseract.read_file_handle_unicode_errors",
            side_effect=OSError("unreadable sidecar"),
        )

        with pytest.raises(OSError, match="unreadable sidecar"):
            tesseract_parser.extract_text(sidecar, write_pdf([PDF_LAYER_TEXT]))
