"""Генератор фирменной иконки Betting Advisor (assets/app_icon.ico и .png).

Тёмно-синий скруглённый квадрат с изумрудным графиком роста. Скрипт не
зависит от Pillow: изображения считаются аналитически (знаковые расстояния
для сглаживания краёв), PNG для 256px кодируется стандартным zlib, младшие
размеры (64/48/32/16) записываются как 32-битные DIB прямо в ICO-контейнер.

Рядом с .ico скрипт сохраняет 256×256 assets/app_icon.png — её используют
macOS и Linux (window.iconphoto в ui_theme.py).

Запуск из корня проекта:
    python scripts/make_app_icon.py [путь/к/app_icon.ico]
"""
import math
import struct
import sys
import zlib
from pathlib import Path

# Суперсэмплинг: рисуем в большом размере и усредняем до целевого.
CANVAS = 1024
FINAL = 256

# Палитра: фон — тёмно-синий градиент, график — изумрудный.
BG_TOP = (13, 27, 51)        # #0D1B33
BG_BOTTOM = (23, 46, 86)     # #172E56
BAR_LIGHT = (52, 211, 153)   # #34D399
BAR_DARK = (5, 150, 105)     # #059669
ARROW = (167, 243, 208)      # #A7F3D0


def clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


def sd_rounded_rect(px, py, cx, cy, half_w, half_h, radius):
    """Знаковое расстояние до скруглённого прямоугольника (центр cx, cy)."""
    qx = abs(px - cx) - (half_w - radius)
    qy = abs(py - cy) - (half_h - radius)
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    inside = min(max(qx, qy), 0.0)
    return outside + inside - radius


def sd_capsule(px, py, ax, ay, bx, by, radius):
    """Знаковое расстояние до отрезка толщиной 2*radius (капсула)."""
    abx, aby = bx - ax, by - ay
    apx, apy = px - ax, py - ay
    length_sq = abx * abx + aby * aby
    t = 0.0 if length_sq == 0 else clamp((apx * abx + apy * aby) / length_sq)
    return math.hypot(apx - abx * t, apy - aby * t) - radius


def coverage(distance):
    """Сглаженное покрытие пикселя по знаковому расстоянию."""
    return clamp(0.5 - distance)


def mix(color_a, color_b, t):
    return tuple(a + (b - a) * t for a, b in zip(color_a, color_b))


def render_rgba(size):
    """Тёмно-синий скруглённый квадрат + изумрудные бары и стрелка роста."""
    scale = size / CANVAS
    pixels = [[0.0, 0.0, 0.0, 0.0] for _ in range(size * size)]

    # Геометрия в координатах CANVAS.
    bg_half, bg_radius = 512.0 * 0.97, 232.0
    bar_w = 118.0
    bar_bottom = 396.0
    bars = (
        (-176.0, 108.0),   # (центр_x, половина_высоты)
        (8.0, 190.0),
        (188.0, 262.0),
    )
    arrow = (
        (-196.0, 118.0),   # ломаная над барами: вверх-вправо
        (-18.0, -76.0),
        (110.0, -196.0),
    )
    arrow_half = 26.0

    for y in range(size):
        py = (y + 0.5) / scale - CANVAS / 2
        row = y * size
        for x in range(size):
            px = (x + 0.5) / scale - CANVAS / 2

            bg = coverage(sd_rounded_rect(px, py, 0, 0, bg_half, bg_half, bg_radius))
            if bg <= 0:
                continue

            # Вертикальный градиент фона.
            t = clamp((py / CANVAS) + 0.5)
            r, g, b = mix(BG_TOP, BG_BOTTOM, t)
            alpha = bg

            # Изумрудные бары (чуть светлее к вершине).
            for center_x, half_h in bars:
                bar = coverage(sd_rounded_rect(
                    px, py, center_x, bar_bottom - half_h,
                    bar_w / 2, half_h, bar_w / 2 * 0.9,
                ))
                if bar > 0:
                    shade = clamp((bar_bottom - half_h - py) / (2 * half_h) + 0.5)
                    br, bgc, bb = mix(BAR_DARK, BAR_LIGHT, shade)
                    r += (br - r) * bar
                    g += (bgc - g) * bar
                    b += (bb - b) * bar

            # Стрелка роста: ломаная + галочка наконечника.
            arrow_mask = 0.0
            for ax, ay, bx, by in (
                (*arrow[0], *arrow[1]),
                (*arrow[1], *arrow[2]),
                # Наконечник: два штриха от конца ломаной вниз.
                (*arrow[2], arrow[2][0] - 64.0, arrow[2][1] + 14.0),
                (*arrow[2], arrow[2][0] - 12.0, arrow[2][1] + 62.0),
            ):
                arrow_mask = max(
                    arrow_mask,
                    coverage(sd_capsule(px, py, ax, ay, bx, by, arrow_half)),
                )
            if arrow_mask > 0:
                r += (ARROW[0] - r) * arrow_mask
                g += (ARROW[1] - g) * arrow_mask
                b += (ARROW[2] - b) * arrow_mask

            pixels[row + x] = [r, g, b, alpha * 255.0]

    return pixels


