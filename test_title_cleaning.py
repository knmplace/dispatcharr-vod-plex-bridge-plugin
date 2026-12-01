"""Naming regressions. Run: python -m unittest test_title_cleaning -v.

Requires requests, the same dependency imported by the plugin at runtime.
No Dispatcharr database, provider connection, or Plex server is needed.
"""

import unittest

from bridge import BridgeCore


class TitleCleaningTests(unittest.TestCase):
    def setUp(self):
        # Title cleanup uses class constants only; skip runtime initialization.
        self.bridge = BridgeCore.__new__(BridgeCore)

    def test_boxed_country_prefixes(self):
        for bar in ("|", "┃", "│"):
            with self.subTest(bar=bar):
                self.assertEqual(
                    self.bridge._clean_title(f"{bar}NL{bar} Whiplash - 2014 HEVC"),
                    "Whiplash",
                )

    def test_single_bar_provider_prefixes(self):
        for bar in ("|", "┃", "│"):
            for code in ("BE", "NL", "EN", "FR", "US", "USA"):
                with self.subTest(bar=bar, code=code):
                    self.assertEqual(
                        self.bridge._clean_title(f"{code}{bar} 10 Jaar BlindGetrouwd"),
                        "10 Jaar BlindGetrouwd",
                    )
        self.assertEqual(
            self.bridge._clean_title("EN┃ Devil's Peak - 2023 HEVC"),
            "Devil's Peak",
        )

    def test_technical_suffix_after_release_year(self):
        for year in (" - 2014", " (2014)"):
            for suffix in ("HEVC", "hevc", "H.264", "H265", "X264", "AVC",
                           "4K", "2160p", "1080P", "720P", "HDR", "UHD",
                           "FHD", "HD", "SD", "1080p HEVC HDR"):
                with self.subTest(year=year, suffix=suffix):
                    self.assertEqual(
                        self.bridge._clean_title(f"Whiplash{year} {suffix}"),
                        "Whiplash",
                    )

    def test_generated_movie_name_has_one_year(self):
        title = self.bridge._clean_title("┃NL┃ Whiplash - 2014 HEVC")
        self.assertEqual(f"{title} (2014) [138823].mkv",
                         "Whiplash (2014) [138823].mkv")

    def test_existing_cleanup(self):
        cases = {
            "EN - Whiplash - 2014 HEVC": "Whiplash",
            "Whiplash (2014)": "Whiplash",
            "The Hunt (2026) (FR)": "The Hunt",
            "A+ - The Hunt (2026) (FR)": "The Hunt",
            "2LDK - 2003": "2LDK",
        }
        for title, expected in cases.items():
            with self.subTest(title=title):
                self.assertEqual(self.bridge._clean_title(title), expected)

    def test_preserves_title_text(self):
        for title in ("1917", "2001 A Space Odyssey", "9 - Nine", "HEVC",
                      "Whiplash HEVC", "Whiplash - 2014 Remastered",
                      "┃XX┃ Whiplash", "XX┃ Whiplash", "┃NL┃", "BE┃",
                      "EN┃", "The EN┃ Story", "Hanna (EN)"):
            with self.subTest(title=title):
                self.assertEqual(self.bridge._clean_title(title), title)


if __name__ == "__main__":
    unittest.main()
