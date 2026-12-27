"""首页和统计的本地日期回归。只使用临时构造的会话与 HTML。"""
import datetime
import html
import os
from pathlib import Path
import re
import sys
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trace_server as T
from sources import codex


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


class DailyUsage(unittest.TestCase):
    def test_workbuddy_iso_and_milliseconds(self):
        day = datetime.date(2026, 12, 26)
        dt = datetime.datetime.combine(day, datetime.time(23, 59, 59, 999000))
        sc = T.G._scan_new("fixture.jsonl")
        for ts in (dt.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
                   round(dt.timestamp()*1000)):
            usage = dict(prompt_tokens=41, completion_tokens=7, credit=0.25)
            T.G._scan_acc(sc, dict(type="function_call", timestamp=ts,
                                   providerData=dict(rawUsage=usage, model="fixture"),
                                   message=dict(usage=dict(cache_read_input_tokens=13))))
        self.assertEqual(sc["days"], {day.isoformat(): [82, 2]})
        self.assertEqual(sc["_day_usage"], {day.isoformat(): [26, 14, 0.5]})
        self.assertNotIn("_day_usage", T._public_session_view(sc))
        self.assertNotIn("_day_usage", T._PUBLIC_SESSION_FIELDS)

    def test_codex_merge_deduplicates_before_daily_totals(self):
        def call(n):
            dt = datetime.datetime(2026, 12, n, 10)
            return dict(ts=int(dt.timestamp()*1000), turn=str(n), model="fixture",
                        pin=n, hit=4, pout=3)

        def part(*days):
            return dict(sid="mock", calls=[call(n) for n in days], meta={},
                        title="demo", cwd="/mock", bad=0)

        rows = codex.merge_parsed([("a", part(25, 26)), ("b", part(26, 27))],
                                  mtime_map={"a": 1, "b": 2})
        self.assertEqual(rows[0]["calls"], 3)
        self.assertEqual(rows[0]["_day_usage"], {"2026-12-%d" % n: [4, 3, 0] for n in (25, 26, 27)})

    @unittest.skipUnless(hasattr(time, "tzset"), "tzset unavailable")
    def test_day_boundaries_follow_clock_changes(self):
        try:
            with patch.dict(os.environ, TZ="EST5EDT,M3.2.0/2,M11.1.0/2"):
                time.tzset()
                for day, hours in (("2026-03-08", 23), ("2026-11-01", 25), ("2026-12-31", 24)):
                    lo, hi = T._date_bounds_sec(day, day)
                    self.assertEqual(hi-lo, hours*3600)
                    self.assertEqual(T._parse_bound(day, end=True), hi*1000-1)
                    items = [dict(mtime=t) for t in (lo-.001, lo, hi-.001, hi)]
                    self.assertEqual(T._filter_sessions_mtime(items, day, day), items[1:3])
        finally:
            time.tzset()


if __name__ == "__main__":
    unittest.main()
