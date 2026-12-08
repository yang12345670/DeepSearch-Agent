"""Render login challenges as raster PNGs with no embedded text metadata."""
from io import BytesIO
import secrets

from PIL import Image, ImageDraw, ImageFont

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_code(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def render_png(code: str) -> bytes:
    rng = secrets.SystemRandom()
    image = Image.new("RGB", (224, 76), (249, 249, 242))
    draw = ImageDraw.Draw(image)
    for _ in range(4):
        draw.line(
            (0, rng.randrange(76), 223, rng.randrange(76)),
            fill=(190, 197, 181), width=1,
        )
    for _ in range(110):
        draw.point((rng.randrange(224), rng.randrange(76)), fill=(166, 172, 159))

    font = ImageFont.load_default(size=32 if len(code) < 8 else 29)
    step = 198 / len(code)
    for index, character in enumerate(code):
        tile = Image.new("RGBA", (54, 54))
        ImageDraw.Draw(tile).text(
            (27, 27), character, font=font, anchor="mm",
            fill=(rng.randrange(19, 51), rng.randrange(38, 76), rng.randrange(62, 106)),
        )
        tile = tile.rotate(rng.randrange(-16, 17), resample=Image.Resampling.BICUBIC)
        x = round(13 + (index + 0.5) * step - 27) + rng.randrange(-1, 2)
        image.paste(tile, (x, 11 + rng.randrange(-4, 5)), tile)

    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()
