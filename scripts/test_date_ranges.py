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
from server import views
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
    def test_empty_state_preserves_public_scope_and_never_mixes_in_demo_sessions(self):
        for q in ({}, {"public": "1"}):
            page = render(q)
            self.assertIn('href="/demo"', page)
            self.assertIn('href="/demo?lang=en"', page)
            self.assertNotIn("TestBatchGetConcurrent", page)
            self.assertNotIn('class="session-list"', page)
        narrowed = render({"public": "1", "ws": "/project", "src": "codex", "from": "2024-02-29"})
        self.assertIn('href="/?public=1">清除平台、工作区和日期筛选', narrowed)
        self.assertNotIn("打开交接练习", narrowed)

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


def session(sid, ws, days, src="workbuddy"):
    """每天一条计费调用，用不同模型、命中、输出和积分检测跨日污染。"""
    last = max(days)
    pin = sum(days.values())
    return dict(id=sid, src=src, ws=ws, title="title-"+sid, agent="test", is_sub=False,
                root="", first_ts=0, agent_calls=[], agent_reqs=[], credit=pin/10,
                model="m"+last, models={"m"+k: n for k, n in days.items()},
                days={k: [n, 1] for k, n in days.items()},
                day_models={k: {"m"+k: n} for k, n in days.items()},
                _day_usage={k: [n//2, n//5, n/10] for k, n in days.items()},
                mtime=datetime.datetime.fromisoformat(last+"T20:00:00").timestamp(),
                calls=len(days), pin=pin, hit=pin//2, pout=pin//5, turns=3)


class IndexScope(unittest.TestCase):
    day = "2024-02-29"
    bounds = {"from": day, "to": day}

    def setUp(self):
        self.items = [session("A", "/w", {self.day: 100, "2024-03-01": 300}),
                      session("B", "/w", {"2024-02-28": 40, self.day: 50}),
                      session("C", "/other", {self.day: 10}, "codex")]

    def display(self, filters):
        with patch.object(T, "kpi", wraps=T.kpi) as capture:
            page = render(filters, self.items)
            return page, dict(capture.call_args.args[0])

    def test_full_calendar_and_single_day_agree(self):
        full, total = self.display({})
        current, kpi = self.display(self.bounds)
        self.assertEqual(total["累计输入 token"], "500")
        self.assertEqual((kpi["会话"], kpi["模型调用"]), ("3", "3"))
        self.assertEqual((kpi["累计输入 token"], kpi["累计输出 token"]), ("160", "32"))
        for page in (full, current):
            self.assertIn(self.day+"&#10;160 token", page)
        self.assertIn("输入 100</span>", current)
        self.assertNotIn("输入 400</span>", current)
        self.assertIn("输出 20</span>", current)
        self.assertIn("15.0 分", current)
        self.assertEqual(self.items[0]["pin"], 400)
        self.assertEqual(self.items[0]["days"]["2024-03-01"], [300, 1])

    def test_workspace_platform_and_cache(self):
        for ws, pin in (("/w", "150"), ("/other", "10"), ("/w", "150")):
            page, kpi = self.display(dict(self.bounds, ws=ws))
            self.assertEqual(kpi["累计输入 token"], pin)
            self.assertIn(" "+pin+" token", page)
        page, kpi = self.display(dict(self.bounds, src="workbuddy"))
        self.assertEqual(kpi["累计输入 token"], "150")
        self.assertIn("m"+self.day, page)
        self.assertNotIn("m2024-03-01", page)
        self.assertIn("m"+self.day+" 150 token", page)

    def test_mtime_option_keeps_whole_session_and_own_calendar(self):
        page, kpi = self.display(dict(self.bounds, time_by="mtime"))
        self.assertEqual((kpi["会话"], kpi["累计输入 token"]), ("2", "100"))
        self.assertIn(self.day+"&#10;100 token", page)
        self.assertNotIn("title-A", page)
        self.assertEqual(follow(page, "to", "清除"), {"from": self.day, "time_by": "mtime"})
        self.assertIn("修改日", page)
        self.assertIn(self.day+"&#10;160 token", self.display(self.bounds)[0])

    def test_open_bounds_across_month_and_empty(self):
        for lo, hi, expected in (("", self.day, 200), (self.day, "", 460),
                                 ("2024-02-28", "2024-03-01", 500),
                                 ("2024-03-02", "", 0), ("2024-03-01", self.day, 0)):
            rows = views._index_period(self.items, lo, hi)
            self.assertEqual(sum(r["pin"] for r in rows), expected)
            self.assertEqual(sum(r["hit"] for r in rows), expected//2)
            self.assertEqual(sum(r["pout"] for r in rows), expected//5)

    def test_nested_rows_keep_filtered_amounts(self):
        self.items[0]["is_sub"] = True
        with patch.object(T, "_subagent_relations_cached", return_value=({"B": [self.items[0]]}, [])):
            page = render(self.bounds, self.items)
        self.assertIn('class="row subagent child"', page)
        self.assertIn("输入 100</span>", page)
        self.assertNotIn("输入 400</span>", page)

    def test_partial_usage_and_exact_calendar_tip(self):
        self.items[0].pop("_day_usage")
        page, kpi = self.display(self.bounds)
        self.assertEqual(kpi["累计输入 token"], "160")
        self.assertEqual(kpi["累计输出 token"], "—")
        self.assertIn("缺少逐日明细", page)
        self.items = [session("long", "/w", {self.day: 110045})]
        page, kpi = self.display(self.bounds)
        self.assertEqual(kpi["累计输入 token"], "110,045")
        self.assertIn("110,045 token", page)

    def test_scope_is_preserved_when_navigating(self):
        q = dict(self.bounds, ws="/w", time_by="mtime", sort="calls")
        page = render(q, self.items)
        urls = [parse_qs(urlsplit(html.unescape(href)).query)
                for href in re.findall(r'href="(/\?[^"]+)"', page)]
        for params in ({"fresh": "1"}, {"src": "workbuddy"}, {"order": "asc"}):
            self.assertTrue(any(all(link.get(k) == [v] for k, v in dict(q, **params).items())
                                for link in urls), params)
        # 副标题不再承载日期口径说明；切换按钮旁以圆圈 i 悬浮提示展示当前口径。
        self.assertNotIn("按调用日统计用量", page)
        self.assertNotIn("缺调用日期", page)
        self.assertIn('class="info-i"', page)
        self.assertIn("按最后修改日筛选整段会话", page)
        nodate = dict(session("nodate", "/w", {self.day: 100}), days={}, day_models={}, _day_usage={})
        call_page = render(dict(self.bounds, ws="/w"), [nodate])
        sub_html = re.search(r'class="sub[^"]*">(.*?)</div>', call_page, re.S) or re.search(r'class="sub[^"]*">(.*?)</p>', call_page, re.S)
        self.assertIsNotNone(sub_html)
        self.assertNotIn("按调用日统计用量", sub_html.group(1))
        self.assertNotIn("缺调用日期", sub_html.group(1))
        self.assertIn("只计所选日期内的模型调用用量", call_page)
        self.assertIn("当前 1 个会话缺调用日期，按修改日计", call_page)

    def test_public_scope_follows_navigation_and_clears_independently(self):
        q = dict(self.bounds, public="1", time_by="mtime", ws="/w")
        page = render(q, self.items)
        # 副标题不再重复口径文案；公开态由「仅公开」开关的高亮承载，详情在圆圈 i 中。
        self.assertRegex(page, r'class="on"[^>]*title="和公开 API 使用相同的会话范围"')
        self.assertIn('aria-label="统计口径说明"', page)
        self.assertEqual(follow(page, "to", "28"), dict(q, to="2024-02-28"))
        self.assertEqual(follow(page, "to", "下个月"), dict(q, cal="2024-03", calfield="to"))
        links = [urlsplit(html.unescape(href)) for href in re.findall(r'href="(/[^"]+)"', page)]
        for field in ("sort", "fresh", "src"):
            self.assertTrue(any(field in parse_qs(u.query) and parse_qs(u.query).get("public") == ["1"]
                                for u in links))
        self.assertTrue(any(u.path == "/stats" and parse_qs(u.query).get("public") == ["1"]
                            for u in links))
        full = html.unescape(re.search(r'href="([^"]+)" title="包含隐私会话的汇总用量"', page)[1])
        self.assertEqual(parse_qs(urlsplit(full).query), {k: [v] for k, v in q.items() if k != "public"})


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
                    from server import retrieval
                    matcher = retrieval.event_matcher((day, day))
                    for ts in (0, None, -1, int(lo * 1000) - 1, int(lo * 1000),
                               int(hi * 1000) - 1, int(hi * 1000), int(lo), 99_999_999_999_999):
                        self.assertEqual(matcher(ts), retrieval.event_in_range(ts, (day, day)), (day, ts))
        finally:
            time.tzset()

    def test_call_state_bounds_and_outline_equivalence(self):
        import random
        rng = random.Random(2027)
        for trial in range(200):
            n_b = rng.randint(0, 50)
            lens = [0 if rng.random() < 0.25 else rng.randint(1, 50000) for _ in range(n_b)]
            pref = [0]
            for ln in lens:
                pref.append(pref[-1] + ln)
            vf = rng.randint(0, n_b)
            ctxN = rng.randint(vf, n_b)
            pin = 0 if rng.random() < 0.1 else rng.randint(1, 2_000_000)
            hit = rng.choice([0, pin, pin + 5, rng.randint(0, max(1, pin))]) if pin else 0
            d = {"ctx": [{"n": ln} for ln in lens], "pref": pref,
                 "calls": [{"ctxN": ctxN, "vf": vf, "pin": pin, "hit": hit}]}
            lo, hit_end, miss_start, hi, has_pin = T.call_state_bounds(d, 0)
            for st in ("all", "hit", "part", "miss"):
                got = list(T.call_state_range(d, 0, st))
                exp = (list(range(lo, hi)) if st == "all"
                       else [j for j in range(lo, hi) if T.call_state(d, 0, j) == st])
                self.assertEqual(got, exp, (trial, st, vf, ctxN, pin, hit))
            o = T.call_outline(d, 0)
            exp_hits = sum(1 for j in range(lo, hi) if T.call_state(d, 0, j) == "hit") if pin else 0
            self.assertEqual(o["hit_blocks"], exp_hits)
            self.assertEqual(o["miss_blocks"], (hi - lo) - exp_hits if pin else 0)
            for j in range(lo, hi):
                fast_st = ("none" if not has_pin else
                           ("hit" if j < hit_end else ("part" if j < miss_start else "miss")))
                self.assertEqual(fast_st, T.call_state(d, 0, j))

    def test_retrieval_uses_ic_candidate_sids_and_tree_callrows(self):
        from array import array
        from unittest.mock import patch
        from server import actions, retrieval
        import gen_trace as G

        base = [
            {"id": "s-hit", "src": "workbuddy", "ws": "/w", "title": "hit", "mtime": 200, "path": "/p1"},
            {"id": "s-skip", "src": "workbuddy", "ws": "/w", "title": "skip", "mtime": 100, "path": "/p2"},
        ]
        seen_content = []
        seen_req_all = []

        def fake_cand(term, fp, require_all_scope=False):
            seen_req_all.append(require_all_scope)
            return ({"s-hit"}, {"s-hit", "s-skip"})

        def fake_content(host, s, **kw):
            seen_content.append(s["id"])
            ctx = [{"k": "user", "l": "user", "n": 10, "t": "needle here", "ts": 1767000000000}]
            return ctx, [], {}, []

        with patch.object(T._IC, "enabled", return_value=True), \
                patch.object(T._IC, "candidate_sids", side_effect=fake_cand), \
                patch.object(T, "_index_fingerprint", return_value={}), \
                patch.object(T.STORE, "is_cached", return_value=False), \
                patch.object(T, "_file_may_contain", return_value=True), \
                patch.object(T, "_line_search_blocks_early", return_value=("fallback", None)), \
                patch.object(retrieval, "content", side_effect=fake_content):
            doc_b = retrieval.search(T, {"q": ["needle"], "scope": ["blocks"]}, base)
            self.assertEqual([r["sid"] for r in doc_b["data"]], ["s-hit"])
            self.assertEqual(seen_content, ["s-hit"])
            self.assertEqual(seen_req_all, [False])
            seen_content.clear()
            doc_a = retrieval.search(T, {"q": ["needle"], "scope": ["all"]}, base)
            self.assertEqual([r["sid"] for r in doc_a["data"]], ["s-hit"])
            self.assertEqual(seen_content, ["s-hit"])
            self.assertEqual(seen_req_all, [False, True])

        # actions.tree 在 CallRows 列式表与 dict 列表上计算逐字段一致
        rc = G.CallRows(
            array("I", [1, 2]), array("I", [100, 200]), array("I", [60, 150]),
            array("I", [20, 30]), array("q", [1767000000000, 1767000060000]),
            ("deepseek-v4", "deepseek-v4"), ("Bash", "Read"),
            array("d", [0.1, 0.25]), array("I", [1, 1]), array("d", [0.02, 0.05]),
        )
        dict_calls = [dict(pin=100, hit=60, pout=20, credit=0.1, cost=0.02),
                      dict(pin=200, hit=150, pout=30, credit=0.25, cost=0.05)]
        s_col = {"id": "root-1", "src": "workbuddy", "title": "t", "ws": "/w", "rows_c": rc}
        s_dct = {"id": "root-1", "src": "workbuddy", "title": "t", "ws": "/w", "rows_c": dict_calls}
        with patch.object(T.STORE, "sessions", return_value=[s_col]), \
                patch.object(T, "_subagent_relations_cached", return_value=({}, {})):
            r_col = actions.tree(T, "root-1")
        with patch.object(T.STORE, "sessions", return_value=[s_dct]), \
                patch.object(T, "_subagent_relations_cached", return_value=({}, {})):
            r_dct = actions.tree(T, "root-1")
        self.assertEqual(r_col["data"], r_dct["data"])
        self.assertEqual(r_col["meta"]["totals"], r_dct["meta"]["totals"])


if __name__ == "__main__":
    unittest.main()
