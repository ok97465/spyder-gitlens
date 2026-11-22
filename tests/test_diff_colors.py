"""Exercise the contrast correction used for diff code and markers."""

# Standard library imports
import unittest

# Third party imports
from qtpy.QtGui import QColor

# Local imports
from spyder_gitlens.diff_colors import blend, contrast_ratio, readable_foreground


class DiffColorTests(unittest.TestCase):
    def test_preserves_readable_theme_color(self) -> None:
        foreground = QColor("#9cd0ec")
        background = QColor("#192330")

        self.assertEqual(readable_foreground(foreground, background), foreground)

    def test_adjusts_dim_color_on_light_and_dark_backgrounds(self) -> None:
        for text, fill in (("#51667e", "#242931"), ("#b5bd89", "#f5f7fa")):
            with self.subTest(background=fill):
                foreground, background = QColor(text), QColor(fill)
                readable = readable_foreground(foreground, background)

                self.assertLess(contrast_ratio(foreground, background), 4.5)
                self.assertGreaterEqual(contrast_ratio(readable, background), 4.5)
                self.assertLess(abs(readable.hslHue() - foreground.hslHue()), 3)

    def test_accommodates_the_plain_and_changed_rows(self) -> None:
        background = QColor("#192330")
        changed = blend(background, QColor("#a1cd98"), 0.30)
        foreground = QColor("#a197ed")
        readable = readable_foreground(foreground, background, changed)

        self.assertGreaterEqual(contrast_ratio(foreground, background), 4.5)
        self.assertLess(contrast_ratio(foreground, changed), 4.5)
        self.assertGreaterEqual(contrast_ratio(readable, background), 4.5)
        self.assertGreaterEqual(contrast_ratio(readable, changed), 4.5)
