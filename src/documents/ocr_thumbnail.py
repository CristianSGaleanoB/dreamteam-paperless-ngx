"""Generate a local thumbnail from checked remote artifacts without performing OCR.

Conversion is bounded by private workspace, subprocess deadline, pixel checks and
owned process-group termination. The canonical document pipeline retains preview
creation; document extraction/conversion for remote OCR remains service-owned.
"""

import ctypes
import math
import os
import signal
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

THUMBNAIL_WIDTH = 500
THUMBNAIL_HEIGHT = 5000
MAXIMUM_DENSITY = 300


def make_remote_thumbnail(source, directory, media_type):
    """Run bounded local preview conversion and verify resulting WEBP dimensions/content before canonical use.

    Args:
        source: Original private input path.
        directory: Caller-owned private checkpoint or thumbnail workspace.
        media_type: Original declared source media identity used by the saved route.
    """
    from django.conf import settings
    from PIL import Image

    from documents.ocr_coordination import CoordinationConflict
    from documents.parsers import get_default_thumbnail
    from documents.utils import copy_file_with_basic_stats

    budget = settings.OCR_I7_EXECUTION_DEADLINE_SECONDS
    if type(budget) is not int or budget <= 0:
        raise CoordinationConflict("OCR_THUMBNAIL_BUDGET_REQUIRED")
    output = Path(directory) / f"ocr-thumbnail-{uuid4().hex}.webp"
    environment = os.environ.copy()
    if settings.CONVERT_MEMORY_LIMIT:
        environment["MAGICK_MEMORY_LIMIT"] = settings.CONVERT_MEMORY_LIMIT
        environment["MAGICK_MAP_LIMIT"] = settings.CONVERT_MEMORY_LIMIT
    if settings.CONVERT_TMPDIR:
        environment["MAGICK_TMPDIR"] = str(settings.CONVERT_TMPDIR)
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve()),
            str(source),
            str(output),
            media_type,
            str(settings.CONVERT_BINARY),
            str(settings.GS_BINARY),
            str(os.getpid()),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=environment,
    )
    try:
        process.wait(timeout=budget)
    except BaseException as error:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        if isinstance(error, subprocess.TimeoutExpired):
            raise CoordinationConflict("OCR_THUMBNAIL_DEADLINE_EXCEEDED") from None
        raise
    if process.returncode == 2:
        raise CoordinationConflict("OCR_THUMBNAIL_INVALID_GEOMETRY")
    if process.returncode != 0:
        copy_file_with_basic_stats(get_default_thumbnail(), output)
    if output.is_symlink() or not output.is_file():
        raise CoordinationConflict("OCR_THUMBNAIL_INVALID_OUTPUT")
    with Image.open(output) as image:
        if image.format != "WEBP" or not (
            0 < image.width <= THUMBNAIL_WIDTH and 0 < image.height <= THUMBNAIL_HEIGHT
        ):
            raise CoordinationConflict("OCR_THUMBNAIL_INVALID_OUTPUT")
        image.verify()
    return output


def pdf_density(path):
    """Compute a finite first-page preview density from crop geometry, inherited rotation and pixel bounds.

    Args:
        path: Private original, canonical or checkpoint file path.
    """
    import pikepdf

    with pikepdf.open(path) as pdf:
        page = pdf.pages[0]
        box = [float(value) for value in page.cropbox]
        unit = float(page.obj.get("/UserUnit", 1))
        node = page.obj
        seen = set()
        rotation = 0
        while node is not None:
            identity = node.objgen
            if identity in seen:
                raise ValueError("PAGE_TREE_CYCLE")
            seen.add(identity)
            if "/Rotate" in node:
                rotation = int(node["/Rotate"])
                break
            node = node.get("/Parent")
        if len(box) != 4 or not all(math.isfinite(value) for value in (*box, unit)):
            raise ValueError("PAGE_GEOMETRY")
        width, height = (box[2] - box[0]) * unit, (box[3] - box[1]) * unit
        if min(width, height, unit) <= 0 or rotation % 90:
            raise ValueError("PAGE_GEOMETRY")
        if rotation % 180:
            width, height = height, width
        density = min(
            MAXIMUM_DENSITY,
            THUMBNAIL_WIDTH * 72 / width,
            THUMBNAIL_HEIGHT * 72 / height,
        )
        if not math.isfinite(density) or density <= 0:
            raise ValueError("PAGE_GEOMETRY")
        return density


def render(source, output, media_type, convert, ghostscript):
    """Render the first page/frame through existing conversion tools with the implemented image/Ghostscript fallback.

    Args:
        source: Original private input path.
        output: Private output path in the caller-owned workspace.
        media_type: Original declared source media identity used by the saved route.
        convert: Existing image conversion executable.
        ghostscript: Existing PDF rasterization executable used only for preview fallback.
    """
    from PIL import Image

    density = pdf_density(source) if media_type == "application/pdf" else None
    arguments = [convert]
    if density is not None:
        arguments += ["-density", str(density)]
    arguments += [
        "-scale",
        f"{THUMBNAIL_WIDTH}x{THUMBNAIL_HEIGHT}>",
        "-alpha",
        "remove",
        "-strip",
        "-auto-orient",
        "-define",
        "pdf:use-cropbox=true",
        f"{source}[0]",
        str(output),
    ]
    try:
        result = subprocess.run(
            arguments,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode == 0:
            return 0
    except OSError:
        pass
    if density is None:
        with Image.open(source) as original:
            from PIL import ImageOps

            image = ImageOps.exif_transpose(original).convert("RGB")
    else:
        raster = output.with_suffix(".png")
        result = subprocess.run(
            [
                ghostscript,
                "-q",
                "-dSAFER",
                "-dBATCH",
                "-dNOPAUSE",
                "-dFirstPage=1",
                "-dLastPage=1",
                "-dUseCropBox",
                "-sDEVICE=pngalpha",
                f"-r{density}",
                f"-sOutputFile={raster}",
                str(source),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode != 0:
            return 3
        with Image.open(raster) as original:
            background = Image.new("RGBA", original.size, "white")
            image = Image.alpha_composite(background, original.convert("RGBA")).convert(
                "RGB",
            )
        raster.unlink()
    image.thumbnail((THUMBNAIL_WIDTH, THUMBNAIL_HEIGHT))
    image.save(output, format="WEBP")
    return 0


def terminate_group(signum, frame):
    """Terminate the owned thumbnail process group when its parent exits or a termination signal arrives.

    Args:
        signum: Termination signal delivered to the owned helper process.
        frame: Interpreter signal context; unused by termination policy.
    """
    os.killpg(os.getpgrp(), signal.SIGKILL)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate_group)
    library = ctypes.CDLL(None, use_errno=True)
    if library.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
        sys.exit(3)
    if os.getppid() != int(sys.argv[6]):
        terminate_group(None, None)
    try:
        code = render(Path(sys.argv[1]), Path(sys.argv[2]), *sys.argv[3:6])
    except (ValueError, IndexError, OverflowError):
        code = 2
    except Exception:
        code = 3
    sys.exit(code)
