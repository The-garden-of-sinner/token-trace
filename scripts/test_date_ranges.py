"""首页和统计的本地日期回归。只使用临时构造的会话与 HTML。"""
import datetime
import html
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trace_server as T


class Index:
    def __init__(self, sessions):
        self.data = sessions
        self.privacy = T.PrivacyRules()

    def sessions(self, **kwargs):
        return self.data


def render(q, sessions=()):
    with patch.object(T, "STORE", Index(sessions)):
        return T.v_index({k: [v] for k, v in q.items()})


def follow(page, field, which):
    """跟随对应日历的真实链接，避免只检查页面是否出现过某个日期。"""
    panels = re.findall(r'<details name="index-cal".*?</details>', page, re.S)
    panel = panels[0 if field == "from" else 1]
    for attrs, text in re.findall(r"<a ([^>]*)>([^<]+)</a>", panel):
        if text == which or 'aria-label="%s"' % which in attrs:
            href = html.unescape(re.search(r'href="([^"]+)"', attrs)[1])
            return dict((k, v[0]) for k, v in parse_qs(urlsplit(href).query).items())
    raise AssertionError(which)


class DateControls(unittest.TestCase):
    def test_choose_both_in_either_order(self):
        base = dict(ws="/project & notes", src="codex", sort="calls", order="asc")
        for first, last in (("from", "to"), ("to", "from")):
            q = dict(base, cal="2024-02", calfield=first, p="4")
            q = follow(render(q), first, "29")
            self.assertEqual(q, dict(base, **{first: "2024-02-29"}))
            q = follow(render(q), last, "29")
            self.assertEqual(q, dict(base, **{"from": "2024-02-29", "to": "2024-02-29"}))

    def test_month_navigation_keeps_both_and_clear_removes_only_one(self):
        q = {"from": "2025-12-29", "to": "2026-01-02"}
        nxt = follow(render(q), "from", "下个月")
        self.assertEqual(nxt, dict(q, cal="2026-01", calfield="from"))
        changed = follow(render(nxt), "from", "1")
        self.assertEqual(changed, {"from": "2026-01-01", "to": q["to"]})
        self.assertEqual(follow(render(changed), "to", "清除"), {"from": "2026-01-01"})

    def test_clear_presets_and_reversed_range(self):
        page = render({"from": "2026-02-01", "to": "2026-01-01", "src": "codex"})
        self.assertIn("起始日期不能晚于结束日期", page)
        self.assertIn('href="/?src=codex">全部</a>', page)
        self.assertNotIn("<script", page.lower())


if __name__ == "__main__":
    unittest.main()
