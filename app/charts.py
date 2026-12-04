"""服务端 SVG 环形图：不依赖任何前端脚本（CSP 仅允许 self 脚本）。"""
from __future__ import annotations

import math
from typing import Any, Callable

PALETTE = (
    "#4c8dff",
    "#31c48d",
    "#f6a723",
    "#a874f5",
    "#ec6a5e",
    "#2fb6d9",
    "#8b95a7",
    "#d9dee8",
)

VIEWBOX = 148
RADIUS = 56
STROKE = 18
CENTER = VIEWBOX / 2
CIRCUMFERENCE = 2 * math.pi * RADIUS


def donut(
    items: list[dict[str, Any]],
    *,
    head: int = 6,
    other_label: str = "其他",
    value_key: str = "value",
    label_key: str = "label",
    fmt: Callable[[float], str] | None = None,
    center_label: str = "",
) -> dict[str, Any]:
    """把数据聚合成环形图所需的几何参数。

    超过 ``head`` 项的尾部合并为“其他”，保证图例可读。
    """
    cleaned: list[tuple[str, float]] = []
    for item in items or []:
        try:
            value = float(item.get(value_key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            continue
        cleaned.append((str(item.get(label_key) or "未知"), value))

    cleaned.sort(key=lambda pair: pair[1], reverse=True)
    if len(cleaned) > head:
        rest = sum(value for _, value in cleaned[head:])
        cleaned = cleaned[:head]
        if rest > 0:
            cleaned.append((other_label, rest))

    total = sum(value for _, value in cleaned)
    formatter = fmt or (lambda v: f"{v:,.0f}")
    segments: list[dict[str, Any]] = []
    offset = 0.0
    for index, (label, value) in enumerate(cleaned):
        fraction = value / total if total else 0.0
        dash = fraction * CIRCUMFERENCE
        segments.append(
            {
                "label": label,
                "value": value,
                "display": formatter(value),
                "percent": fraction * 100,
                "percent_display": f"{fraction * 100:.1f}%",
                "color": PALETTE[index % len(PALETTE)],
                "dash": round(dash, 3),
                "gap": round(CIRCUMFERENCE - dash, 3),
                "offset": round(CIRCUMFERENCE - offset, 3),
            }
        )
        offset += dash

    return {
        "segments": segments,
        "total": total,
        "total_display": formatter(total),
        "center_label": center_label,
        "empty": not segments,
        "viewbox": VIEWBOX,
        "center": CENTER,
        "radius": RADIUS,
        "stroke": STROKE,
        "circumference": round(CIRCUMFERENCE, 3),
    }
