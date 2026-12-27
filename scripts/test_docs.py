"""Check offline documentation paths and anchors without starting the service."""
import posixpath
from pathlib import Path
import re
import unittest
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
ENTRIES = {"README.md", "README.en.md", "LICENSE", "token-trace-accelerate.md",
           "skills/token-trace/SKILL.md"}


def anchors(text):
    """GitHub-style fragments for the headings and compatibility anchors in this repo."""
    names = set(re.findall(r'<a (?:id|name)="([^"]+)"', text))
    for title in re.findall(r"^#{1,6} (.+)$", text, re.M):
        title = re.sub(r"\[(.+?)\]\(.*?\)", r"\1", title)
        names.add(re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-"))
    return names


class DocumentationTests(unittest.TestCase):
    def setUp(self):
        manifest = (ROOT / "scripts/docs.list").read_text(encoding="utf-8")
        self.assertTrue(manifest.endswith("\n"))
        self.files = manifest.splitlines()

    def test_manifest(self):
        self.assertEqual(self.files, sorted(set(self.files)))
        for entry in self.files:
            with self.subTest(entry=entry):
                self.assertRegex(entry, r"^(?:[\w-]+/)*[\w-]+(?:\.[\w-]+)*\.(?:md|mmd|png|svg|html)$")
                path = ROOT / "docs" / entry
                self.assertTrue(path.is_file())
                self.assertEqual(path.resolve(), path)

    def test_relative_links(self):
        included = {"docs/" + name for name in self.files} | ENTRIES
        pages = {name: (ROOT / name).read_text(encoding="utf-8")
                 for name in included if name.endswith(".md") and name != "token-trace-accelerate.md"}
        fragments = {name: anchors(text) for name, text in pages.items()}
        for name, text in pages.items():
            for link in re.findall(r"\]\(([^)\s]+)\)", text):
                url = urlsplit(link)
                if url.scheme or url.netloc:
                    continue
                with self.subTest(page=name, link=link):
                    target = posixpath.normpath(posixpath.join(
                        posixpath.dirname(name), unquote(url.path))) if url.path else name
                    self.assertIn(target, included)
                    self.assertTrue((ROOT / target).is_file())
                    if url.fragment and target in fragments:
                        self.assertIn(unquote(url.fragment), fragments[target])


if __name__ == "__main__":
    unittest.main()
