"""Generate a unique image-only PDF using the existing Pillow test dependency."""

import argparse
import sys
from pathlib import Path
from uuid import uuid4

from PIL import Image
from PIL import ImageDraw
from PIL import ImageFont

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=Path)
args = parser.parse_args()
args.output.parent.mkdir(parents=True, exist_ok=True)
image = Image.new("RGB", (2480, 3508), "white")
ImageDraw.Draw(image).multiline_text(
    (180, 300),
    "SD6 LAB EIGHT\nSynthetic OCR verification\nInvoice 12345\nRun "
    + uuid4().hex.upper(),
    fill="black",
    font=ImageFont.load_default(size=64),
    spacing=60,
)
image.save(args.output, "PDF", resolution=300)
sys.stdout.write(
    "Synthetic raster PDF generated; expected markers: SD6 LAB EIGHT; Invoice 12345\n",
)
