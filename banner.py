from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps


VERSION = "red-diagonal-v2"
WIDTH = 1500


def render_banner(original: bytes) -> bytes:
    with Image.open(BytesIO(original)) as image:
        photo = ImageOps.contain(ImageOps.exif_transpose(image).convert("RGB"), (WIDTH, WIDTH))
    canvas = Image.new("RGB", (WIDTH, WIDTH), "white")
    canvas.paste(photo, ((WIDTH - photo.width) // 2, (WIDTH - photo.height) // 2))
    # The ribbon extends past both sides of the photo after rotation.
    ribbon = Image.new("RGBA", (2200, 366), "white")
    draw = ImageDraw.Draw(ribbon)
    draw.rectangle((0, 10, ribbon.width - 1, ribbon.height - 11), fill="#CF1026")
    windows_font = Path("C:/Windows/Fonts/arialbd.ttf")
    font = ImageFont.truetype(str(windows_font) if windows_font.is_file() else "DejaVuSans-Bold.ttf", 162)
    label = "ПОШКОДЖЕНА\nУПАКОВКА"
    left, top, right, bottom = draw.multiline_textbbox((0, 0), label, font=font, spacing=12, align="center")
    x = (ribbon.width - left - right) // 2
    y = (ribbon.height - top - bottom) // 2
    draw.multiline_text((x, y), label, fill="white", font=font, spacing=12, align="center")
    ribbon = ribbon.rotate(24, resample=Image.Resampling.BICUBIC, expand=True)
    ribbon_x = (WIDTH - ribbon.width) // 2
    ribbon_y = (WIDTH - ribbon.height) // 2 + 170
    canvas.paste(ribbon, (ribbon_x, ribbon_y), ribbon)
    output = BytesIO()
    canvas.save(output, "JPEG", quality=91, optimize=True)
    return output.getvalue()
