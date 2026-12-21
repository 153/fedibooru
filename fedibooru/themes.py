"""The colour themes and accent colours a person can choose, as on Fedibbs. The themes' colours are in static/style.css,
one `[data-theme=...]` block each; this list is what the pickers offer and what the server accepts.

The accent (links, buttons, highlights) can be any colour. It's served as a small stylesheet, /accent/<hex>.css, because
the CSP allows no inline styles, and it keeps the colour's hue while darkening or lightening it until links are readable
on each theme's backgrounds."""

from __future__ import annotations

import colorsys

# key, name, what it's like. "auto" follows the device's light or dark setting.
THEMES: list[tuple[str, str, str]] = [
    ("auto", "Automatic", "Light or dark, like your device"),
    ("light", "Light", "Plain greys"),
    ("dark", "Dark", "Plain greys, easy on the eyes at night"),
    ("paper", "Paper", "Warm cream with a serif font"),
    ("terminal", "Terminal", "Green phosphor, monospace, square corners"),
    ("amber", "Amber", "Amber phosphor, monospace, square corners"),
    ("contrast", "High contrast", "Black and white, yellow links, underlined"),
]
KEYS = [key for key, _, _ in THEMES]
NAMES = {key: name for key, name, _ in THEMES}
DARK = {"dark", "terminal", "amber", "contrast"}

# The quick picks on the settings page. Each needs a `.chip.c<hex>` rule in style.css.
ACCENT_PRESETS: list[tuple[str, str]] = [
    ("14548f", "Blue"), ("9c1f1f", "Red"), ("d9731a", "Orange"), ("2f9a4a", "Green"),
    ("13908f", "Teal"), ("7b4fd6", "Violet"), ("d23f8f", "Pink"), ("5a6b85", "Slate"),
]


def valid(key: str | None) -> str | None:
    return key if key in KEYS else None


def valid_accent(value: str | None) -> str | None:
    """A colour as six lower-case hex digits ("#3D7CFF" -> "3d7cff"), or None."""
    text = (value or "").strip().lstrip("#").lower()
    return text if len(text) == 6 and all(c in "0123456789abcdef" for c in text) else None


def _rgb(hex6: str) -> tuple[float, float, float]:
    hex6 = hex6.lstrip("#")
    return tuple(int(hex6[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{round(max(0.0, min(1.0, c)) * 255):02x}" for c in rgb)


def _luminance(colour: str) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(c) for c in _rgb(colour))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _readable(hex6: str, backgrounds: list[str], target: float, lighten: bool) -> str:
    """`hex6`, darkened or lightened (same hue) until it has `target` contrast with every background."""
    h, l, s = colorsys.rgb_to_hls(*_rgb(hex6))
    for _ in range(101):
        colour = _hex(colorsys.hls_to_rgb(h, l, s))
        if all(contrast(colour, bg) >= target for bg in backgrounds):
            return colour
        l = min(1.0, l + 0.01) if lighten else max(0.0, l - 0.01)
    return "#ffffff" if lighten else "#000000"


def _ink(colour: str) -> str:
    """Text on buttons filled with `colour`."""
    return "#ffffff" if contrast(colour, "#ffffff") >= contrast(colour, "#000000") else "#000000"


LIGHT_BACKGROUNDS = ["#ffffff", "#f3f3f3", "#e6e6e6", "#fbf7ee", "#f1eadc"]          # light, paper
DARK_BACKGROUNDS = ["#202020", "#161616", "#0f170f", "#0a100a", "#1a1204", "#120c02"]  # dark, terminal, amber


def accent_css(hex6: str) -> str:
    light = _readable(hex6, LIGHT_BACKGROUNDS, 4.5, lighten=False)
    dark = _readable(hex6, DARK_BACKGROUNDS, 4.5, lighten=True)
    bold = _readable(hex6, ["#000000"], 7, lighten=True)
    return (f"/* accent #{hex6}: see fedibooru/themes.py */\n"
            f"[data-theme=auto] {{ --accent: light-dark({light}, {dark}); --accent-ink: light-dark({_ink(light)}, {_ink(dark)}); }}\n"
            f"[data-theme=light], [data-theme=paper] {{ --accent: {light}; --accent-ink: {_ink(light)}; }}\n"
            f"[data-theme=dark], [data-theme=terminal], [data-theme=amber] {{ --accent: {dark}; --accent-ink: {_ink(dark)}; }}\n"
            f"[data-theme=contrast] {{ --accent: {bold}; --accent-ink: {_ink(bold)}; }}\n")
