"""The diagrams in docs/diagrams are rendered from their PlantUML sources.

scripts/render-diagrams.sh renders every source in a light and a dark variant and
writes checksums.sha256. A source changed without rendering again, or a rendered
file edited by hand, fails here.
"""

import hashlib
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIAGRAMS = ROOT / "docs/diagrams"


def recorded() -> dict[str, str]:
    lines = (DIAGRAMS / "checksums.sha256").read_text(encoding="utf-8").splitlines()
    return {name: digest for digest, name in (line.split("  ", 1) for line in lines if line)}


class DiagramTest(unittest.TestCase):
    def test_every_source_has_a_light_and_a_dark_rendering(self):
        sources = sorted(DIAGRAMS.glob("*.puml"))
        self.assertTrue(sources)
        for source in sources:
            for variant in ("light", "dark"):
                self.assertTrue((DIAGRAMS / f"{source.stem}-{variant}.svg").is_file(), f"{source.name}: {variant}")

    def test_renderings_match_their_sources(self):
        files = {p.name for p in DIAGRAMS.iterdir() if p.suffix in (".puml", ".svg")}
        sums = recorded()
        self.assertEqual(set(sums), files, "run scripts/render-diagrams.sh")
        for name, digest in sums.items():
            actual = hashlib.sha256((DIAGRAMS / name).read_bytes()).hexdigest()
            self.assertEqual(actual, digest, f"{name} changed: run scripts/render-diagrams.sh")

    def test_the_readme_shows_only_existing_diagrams(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        shown = set(re.findall(r"docs/diagrams/([\w-]+\.svg)", text))
        self.assertTrue(shown)
        for name in shown:
            self.assertTrue((DIAGRAMS / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
