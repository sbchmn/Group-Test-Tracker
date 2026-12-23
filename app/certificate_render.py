"""Bounded PDF and image rendering in an isolated process."""

import io
import json
import math
import resource
import sys
import warnings

import pymupdf
from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageSequence

MAX_RENDER_BYTES = 64 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_PDF_PAGES = 100
MAX_FRAMES = 80
ANGLE = 32


def watermark_pdf(payload, mark):
    with pymupdf.open(stream=payload, filetype='pdf') as doc:
        if doc.needs_pass or not 0 < len(doc) <= MAX_PDF_PAGES:
            raise ValueError('Unsupported PDF.')
        doc.bake()
        doc.scrub(hidden_text=False, redactions=False, reset_fields=False,
                  reset_responses=False, clean_pages=False)
        unicode_font = pymupdf.Font('cjk') if not mark.isascii() else None
        for page in doc:
            if page.rotation:
                page.remove_rotation()
            width, height = page.rect.width, page.rect.height
            if not all(math.isfinite(value) and 24 <= value <= 14_400 for value in (width, height)):
                raise ValueError('Unsupported PDF page dimensions.')
            font = 'watermark' if unicode_font else 'helv'
            if unicode_font:
                page.insert_font(fontname=font, fontbuffer=unicode_font.buffer)
                text_width = unicode_font.text_length(mark)
            else:
                text_width = pymupdf.get_text_length(mark, fontname=font, fontsize=1)
            size = min(9, width / max(3.3 * text_width, 1))
            step_x = max(width / 8, size * (text_width + 4))
            step_y = max(height / 17, 25, size * text_width * 0.65)
            overlay = page.new_shape()
            for row in range(math.ceil(height / step_y)):
                x_offset = step_x / 2 if row % 2 else 0
                for x in range(math.ceil(width / step_x)):
                    point = pymupdf.Point(x * step_x + x_offset + 3, (row + 0.8) * step_y)
                    overlay.insert_text(point, mark, fontname=font, fontsize=size,
                                        color=(0.16, 0.22, 0.34), fill_opacity=0.19,
                                        morph=(point, pymupdf.Matrix(ANGLE)))
            overlay.commit()
        return doc.tobytes(garbage=4, deflate=True)


def _image_tile(mark, width, height):
    size = max(8, round(min(width, height) * 0.013))
    if mark.isascii():
        font = ImageFont.load_default(size=size)
        box = font.getbbox(mark)
        tile = Image.new('RGBA', (max(1, box[2] - box[0]), max(1, box[3] - box[1])))
        ImageDraw.Draw(tile).text((-box[0], -box[1]), mark, fill=(20, 35, 58, 55), font=font)
    else:
        font = pymupdf.Font('cjk')
        with pymupdf.open() as stamp:
            page = stamp.new_page(width=font.text_length(mark, fontsize=size) + 2, height=size * 1.6)
            page.insert_font(fontname='watermark', fontbuffer=font.buffer)
            page.insert_text((1, size), mark, fontname='watermark', fontsize=size,
                             color=(0.16, 0.22, 0.34), fill_opacity=0.21)
            pixels = page.get_pixmap(alpha=True)
            tile = Image.frombytes('RGBa', (pixels.width, pixels.height), pixels.samples).convert('RGBA')
    max_width = max(1, width // 3)
    if tile.width > max_width:
        tile.thumbnail((max_width, tile.height), Image.Resampling.LANCZOS)
    return tile.rotate(ANGLE, expand=True, resample=Image.Resampling.BICUBIC)


def watermark_image(payload, mark):
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        return _watermark_image(payload, mark)


def _watermark_image(payload, mark):
    with Image.open(io.BytesIO(payload)) as source:
        if source.format not in {'JPEG', 'PNG', 'WEBP', 'GIF'}:
            raise ValueError('Unsupported certificate image.')
        count = getattr(source, 'n_frames', 1)
        if count > MAX_FRAMES or source.width * source.height * count > MAX_PIXELS:
            raise ValueError('Certificate image exceeds the rendering limit.')
        frames = []
        durations = []
        tile = None
        for frame in ImageSequence.Iterator(source):
            durations.append(frame.info.get('duration', 100))
            image = ImageOps.exif_transpose(frame).convert('RGBA')
            if tile is None:
                tile = _image_tile(mark, image.width, image.height)
            step_x = max(tile.width + 8, image.width // 9)
            step_y = max(tile.height + 8, image.height // 18)
            for row, y in enumerate(range(0, image.height, step_y)):
                offset = step_x // 2 if row % 2 else 0
                for x in range(offset, image.width, step_x):
                    image.alpha_composite(tile, (x, y))
            frames.append(image)
        output = io.BytesIO()
        if len(frames) > 1:
            frames[0].save(output, 'WEBP', save_all=True, append_images=frames[1:],
                           duration=durations, loop=source.info.get('loop', 0), lossless=True)
            return 'webp', output.getvalue()
        frames[0].save(output, 'PNG')
        return 'png', output.getvalue()


def main():
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (12, 12))
    source_limit = int(sys.argv[1])
    mark = json.loads(sys.stdin.buffer.readline(4096))
    payload = sys.stdin.buffer.read(source_limit + 1)
    if not isinstance(mark, str) or not 0 < len(mark) <= 150 or not 0 < len(payload) <= source_limit:
        return 1
    if payload.startswith(b'%PDF-'):
        extension, output = 'pdf', watermark_pdf(payload, mark)
    else:
        extension, output = watermark_image(payload, mark)
    if len(output) > MAX_RENDER_BYTES:
        return 1
    sys.stdout.buffer.write(extension.encode('ascii') + b'\n' + output)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError, MemoryError, Image.DecompressionBombError,
            Image.DecompressionBombWarning):
        sys.exit(1)
