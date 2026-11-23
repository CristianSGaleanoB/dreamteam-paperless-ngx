import hashlib
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pikepdf
import pytest
from django.test import override_settings
from PIL import Image

from documents.ocr_coordination import CoordinationConflict
from documents.ocr_thumbnail import make_remote_thumbnail


def document(path, size=(9590.4, 3420), *, rotation=0, unit=1, crop=None):
    with pikepdf.Pdf.new() as pdf:
        page = pdf.add_blank_page(page_size=size)
        page.obj.Rotate = rotation
        page.obj.UserUnit = unit
        if crop:
            page.cropbox = crop
        pdf.save(path)


@pytest.mark.parametrize(
    "size,rotation,unit,crop",
    [
        ((9590.4, 3420), 0, 1, None),
        ((3000, 1500), 0, 1, None),
        ((600, 400), 90, 1, None),
        ((600, 400), 0, 10, None),
        ((3000, 1500), 0, 1, [0, 0, 600, 400]),
    ],
)
def test_real_remote_thumbnail_is_bounded_without_changing_pdf(
    tmp_path,
    size,
    rotation,
    unit,
    crop,
):
    path = tmp_path / "working.pdf"
    document(path, size, rotation=rotation, unit=unit, crop=crop)
    digest = hashlib.sha256(path.read_bytes()).digest()
    with override_settings(
        CONVERT_BINARY="/missing-convert",
        GS_BINARY="/usr/bin/gs",
        OCR_I7_EXECUTION_DEADLINE_SECONDS=15,
    ):
        output = make_remote_thumbnail(path, tmp_path, "application/pdf")
    with Image.open(output) as image:
        assert image.format == "WEBP"
        assert 0 < image.width <= 500 and 0 < image.height <= 5000
    assert hashlib.sha256(path.read_bytes()).digest() == digest


def test_timeout_kills_only_owned_group_and_fails_explicitly(tmp_path, monkeypatch):
    process = Mock(pid=12345)
    process.wait.side_effect = [subprocess.TimeoutExpired("renderer", 1), 0]
    monkeypatch.setattr(
        "documents.ocr_thumbnail.subprocess.Popen",
        Mock(return_value=process),
    )
    kill = Mock()
    monkeypatch.setattr("documents.ocr_thumbnail.os.killpg", kill)
    with override_settings(OCR_I7_EXECUTION_DEADLINE_SECONDS=1):
        with pytest.raises(
            CoordinationConflict,
            match="OCR_THUMBNAIL_DEADLINE_EXCEEDED",
        ):
            make_remote_thumbnail(tmp_path / "input", tmp_path, "application/pdf")
    kill.assert_called_once_with(12345, signal.SIGKILL)
    process.wait.assert_called_with()


def test_remote_parser_uses_bounded_rendition_only(tmp_path, monkeypatch):
    from documents.ocr_application import MaterializedParser

    borrowed = Mock(tempdir=tmp_path)
    render = Mock(return_value=tmp_path / "thumb.webp")
    monkeypatch.setattr("documents.ocr_thumbnail.make_remote_thumbnail", render)
    parser = MaterializedParser(
        borrowed,
        {"archive_path": str(tmp_path / "working.pdf")},
    )
    parser.get_thumbnail(tmp_path / "original.jpg", "image/jpeg")
    render.assert_called_once_with(
        tmp_path / "working.pdf",
        tmp_path,
        "application/pdf",
    )
    borrowed.get_thumbnail.assert_not_called()


def test_jpeg_thumbnail_reduces_only_preview_and_preserves_full_resolution_archive(
    tmp_path,
):
    import img2pdf
    from PIL import ImageDraw

    source = tmp_path / "original.jpg"
    image = Image.new("RGB", (1332, 475), "white")
    draw = ImageDraw.Draw(image)
    for x in range(0, image.width, 3):
        draw.line((x, 0, x, image.height - 1), fill=(x % 256, 0, 127))
    image.save(source, quality=95, dpi=(10, 10))
    original = source.read_bytes()
    archive = tmp_path / "working.pdf"
    archive.write_bytes(img2pdf.convert(original))
    saved_archive = archive.read_bytes()
    with override_settings(
        CONVERT_BINARY="/missing-convert",
        GS_BINARY="/usr/bin/gs",
        OCR_I7_EXECUTION_DEADLINE_SECONDS=15,
    ):
        thumbnail = make_remote_thumbnail(archive, tmp_path, "application/pdf")
    with Image.open(thumbnail) as preview:
        assert preview.width <= 500
        assert preview.height < image.height
    assert source.read_bytes() == original
    assert archive.read_bytes() == saved_archive
    with pikepdf.open(archive) as pdf:
        embedded = next(iter(pdf.pages[0].Resources.XObject.items()))[1]
        assert (int(embedded.Width), int(embedded.Height)) == image.size
        assert embedded.read_raw_bytes() == original


def hanging_converter(tmp_path):
    converter = tmp_path / "convert"
    pidfile = tmp_path / "converter.pid"
    converter.write_text(
        "#!/bin/sh\necho $$ > " + shlex.quote(str(pidfile)) + "\nsleep 30\n",
    )
    converter.chmod(0o700)
    return converter, pidfile


def stopped(pid):
    path = Path(f"/proc/{pid}/stat")
    return not path.exists() or ") Z " in path.read_text()


def test_actual_hanging_renderer_is_killed_with_its_session(tmp_path):
    source = tmp_path / "input.pdf"
    document(source)
    converter, pidfile = hanging_converter(tmp_path)
    with override_settings(
        CONVERT_BINARY=str(converter),
        OCR_I7_EXECUTION_DEADLINE_SECONDS=3,
    ):
        with pytest.raises(
            CoordinationConflict,
            match="OCR_THUMBNAIL_DEADLINE_EXCEEDED",
        ):
            make_remote_thumbnail(source, tmp_path, "application/pdf")
    assert pidfile.exists()
    assert stopped(int(pidfile.read_text()))


def test_worker_termination_cannot_leave_renderer_running(tmp_path):
    source = tmp_path / "input.pdf"
    document(source)
    converter, pidfile = hanging_converter(tmp_path)
    program = (
        "import django; django.setup(); "
        "from django.test import override_settings; "
        "from documents.ocr_thumbnail import make_remote_thumbnail; "
        "from pathlib import Path; "
        f"config = override_settings(CONVERT_BINARY={str(converter)!r}, OCR_I7_EXECUTION_DEADLINE_SECONDS=30); "
        "config.enable(); "
        f"make_remote_thumbnail(Path({str(source)!r}), Path({str(tmp_path)!r}), 'application/pdf')"
    )
    environment = os.environ.copy()
    environment["DJANGO_SETTINGS_MODULE"] = os.environ.get(
        "DJANGO_SETTINGS_MODULE",
        "paperless.settings",
    )
    worker = subprocess.Popen(
        [sys.executable, "-B", "-c", program],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while not pidfile.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert pidfile.exists()
        pid = int(pidfile.read_text())
        worker.kill()
        worker.wait(timeout=5)
        deadline = time.monotonic() + 5
        while not stopped(pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert stopped(pid)
    finally:
        if worker.poll() is None:
            worker.kill()
        worker.wait()
        if pidfile.exists() and not stopped(int(pidfile.read_text())):
            os.killpg(os.getpgid(int(pidfile.read_text())), signal.SIGKILL)
