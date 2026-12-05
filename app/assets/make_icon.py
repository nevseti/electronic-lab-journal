"""Значок AgentRAG: лист заметки с лупой на синем скруглённом квадрате.

    build/runtime/python/python.exe app/assets/make_icon.py

Рисуется кодом, а не хранится только картинкой: так его можно поправить и
пересобрать. Пишет icon.ico (16–256 px, для exe и окна) и icon.png (512 px).
"""

from pathlib import Path

from PIL import Image, ImageDraw

HERE = Path(__file__).parent
S = 1024  # рисуем крупно, потом уменьшаем — края получаются гладкими
BLUE, WHITE, LINE = (84, 120, 245), (255, 255, 255), (170, 186, 230)


def draw() -> Image.Image:
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((40, 40, S - 40, S - 40), radius=210, fill=BLUE)
    # лист заметки с загнутым углом
    x0, y0, x1, y1, fold = 250, 190, 700, 800, 130
    d.polygon([(x0, y0), (x1 - fold, y0), (x1, y0 + fold), (x1, y1), (x0, y1)], fill=WHITE)
    d.polygon([(x1 - fold, y0), (x1 - fold, y0 + fold), (x1, y0 + fold)], fill=LINE)
    for i, width in enumerate([330, 290, 330, 210]):
        y = 340 + i * 95
        d.rounded_rectangle((x0 + 60, y, x0 + 60 + width, y + 34), radius=17, fill=LINE)
    # лупа — поиск по смыслу
    cx, cy, r = 700, 690, 150
    d.line((cx + 95, cy + 95, cx + 215, cy + 215), fill=WHITE, width=78)
    d.ellipse((cx - r - 30, cy - r - 30, cx + r + 30, cy + r + 30), fill=WHITE)
    d.ellipse((cx - r + 18, cy - r + 18, cx + r - 18, cy + r - 18), fill=BLUE)
    return img


def main() -> None:
    img = draw()
    img.resize((512, 512), Image.LANCZOS).save(HERE / "icon.png")
    img.save(HERE / "icon.ico", sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)])
    print("icon.ico, icon.png готовы")


if __name__ == "__main__":
    main()
