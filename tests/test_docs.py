"""Check the repository's inline Markdown links without network access."""
import re
import unittest
from urllib.parse import unquote, urlsplit

from queue_paths import REPO


def markdown_lines(path):
    fenced = False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            yield number, line


def anchors(path):
    # The guides use ATX headings with English or Chinese section names.
    result = set()
    for _, line in markdown_lines(path):
        heading = re.match(r"^#{1,6}\s+(.+)", line)
        if heading:
            title = heading[1].strip().lower()
            result.add(re.sub(r"[^\w -]", "", title).replace(" ", "-"))
    return result


class DocumentationTests(unittest.TestCase):
    def test_local_links(self):
        guides = [REPO / name for name in ("README.md", "GUIDE_ZH.md", "AGENTS.md")]
        for directory in ("docs", "src", "config", "modules", "skills"):
            guides.extend((REPO / directory).rglob("*.md"))
        for guide in guides:
            for number, line in markdown_lines(guide):
                for link in re.findall(r"\]\(([^)\s]+)\)", line):
                    url = urlsplit(link)
                    if url.scheme or url.netloc:
                        continue
                    with self.subTest(file=str(guide.relative_to(REPO)), line=number, link=link):
                        target = (guide.parent / unquote(url.path)).resolve() if url.path else guide
                        self.assertIn(REPO, (target, *target.parents))
                        self.assertTrue(target.exists(), f"Missing file or directory: {target}")
                        if url.fragment and target.suffix == ".md":
                            self.assertIn(unquote(url.fragment), anchors(target))
