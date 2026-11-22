"""Keep theme colors legible against the backgrounds used in Source Diff."""

# Third party imports
from qtpy.QtGui import QColor


def blend(base: QColor, overlay: QColor, weight: float) -> QColor:
    """Mix opaque sRGB colors by the given proportion of overlay."""
    channels = (
        round(original + (tint - original) * weight)
        for original, tint in zip(base.getRgb()[:3], overlay.getRgb()[:3])
    )
    return QColor(*channels)


def _luminance(color: QColor) -> float:
    """Return relative luminance after linearizing the sRGB channels."""
    result = 0.0
    for channel, coefficient in zip(color.getRgb()[:3], (0.2126, 0.7152, 0.0722)):
        value = channel / 255
        linear = value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
        result += coefficient * linear
    return result


def contrast_ratio(foreground: QColor, background: QColor) -> float:
    """Return the contrast ratio of two opaque sRGB colors."""
    low, high = sorted((_luminance(foreground), _luminance(background)))
    return (high + 0.05) / (low + 0.05)


def readable_foreground(
    color: QColor,
    background: QColor,
    *other_backgrounds: QColor,
    minimum_contrast: float = 4.5,
) -> QColor:
    """Shift the theme color's lightness only as far as readability requires."""
    backgrounds = (background, *other_backgrounds)

    def worst_contrast(candidate: QColor) -> float:
        return min(contrast_ratio(candidate, fill) for fill in backgrounds)

    if worst_contrast(color) >= minimum_contrast:
        return color

    endpoint = max((QColor(0, 0, 0), QColor(255, 255, 255)), key=worst_contrast)
    if worst_contrast(endpoint) < minimum_contrast:
        return endpoint

    low, high = 0.0, 1.0
    for _ in range(10):
        weight = (low + high) / 2
        if worst_contrast(blend(color, endpoint, weight)) >= minimum_contrast:
            high = weight
        else:
            low = weight
    return blend(color, endpoint, high)
