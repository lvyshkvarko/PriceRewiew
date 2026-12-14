from datetime import datetime
from io import BytesIO
from math import ceil, floor, log10
from pathlib import Path
import os
from textwrap import shorten

from PIL import Image, ImageDraw, ImageFont

from tracker import MOSCOW, money, price_label


COLORS = {"regular": "#6246EA", "wallet": "#007F70", "reported": "#B35A11"}
INK = "#1E2541"
MUTED = "#56627B"


def chart_font(size, bold=False):
    windows = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    candidates = (windows / ("segoeuib.ttf" if bold else "segoeui.ttf"), name,
                  Path("/System/Library/Fonts/Supplemental") / ("Arial Bold.ttf" if bold else "Arial.ttf"))
    for file in candidates:
        try:
            return ImageFont.truetype(str(file), size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def price_ticks(low, high):
    if high == low:
        delta = max(25, int(high * 0.025))
        low, high = max(0, low - delta), high + delta
    magnitude = 10 ** floor(log10(max(1, (high - low) / 4)))
    step = next(magnitude * factor for factor in (1, 2, 5, 10) if magnitude * factor >= (high - low) / 4)
    start = low // step * step
    end = ceil(high / step) * step
    if high == end:
        end += step
    return list(range(start, end + 1, step))


def render_price_chart(title, market, series, *, archived=False):
    points = [point for values in series.values() for point in values]
    if not points:
        raise ValueError("Price history is empty")
    dates, prices = zip(*points)
    first, last = min(dates), max(dates)
    ticks = price_ticks(min(prices), max(prices))
    time_span = last - first
    start, end = (first, last) if time_span else (first - 3600, last + 3600)

    image = Image.new("RGB", (1120, 730), "#EEF1FF")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((24, 24, 1096, 706), radius=30, fill="#FFFFFF")
    draw.rounded_rectangle((52, 52, 1068, 177), radius=22, fill="#F0EDFF")
    heading = "Архив цен" if archived else "Динамика цены"
    draw.text((79, 66), heading, fill=INK, font=chart_font(40, bold=True))
    draw.text((81, 130), shorten(title, width=64, placeholder="…"), fill=MUTED, font=chart_font(24))

    small = chart_font(20)
    axis = chart_font(20)
    y_high, y_low = ticks[-1], ticks[0]
    left, right, top, bottom = 198, 1011, 225, 554

    def x_at(stamp):
        return left + 15 + (stamp - start) * (right - left - 30) / (end - start)

    def y_at(cents):
        return bottom - 9 - (cents - y_low) * (bottom - top - 18) / (y_high - y_low)

    for price in ticks:
        y = y_at(price)
        draw.text((left - 17, y), money(price), fill=MUTED, font=axis, anchor="rm")
        draw.line((left, y, right, y), fill="#E4E8F4", width=2)

    stamps = [first] if not time_span else [first + i * time_span // 4 for i in range(5)]
    previous_label = None
    for index, stamp in enumerate(stamps):
        x = x_at(stamp)
        pattern = "%d.%m.%y" if archived else "%d.%m %H:%M" if time_span < 86400 else "%d.%m"
        label = datetime.fromtimestamp(stamp, MOSCOW).strftime(pattern)
        if label == previous_label:
            continue
        previous_label = label
        draw.line((x, top, x, bottom), fill="#EEF1F8", width=2)
        anchor = "mt" if len(stamps) == 1 or 0 < index < len(stamps) - 1 else ("lt" if index == 0 else "rt")
        draw.text((x, 568), label, fill=MUTED, font=axis, anchor=anchor)

    for kind, observations in series.items():
        coordinates = [(x_at(stamp), y_at(cents)) for stamp, cents in observations]
        if len(coordinates) > 1:
            draw.line(coordinates, fill=COLORS[kind], width=6, joint="curve")
        for x, y in coordinates[-1:] if len(coordinates) > 24 else coordinates:
            draw.ellipse((x - 6, y - 6, x + 6, y + 6), fill=COLORS[kind], outline="#FFFFFF", width=2)

    for index, (kind, observations) in enumerate(series.items()):
        x = 79 + (285 if len(series) == 3 else 388) * index
        color = COLORS[kind]
        draw.rounded_rectangle((x, 634, x + 22, 656), radius=5, fill=color)
        draw.text((x + 34, 630), price_label(market, kind), fill=INK, font=small)
        draw.text((x + 34, 661), money(observations[-1][1]), fill=color, font=chart_font(19, bold=True))
    draw.text((1035, 637), "Время МСК", fill=MUTED, font=small, anchor="rt")
    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    return output.getvalue()