def downsample(pixels, src_size, dst_size):
    """Усреднение блоков src_size -> dst_size с заполнением альфой."""
    factor = src_size // dst_size
    result = []
    for dy in range(dst_size):
        for dx in range(dst_size):
            r = g = b = a = 0.0
            for sy in range(factor):
                row = (dy * factor + sy) * src_size
                for sx in range(factor):
                    pixel = pixels[row + dx * factor + sx]
                    r += pixel[0]
                    g += pixel[1]
                    b += pixel[2]
                    a += pixel[3]
            count = factor * factor
            result.append(
                (round(r / count), round(g / count),
                 round(b / count), round(a / count))
            )
    return result


def encode_png(pixels, size):
    """RGBA PNG без фильтров — только стандартный zlib."""
    raw = bytearray()
    for y in range(size):
        raw.append(0)  # фильтр None
        row = y * size
        for x in range(size):
            r, g, b, a = pixels[row + x]
            raw.extend((r, g, b, a))

    def chunk(tag, data):
        body = tag + data
        return (
            struct.pack(">I", len(data))
            + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)
        )

    return b"".join((
        b"\x89PNG\r\n\x1a\n",
        chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)),
        chunk(b"IDAT", zlib.compress(bytes(raw), 9)),
        chunk(b"IEND", b""),
    ))


def encode_bmp_dib(pixels, size):
    """32-битный DIB (XOR BGRA снизу вверх) + пустая AND-маска."""
    xor = bytearray()
    for y in range(size - 1, -1, -1):
        row = y * size
        for x in range(size):
            r, g, b, a = pixels[row + x]
            xor.extend((b, g, r, a))
    and_row = bytearray(((size + 31) // 32) * 4)
    and_mask = and_row * size
    header = struct.pack(
        "<IiiHHIIiiII",
        40,             # biSize
        size,           # biWidth
        size * 2,       # biHeight (XOR + AND)
        1,              # biPlanes
        32,             # biBitCount
        0,              # biCompression = BI_RGB
        len(xor) + len(and_mask),
        0, 0, 0, 0,
    )
    return header + bytes(xor) + bytes(and_mask)


def build_ico(path, canvas_pixels=None):
    """Записывает ICO; canvas_pixels можно передать, чтобы не рендерить дважды."""
    sizes = (256, 64, 48, 32, 16)
    if canvas_pixels is None:
        canvas_pixels = render_rgba(CANVAS)
    scaled = {256: downsample(canvas_pixels, CANVAS, FINAL)}
    for size in sizes[1:]:
        scaled[size] = downsample(scaled[256], FINAL, size)

    entries = []
    for size in sizes:
        if size == 256:
            data = encode_png(scaled[size], size)
        else:
            data = encode_bmp_dib(scaled[size], size)
        entries.append((size, data))

    offset = 6 + 16 * len(entries)
    directory = bytearray(struct.pack("<HHH", 0, 1, len(entries)))
    blobs = []
    for size, data in entries:
        # Для 256px в заголовке записи пишется 0.
        dim = 0 if size >= 256 else size
        directory.extend(struct.pack(
            "<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset,
        ))
        blobs.append(data)
        offset += len(data)

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(directory) + b"".join(blobs))
    print(f"Иконка записана: {path} ({path.stat().st_size} байт, "
          f"размеры: {', '.join(map(str, sizes))})")


def build_png(path, canvas_pixels=None, canvas_size=CANVAS):
    """Записывает 256×256 assets/app_icon.png для macOS и Linux.

    canvas_size нужен тестам: позволяет передать уже готовую канву
    конечного размера и пропустить дорогой рендер полного CANVAS.
    """
    if canvas_pixels is None:
        canvas_pixels = render_rgba(canvas_size)
    scaled = (
        canvas_pixels if canvas_size == FINAL
        else downsample(canvas_pixels, canvas_size, FINAL)
    )
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encode_png(scaled, FINAL))
    print(f"PNG-иконка записана: {path} ({path.stat().st_size} байт, "
          f"{FINAL}x{FINAL})")
    return path


if __name__ == "__main__":
    default = Path(__file__).resolve().parent.parent / "assets" / "app_icon.ico"
    ico_path = Path(sys.argv[1]) if len(sys.argv) > 1 else default
    canvas = render_rgba(CANVAS)
    build_ico(ico_path, canvas)
    build_png(ico_path.with_name("app_icon.png"), canvas)
