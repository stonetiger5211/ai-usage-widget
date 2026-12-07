"""Draw the Windows executable icon using Pillow."""

from pathlib import Path

from PIL import Image, ImageDraw


def make_icon(path: Path) -> None:
    image = Image.new("RGBA", (1024, 1024))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((64, 64, 960, 960), radius=224, fill="#17263A")
    ring = (204, 204, 820, 820)
    draw.ellipse(ring, outline="#41536B", width=92)
    draw.arc(ring, start=135, end=360, fill="#65EDC2", width=92)

    path.parent.mkdir(parents=True, exist_ok=True)
    icon = image.resize((256, 256), Image.Resampling.LANCZOS)
    icon.save(path, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


if __name__ == "__main__":
    make_icon(Path(__file__).resolve().parents[1] / "build" / "icon.ico")
