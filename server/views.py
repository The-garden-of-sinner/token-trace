"""HTML 页面视图渲染模块（通过 bind() 晚绑定宿主 trace_server）。"""
import base64
import datetime
import os
import re
import shlex
from urllib.parse import urlencode
from core.events import raw_workspace, workspace_matches
from core.share import carry_svg
from core import cost_text, handoff_text
from . import analytics, history, retrieval

_T = None


def bind(host):
    """绑定宿主 trace_server 模块，确保热替换与单测 monkeypatch 实时可见。"""
    global _T
    _T = host


def human_size(n):
    """字节数转可读体积：首页「源文件」这类会随数据增长的量，不写死。"""
    n = float(n or 0)
    if n >= 1024 ** 3:
        return "%.1f GB" % (n / 1024 ** 3)
    if n >= 1024 ** 2:
        return "%.0f MB" % (n / 1024 ** 2)
    return "%.0f KB" % (n / 1024.0)


INDEX_FILTERS = ("src", "ws", "sort", "order", "from", "to", "time_by", "public", "p")


def index_query(q):
    return urlencode([(key, _T.qstr(q, key)) for key in INDEX_FILTERS if _T.qstr(q, key)])


def privacy_toggle(action, target, key, enabled, inherits=False):
    workspace = target == "workspace"
    title = ("此工作区的现有和后续会话默认开启隐私模式" if workspace else
             "启用后后端 API 将屏蔽该会话数据，网页只显示统计")
    if inherits:
        title += "（跟随工作区）"
    if enabled:
        title += "。关闭时需要输入隐私密码"
    label = "工作区隐私模式" if workspace else "隐私模式"
    return ('<form class="privacy-form" method="post" action="%s">'
            '<input type="hidden" name="%s" value="%s">'
            '<button type="submit" class="privacy-toggle" role="checkbox" aria-checked="%s" '
            'title="%s" name="enabled" value="%d"><i aria-hidden="true"></i>%s</button></form>' %
            (_T.esc_attr(action), target, _T.esc_attr(key), "true" if enabled else "false", title,
             0 if enabled else 1, label))


def privacy_password_page(target, key, filters, message, prompt):
    query = "?" + filters if filters else ""
    back = _T.esc_attr("/" + query)
    workspace = target == "workspace"
    label = "工作区" if workspace else "会话"
    title = "关闭%s隐私模式" % label
    detail = "继承此设置的会话将恢复公开。" if workspace else "验证后，此会话的详情和 API 将恢复公开。"
    body = '<p>%s <b>%s</b>。%s</p><p>%s</p>' % (label, _T.esc(key), detail, _T.esc(message))
    if prompt:
        body += ('<form class="searchbox" method="post" action="%s">'
                 '<input type="hidden" name="%s" value="%s"><input type="hidden" name="enabled" value="0">'
                 '<label for="privacy-password">隐私密码</label>'
                 '<input id="privacy-password" type="password" name="password" '
                 'autocomplete="current-password" required autofocus>'
                 '<button type="submit" class="btn">验证并关闭</button></form>' %
                 (_T.esc_attr("/session-privacy" + query), target, _T.esc_attr(key)))
    else:
        command = "TokenTrace.bat privacy-password" if os.name == "nt" else "token-trace privacy-password"
        body += ('<p>安装版运行 <code>%s</code>。从源码运行时，在仓库目录执行 '
                 '<code>%s -B trace_server.py --set-privacy-password</code>。</p>' %
                 (command, "py -3" if os.name == "nt" else "python3"))
    body += '<a class="btn" href="%s">返回会话列表</a>' % back
    return _T.page(title, [("索引", "/" + query), (title, "")], body)


def _index_period(sessions, dfrom, dto, by_mtime=False):
    """首页专用的统计切片。只读轻索引，不覆盖缓存中的完整会话或详情块号。"""
    if dfrom and dto and dfrom > dto:
        return []
    if by_mtime:
        # 选择修改日时，月历也要将整段用量归到修改日，不能再按调用日切一次。
        out = []
        for s in _T._filter_sessions_mtime(sessions, dfrom, dto):
            day = _T.fmt_ts(s["mtime"], "%Y-%m-%d", "")
            out.append(dict(s, days={day: [s["pin"], s["calls"]]},
                            day_models={day: s.get("models") or {}}))
        return out
    if not (dfrom or dto):
        return sessions
    out = []
    for s in sessions:
        bins = s.get("days") or {}
        if not bins:
            # 与完整月历相同，缺全部调用日期的旧记录退回修改日。
            day = _T.fmt_ts(s["mtime"], "%Y-%m-%d", "")
            if s["pin"] and day and _T._in_range_day(day, dfrom, dto):
                out.append(dict(s, _date_fallback=True))
            continue
        days = {k: v for k, v in bins.items() if _T._in_range_day(k, dfrom, dto)}
        if not days:
            continue
        calls = sum(pair[1] for pair in days.values())
        if calls == s["calls"] and len(days) == len(bins):
            out.append(s)
            continue
        pin = sum(pair[0] for pair in days.values())
        models, day_models = {}, {}
        # v5 索引具备逐日明细。手工构造或不完整的摘要仍可核对输入与次数，
        # 不用整段的输出和积分填补缺口。
        daily = s.get("_day_usage") or {}
        partial = not days.keys() <= daily.keys()
        hit = pout = credit = 0
        for day in days:
            h, o, c = daily.get(day, (0, 0, 0))
            hit += h
            pout += o
            credit += c
            mm = (s.get("day_models") or {}).get(day, {})
            day_models[day] = mm
            for model, n in mm.items():
                models[model] = models.get(model, 0) + n
        out.append(dict(s, days=days, day_models=day_models, models=models,
                        model=max(models, key=models.get) if models else "",
                        pin=pin, calls=calls, hit=hit, miss=pin-hit, rate=hit/pin if pin else 0,
                        pout=pout, credit=credit, _partial_usage=partial))
    return out


def v_index(q, can_manage=True):
    want_refresh = _T.qstr(q, "refresh") == "1"
    want_fresh = (not want_refresh) and (_T.qstr(q, "fresh") == "1")
    if want_fresh:
        _T.STORE.fresh(light_ok=True)
    ss_all = _T.STORE.sessions(refresh=want_refresh, light_ok=True, stale_ok=not want_refresh)
    dfrom = _T._norm_date(_T.qstr(q, "from"))
    dto = _T._norm_date(_T.qstr(q, "to"))
    by_mtime = _T.qstr(q, "time_by") == "mtime"
    public_only = _T.qstr(q, "public") == "1"
    invalid_range = bool(dfrom and dto and dfrom > dto)
    period = _index_period(ss_all, dfrom, dto, by_mtime)
    rules = _T.STORE.privacy
    filter_query = index_query(q)
    privacy_action = "/session-privacy" + ("?" + filter_query if filter_query else "")
    ws = _T.qstr(q, "ws").strip()
    src = _T.qstr(q, "src")
    sort = _T.qstr(q, "sort", "mtime")
    order = _T.qstr(q, "order", "desc")
    asc = order == "asc"
    # 平台筛选：不传 = 全部（WorkBuddy 与 Codex/ZCode 合并视图）
    if ws:
        period = [s for s in period if workspace_matches(s, ws)]
    ss = [s for s in period if not src or (s.get("src") or "workbuddy") == src]
    shown = ss
    if sort == "credit":
        shown = sorted(shown, key=lambda s: s["credit"], reverse=not asc)
    elif sort == "calls":
        shown = sorted(shown, key=lambda s: s["calls"], reverse=not asc)
    else:
        shown = sorted(shown, key=lambda s: s["mtime"], reverse=not asc)

    # 子代理关系基于全量公开索引算（父/子在筛选视图或其它页时也保留归属）；按索引对象缓存，
    # 切平台 / 工作区 / 排序不再重扫数百会话与子代理时间窗。
    rel, _unmatched = _T._subagent_relations_cached(ss_all)
    sub_count = {k: len(v) for k, v in rel.items()}
    shown_by_id = {s["id"]: s for s in shown}
    shown_ids = set(shown_by_id)
    parent_of, children_of, folded_ids = {}, {}, set()
    for p, kids in rel.items():
        for k in kids:
            kid_id = k["id"]
            parent_of[kid_id] = p
            if p in shown_ids and kid_id in shown_ids and kid_id != p:
                children_of.setdefault(p, []).append(shown_by_id[kid_id])
                folded_ids.add(kid_id)
    # 首页按顶层会话分页：父会话的子会话统一折叠挂载到父行下，避免单个父会话的
    # 数十个审查/子代理会话挤占首页分页；KPI 与工作区总账仍计入全部会话（含子会话）。
    top_shown = [s for s in shown if s["id"] not in folded_ids]
    total_shown = len(top_shown)
    total_folded = len(shown) - total_shown
    pg = _T.clamp_p(q, total_shown, _T.PAGE_SESSIONS)
    lo = pg * _T.PAGE_SESSIONS
    page_items = top_shown[lo:lo + _T.PAGE_SESSIONS]

    has_ext = any((s.get("src") or "workbuddy") != "workbuddy" for s in ss_all)
    # 首页金额一律走 sc 快速扫口径（G.session_cost 按模型 token 占比分摊），
    # 与上面的 calls/pin/pout/credit 同源于 _scan_acc，避免一排 KPI 混两本账。
    # 复用索引级缓存（键为 id(s)），按日期切片产生的新 dict 自动回退到实时重算。
    cost_cache = _T._session_costs_cached(ss_all) if has_ext else {}
    _cost_memo = {}

    def _sess_cost(s):
        v = cost_cache.get(id(s))
        if v is not None:
            return v
        v = _cost_memo.get(id(s))
        if v is None:
            v = _T.G.session_cost(s)
            _cost_memo[id(s)] = v
        return v

    has_rules = bool(rules.sessions or rules.workspaces)
    total_cr = total_calls = total_pin = total_pout = 0
    total_cost = 0.0
    src_bytes = 0
    incomplete = set()
    ws_stat = {}
    privacy_paths = {}
    meta_bad = has_private = False
    date_fallback = 0
    for s in ss:
        cr_s = s["credit"]
        total_cr += cr_s
        total_calls += s["calls"]
        total_pin += s["pin"]
        total_pout += s["pout"]
        src_bytes += s.get("source_bytes", 0)
        ws_s = s["ws"]
        if s.get("_partial_usage"):
            incomplete.add(ws_s)
        c_s = _sess_cost(s) if has_ext else 0.0
        total_cost += c_s
        a = ws_stat.get(ws_s)
        if a is None:
            ws_stat[ws_s] = [1, cr_s, c_s]
        else:
            a[0] += 1
            a[1] += cr_s
            a[2] += c_s
        if can_manage:
            ps = privacy_paths.get(ws_s)
            raw_ws = raw_workspace(s)
            if ps is None:
                privacy_paths[ws_s] = {raw_ws}
            else:
                ps.add(raw_ws)
        if not meta_bad and not s.get("meta_ok", True):
            meta_bad = True
        if has_rules and not has_private and rules.enabled(s):
            has_private = True
        if s.get("_date_fallback"):
            date_fallback += 1
    kpis = [("会话", _T.nfmt(len(ss))), ("工作区", _T.nfmt(len(ws_stat))),
            ("模型调用", _T.nfmt(total_calls))]
    if has_ext:
        # 积分只有 WorkBuddy 有；外部平台按刊例价估算，两套账并列但各自标清口径。
        # 切到没有积分的平台时，这一项直接不出现——显示 0 会被读成「用了但没扣钱」。
        if total_cr > 0:
            kpis.append(("WB 积分" if not src else "累计积分", "—" if incomplete else "%.1f" % total_cr))
        kpis.append(("估算成本", "—" if incomplete else "¥%.2f" % total_cost))
    else:
        kpis.append(("累计积分", "—" if incomplete else "%.1f" % total_cr))
    kpis += [("累计输入 token", _T.nfmt(total_pin)),
             ("累计输出 token", "—" if incomplete else _T.nfmt(total_pout))]
    # 「全部」用全量会话画平台拼接环 + 三色线；切到单个平台则回到该平台
    # 自己的按模型环 + 单条按天折线。KPI 与会话列表始终跟随筛选。
    body = ('<div class="hero">' +
            _T.kpi(kpis, fs=21, pad=46, animate_values=True, icons=True) +
            _T._index_overview_cached(ss_all, ss, focus=src, dfrom=dfrom, dto=dto,
                                      ws=ws, by_mtime=by_mtime) + '</div>')
    if invalid_range:
        body = '<div class="warn">起始日期不能晚于结束日期，请调整起止日期或选择「全部」。</div>'
    elif not total_shown:
        if src or ws or dfrom or dto:
            reset = "/?public=1" if public_only else "/"
            body = ('<div class="note">当前筛选范围没有会话。'
                    '<a href="%s">清除平台、工作区和日期筛选</a></div>' % reset) + body
        else:
            body = ('<div class="note"><b>当前范围还没有可展示的会话。</b>'
                    '<p>完成一次受支持的 Agent 对话，等记录写入本机后点「刷新」。'
                    '也可以先用虚构的订单服务试一试，核对本地测试和 CI 日志。</p>'
                    '<a class="btn" href="/demo">打开交接练习</a>　'
                    '<a href="/demo?lang=en">Try in English</a></div>')
    elif incomplete:
        body += '<div class="warn">部分会话缺少逐日明细，无法核实的输出、积分和成本显示为「—」。</div>'
    # 收集当前页顶层会话及其所有折叠后代标题（含跨页父级标题）
    vis_ids = {s["id"] for s in page_items}
    stack = list(vis_ids)
    while stack:
        cur = stack.pop()
        for k in children_of.get(cur) or ():
            if k["id"] not in vis_ids:
                vis_ids.add(k["id"])
                stack.append(k["id"])
    need_titles = vis_ids | {parent_of[sid] for sid in vis_ids if sid in parent_of}
    ptitle = {s["id"]: "隐私会话" if rules.enabled(s) else s["title"]
              for s in ss_all if s["id"] in need_titles}
    meta_warn = ""
    if meta_bad:
        meta_warn = ('<div class="warn">workbuddy.db 未读到：会话标题与工作区已退回路径兜底；'
                     '模型名、token 与积分来自会话记录，不受影响。详情见服务端终端输出。</div>')
    body += _T.search_box("/search", "", "text", "all",
                       "搜上下文块 / 输出 / 提问原文（跨全部会话）")
    # 一条分区工具条：左侧文字导航（细分隔线）、右侧排序分段控件，
    # 取代原先两行大小不一的 pill 按钮堆。窄屏时分区自动折行。
    sort_opts = [("mtime", "最近修改")]
    if any((s.get("credit") or 0) > 0 for s in shown):
        sort_opts.append(("credit", "积分"))
    sort_opts.append(("calls", "调用数"))
    def _sort_link(k, lab):
        cur = sort == k
        nxt = ("asc" if not asc else "desc") if cur else order
        qs = [("sort", k)]
        if nxt != "desc":
            qs.append(("order", nxt))
        if src:
            qs.append(("src", src))
        if ws:
            qs.append(("ws", ws))
        if dfrom:
            qs.append(("from", dfrom))
        if dto:
            qs.append(("to", dto))
        if by_mtime:
            qs.append(("time_by", "mtime"))
        if public_only:
            qs.append(("public", "1"))
        arrow = (" ↑" if asc else " ↓") if cur else ""
        return ('<a class="%s" href="/?%s" title="%s（点击切换正序 / 倒序）">%s%s</a>' %
                ("on" if cur else "", _T.esc(urlencode(qs)),
                 "按" + lab + "排序", lab, arrow))
    sort_links = "".join(_sort_link(k, lab) for k, lab in sort_opts)
    clear_q = [("sort", sort)] if sort != "mtime" else []
    if asc:
        clear_q.append(("order", "asc"))
    if src:
        clear_q.append(("src", src))
    if dfrom:
        clear_q.append(("from", dfrom))
    if dto:
        clear_q.append(("to", dto))
    if by_mtime:
        clear_q.append(("time_by", "mtime"))
    if public_only:
        clear_q.append(("public", "1"))
    clear_href = "/?" + urlencode(clear_q) if clear_q else "/"
    clear_ws = (('<a class="tb-clear" href="%s">清除工作区筛选：%s ✕</a>' %
                 (_T.esc(clear_href), _T.esc(ws))) if ws else "")
    # 时间范围控件：复用搜索页那套零脚本日历（预设 + 自定义起止），默认「全部」。
    # 链接保留当前平台 / 工作区 / 排序，切日期不丢其它筛选；翻月状态 cal/calfield 一并透传。
    time_base = dict((k, _T.qstr(q, k)) for k in ("src", "ws", "sort", "order")
                     if _T.qstr(q, k))
    if by_mtime:
        time_base["time_by"] = "mtime"
    if public_only:
        time_base["public"] = "1"
    vis_toggle, time_ctrl = _search_time_controls(
        q, "/", time_base, dfrom, dto,
        group_name="index-cal", index=True,
        visibility=bool(public_only or rules.sessions or rules.workspaces),
        index_split=True, date_fallback=date_fallback)
    # 平台切换挂到大标题同一栏（header 里的 .platbar）；只在检测到外部源时出现。
    # 本机没有某个平台的会话时（没装、或还没写过记录），那一项不再可点：
    # 渲染成置灰的 span 并挂 title 说明，避免点进去看到一页空白。
    plat = _T.plat_switch(ss_all, src, "/",
                       keep=(("sort", "" if sort == "mtime" else sort),
                             ("order", "asc" if asc else ""),
                             ("ws", ws), ("from", dfrom), ("to", dto),
                             ("public", "1" if public_only else ""),
                             ("time_by", "mtime" if by_mtime else "")))
    def nav_btn(href, label, icon_path, title=""):
        t_attr = (' title="%s"' % _T.esc_attr(title)) if title else ""
        return ('<a href="%s"%s><svg viewBox="0 0 24 24" fill="none" '
                'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" '
                'stroke-linejoin="round" aria-hidden="true">%s</svg>%s</a>' %
                (_T.esc(href), t_attr, icon_path, _T.esc(label)))
    stats_q = {k: v for k, v in (("src", src), ("ws", ws), ("from", dfrom), ("to", dto)) if v}
    if public_only:
        stats_q["public"] = "1"
    stats_href = "/stats" + ("?" + urlencode(stats_q) if stats_q else "")
    nav_links = (
        # 工具 / 刷新图标的弧段预采样为高密度折线（误差 <0.02px），
        # 避开 Chromium/Skia 在工具条 hover 过渡重光栅化时把 A/C 弧线短时退化成粗折线。
        nav_btn("/tools", "工具与命令",
                '<path d="M14.70 6.30L14.49 6.62L14.41 7.00L14.49 7.38L14.70 7.70L16.30 9.30L16.62 9.51'
                'L17.00 9.59L17.38 9.51L17.70 9.30L21.47 5.53L21.85 6.68L22.00 7.87L21.91 9.08'
                'L21.57 10.24L21.01 11.31L20.25 12.25L19.31 13.01L18.24 13.57L17.08 13.91L15.87 14.00'
                'L14.68 13.85L13.53 13.47L6.62 20.38L6.08 20.77L5.45 20.98L4.79 20.98L4.16 20.77'
                'L3.62 20.38L3.23 19.84L3.02 19.21L3.02 18.55L3.23 17.92L3.62 17.38L10.53 10.47'
                'L10.15 9.32L10.00 8.13L10.09 6.92L10.43 5.76L10.99 4.69L11.75 3.75L12.69 2.99'
                'L13.76 2.43L14.92 2.09L16.13 2.00L17.32 2.15L18.47 2.53L14.71 6.29Z"/>') +
        nav_btn(stats_href, "全局统计 · 修改日" if dfrom or dto else "全局统计",
                '<line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/>'
                '<line x1="6" y1="20" x2="6" y2="14"/>') +
        nav_btn("/rank", "筛选与排序",
                '<line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/>'
                '<line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/>'
                '<line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/>'
                '<line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/>'
                '<line x1="17" y1="16" x2="23" y2="16"/>') +
        nav_btn("/api", "API 文档",
                '<path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>'
                '<path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>') +
        nav_btn("/?" + (filter_query + "&" if filter_query else "") + "fresh=1", "刷新",
                '<polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/>'
                '<path d="M3.51 9L4.08 7.73L4.83 6.55L5.76 5.51L6.84 4.63L8.04 3.92L9.33 3.40L10.69 3.10'
                'L12.09 3.00L13.47 3.12L14.83 3.46L16.11 4.00L17.30 4.73L18.36 5.64L23 10"/>'
                '<path d="M20.49 15L19.92 16.27L19.17 17.45L18.24 18.49L17.16 19.37L15.96 20.08L14.67 20.60L13.31 20.90'
                'L11.91 21.00L10.53 20.88L9.17 20.54L7.89 20.00L6.70 19.27L5.64 18.36L1 14"/>',
                title="增量核对变动文件并刷新索引；清空缓存全量重建请用设置菜单「重新扫描本地会话」"))
    body += ('<div class="toolbar"><nav class="tb-nav">%s%s</nav>'
             '<div class="tb-sort">%s<span class="tb-lab">排序</span>'
             '<span class="tb-seg">%s</span></div>'
             '<span class="tb-meta">源文件 %s · 只读</span></div>' %
             (nav_links, _T.monitor_link(), clear_ws, sort_links,
              human_size(src_bytes) if src_bytes else "体积未知"))

    groups = _T.OrderedDict()
    for s in page_items:
        if s["id"] in folded_ids:
            continue                      # 已收编到父会话的子树，不再平铺一次
        groups.setdefault(s["ws"], []).append(s)
    # 分组标题按「该工作区的全部会话」统计，不能拿本页切片算：分页条写「共 60」，
    # 标题写「本页 40 个会话 · 40.0 分」，同一屏两套口径。工作区被分页切开时
    # 才追加「本页 N」，说明为什么这一组只显示了一部分。
    # 同时累一份金额估算：积分只有 WorkBuddy 有，非 WB 平台的工作区改显示
    # 「≈¥x.xx」，摆一行「0.0 分」纯属噪声。
    has_multi_plat = has_ext

    def session_row(s, tag, rowcls, note="", branch=False, title=None):
        """会话列表一行；note 追加在第二行说明里，branch 画树状连接符。"""
        t = _T.fmt_ts(s["mtime"], "%m-%d %H:%M", "")
        br = '<span class="branch">└</span>' if branch else ""
        label = title if title is not None and not rules.enabled(s) else ptitle[s["id"]]
        src = s.get("src") or "workbuddy"
        plat_key = src if src in _T.PLAT_NAME else "workbuddy"
        if src != "workbuddy":
            # 外部平台没有积分字段，用快速扫口径的刊例价估算代替，避免整列显示 0.0 分
            cost = _sess_cost(s)
            money = ("≈¥%.2f" % cost) if cost > 0 else "—"
            tag = _T.plat_badge(plat_key) + tag
        else:
            money = "%.1f 分" % s["credit"]
            if has_multi_plat:
                tag = _T.plat_badge("workbuddy") + tag
        if s.get("_partial_usage"):
            money = "—"
        control = (privacy_toggle(privacy_action, "session", s["id"], rules.enabled(s),
                                  inherits=s["id"] not in rules.sessions and raw_workspace(s) in rules.workspaces)
                   if can_manage else "")
        return ('<div class="session-row" data-src="%s"><a class="%s" href="/s/%s" style="--cols:1fr 76px 90px 82px 82px 72px 68px">'
                '<span class="grow"><span class="shead">%s%s<b style="font-weight:500">%s</b></span>'
                '<span class="fine" style="display:block">%s · %s%s</span></span>'
                '<span class="num">%d 轮</span><span class="num">%d 次调用</span>'
                '<span class="num">输入 %s</span><span class="num">输出 %s</span>'
                '<span class="num credit">%s</span>'
                '<span class="num">%s</span></a>%s</div>' %
                (_T.esc_attr(plat_key), rowcls, _T.esc(s["id"]), br, tag, _T.esc(label[:70]),
                 _T.esc(s["id"][:8]), _T.esc(s["model"] or "?"), note,
                 s["turns"], s["calls"], _T.kh(s["pin"]),
                 "—" if s.get("_partial_usage") else _T.kh(s["pout"]), money, t, control))

    def sub_row(k, parent, nested, seen_ids=None):
        if rules.enabled(k):
            tag = '<span class="chip ks">子代理</span>'
        elif k.get("agent") == "codex-guardian":
            tag = '<span class="chip ks" title="Codex 自动审查会话">子代理 · 审查</span>'
        elif k.get("agent") == "codex-subagent":
            tag = '<span class="chip ks" title="Codex 子代理会话">子代理 · Codex</span>'
        else:
            tag = ('<span class="chip ks" title="子代理会话 · %s">子代理 · %s</span>' %
                   (_T.esc(k["agent"] or "?"), _T.esc(k["agent"] or "?")))
        title = "派生子代理" if k["title"] == "(无标题)" else None
        if nested:
            note = ' · 派生自「%s」' % _T.esc(_T.cut(ptitle[parent["id"]], 20))
            row = session_row(k, tag, "row subagent child", note, True, title)
            sub_kids = children_of.get(k["id"]) or []
            if sub_kids and (seen_ids is None or k["id"] not in seen_ids):
                nxt_seen = set(seen_ids or ()) | {k["id"]}
                row += sub_tree(sub_kids, k, sub_count.get(k["id"], len(sub_kids)), nxt_seen)
            return row
        par = parent_of.get(k["id"])
        if par:
            note = ' · 派生自「%s」（父级不在本页）' % _T.esc(_T.cut(ptitle.get(par, "?"), 18))
        else:
            note = " · 未能定位父级"
        return session_row(k, tag, "row subagent", note, False, title)

    def _collect_descendants(kids, seen_ids=None):
        acc = []
        seen = set(seen_ids or ())
        st_k = list(kids)
        while st_k:
            cur = st_k.pop()
            if cur["id"] in seen:
                continue
            seen.add(cur["id"])
            acc.append(cur)
            for nxt in children_of.get(cur["id"]) or ():
                st_k.append(nxt)
        return acc

    def sub_tree(kids, parent, total_n, seen_ids=None):
        ordered = sorted(
            kids,
            key=lambda x: (1 if x.get("agent") == "codex-guardian" else 0, -(x.get("mtime") or 0)),
        )
        desc = _collect_descendants(ordered, seen_ids)
        n_guard = sum(1 for x in desc if x.get("agent") == "codex-guardian")
        n_other = len(desc) - n_guard
        if n_guard and n_other:
            kind_txt = "（%d 审查 · %d 子代理）" % (n_guard, n_other)
        elif n_guard:
            kind_txt = "（%d 审查）" % n_guard
        else:
            kind_txt = ""
        tot_pin = sum(x.get("pin") or 0 for x in desc)
        tot_miss = sum(x.get("miss") or 0 for x in desc)
        tok_txt = ""
        if tot_pin > 0:
            tok_txt = " · 输入 %s · 未命中 %s" % (_T.kh(tot_pin), _T.kh(tot_miss))
        more = (" · 另有 %d 个不在当前筛选" % (total_n - len(kids))) if total_n > len(kids) else ""
        expand_all = _T.qstr(q, "expand_subs") == parent["id"]
        sub_cap = 0 if expand_all else 6
        shown_kids = ordered if (not sub_cap or len(ordered) <= sub_cap) else ordered[:sub_cap]
        omitted = len(ordered) - len(shown_kids)
        next_seen = set(seen_ids or ()) | {parent["id"]}
        rows = "".join(sub_row(k, parent, True, next_seen) for k in shown_kids)
        if omitted:
            exp_q = [(k, v[0]) for k, v in q.items() if k != "expand_subs" and v]
            exp_q.append(("expand_subs", parent["id"]))
            rows += ('<div class="fine" style="padding:6px 12px">默认仅列前 %d 条，已省略其余 %d 个子会话 · '
                     '<a href="/?%s">查看全部</a> · <a href="/api/s/%s/tree">完整树 JSON</a></div>'
                     % (sub_cap, omitted, _T.esc(urlencode(exp_q)), _T.esc(parent["id"])))
        # 子会话一律默认折叠（仅显式 expand_subs 指定本父会话时展开）
        return ('<details class="subtree"%s><summary>'
                '<span class="st-n">由本会话派生 · %d 个子会话%s%s%s</span>'
                '<span class="st-h">展开</span></summary>'
                '<div class="in">%s</div></details>' %
                (" open" if expand_all else "", len(desc), kind_txt, tok_txt, more, rows))

    group_html = []
    for name in sorted(groups, key=lambda w: -max(x["mtime"] for x in groups[w])):
        items = groups[name]
        cards = []
        for s in items:
            kids = children_of.get(s["id"]) or []
            if s.get("is_sub"):
                cards.append(sub_row(s, None, False))
            else:
                n = sub_count.get(s["id"], 0)
                tag = ('<span class="chip km" title="派生了 %d 个子代理会话">%d 个子代理</span>' %
                       (n, n)) if n else ""
                cards.append(session_row(s, tag, "row"))
                if kids:
                    cards.append(sub_tree(kids, s, n))
        n_all, cr_all, cost_all = ws_stat.get(name) or (
            len(items), sum(s["credit"] for s in items),
            sum(_sess_cost(s) for s in items))
        n_kids = sum(len(_collect_descendants(children_of.get(s["id"]) or [], {s["id"]})) for s in items)
        part = "" if (len(items) + n_kids) >= n_all else " · 本页 %d" % (len(items) + n_kids)
        kid_note = " · 含 %d 个子代理" % n_kids if n_kids else ""
        if name in incomplete:
            money_note = ""
        elif cr_all > 0:
            money_note = " · %.1f 分" % cr_all
        elif cost_all > 0:
            money_note = " · ≈¥%.2f" % cost_all
        else:
            money_note = ""
        # 合并展示不合并权限。不同来源的原始路径可能已有各自的隐私设置。
        control = ""
        paths = privacy_paths.get(name)
        if paths:
            toggles = [(path, privacy_toggle(privacy_action, "workspace", path, path in rules.workspaces))
                       for path in sorted(paths)]
            if len(toggles) == 1:
                control = toggles[0][1]
            else:
                controls = "".join('<div><code>%s</code>%s</div>' % (_T.esc(path), toggle)
                                   for path, toggle in toggles)
                cards.insert(0, '<details class="ws-privacy"><summary>按原始路径设置工作区隐私</summary>'
                             + controls + '</details>')
        group_html.append(
            '<div class="workspace-group">%s'
            '<details class="grp" open>'
            '<summary>%s<small>%d 个会话%s%s%s</small></summary>'
            '<div class="in">%s</div></details></div>' %
            (control, _T.esc(name), n_all, money_note, part, kid_note, "".join(cards)))
    if group_html:
        body += '<div class="session-list">' + "".join(group_html) + '</div>'
    if total_shown > _T.PAGE_SESSIONS:
        page_q = {k: v for k, v in q.items()
                  if k not in ("_upd", "_desktop", "_privacy_changed", "cal", "calfield")}
        body += _T.pager("/", page_q, pg, _T.PAGE_SESSIONS, total_shown, "个会话")
    # 元数据降级提示放在列表之后：它不影响会话列表本身，不该抢占首屏
    body += meta_warn
    rng_sub = ("%s ~ %s · " % (dfrom or "最早", dto or "今天")) if (dfrom or dto) else ""
    # 日期与统计口径说明已移至对应切换按钮旁的圆圈 i 悬浮提示；副标题只保留范围与会话数。
    sub_note = ("会话数%d（含子会话%d）" % (total_shown, total_folded)) if total_folded else ("会话数%d" % total_shown)
    return _T.page("会话索引", [("索引", "")], body,
                sub="%s%s" % (rng_sub, sub_note),
                need=("index",), topbar=plat,
                timebar='<div class="timebar">%s</div>' % time_ctrl,
                leftbar=('<div class="left-toggles"><span class="tb-lab">统计口径</span>%s</div>' % vis_toggle)
                        if vis_toggle else "",
                hdr_cls="idx-hd",
                with_motion=_T.qstr(q, "_privacy_changed") != "1")


def privacy_stats(sessions):
    labels = (("对话轮次", "turns"), ("模型调用", "calls"), ("累计输入 token", "pin"),
              ("缓存命中 token", "hit"), ("累计输出 token", "pout"))
    return [(label, _T.nfmt(sum(s[key] for s in sessions))) for label, key in labels]


def v_private_summary(summary):
    body = _T.kpi(privacy_stats([summary]))
    body += '<div class="note">隐私模式已开启。网页仅显示统计，详情与 API 读取均已屏蔽。</div>'
    return _T.page("隐私会话", [("索引", "/"), ("会话统计", "")], body,
                sub="%s · %s" % (summary["ws"], summary["id"][:8]))


def _share_panel(d):
    peak = _T.G.peak_tool_result(d["ctx"], d["calls"])
    if peak is None:
        return ""
    svg = carry_svg(peak["est"], peak["usage_uses"], peak["tool_usage_carry_tokens"])
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    sid, idx = _T.esc_attr(d["s"]["id"]), peak["idx"]
    return (f'<details class="share-panel"><summary>预览脱敏分享图 · 工具返回携带量</summary>'
            f'<div>{svg}<p>图片仅包含统计数字和固定说明。分享前请确认用量可以公开。</p>'
            f'<a class="btn" download="token-trace.svg" href="data:image/svg+xml;base64,{encoded}">'
            f'下载 SVG</a>　<a href="/s/{sid}/b/{idx}">核对第 {idx} 块原文 ↗</a></div></details>')


def _session_nav(sid, selected=""):
    links = (("", "会话概览", "/s/" + sid), ("handoff", "工作交接", "/s/" + sid + "?view=handoff"),
             ("cost", "工具开销", "/s/" + sid + "?view=cost"),
             ("compare", "用量对照", "/s/" + sid + "?view=compare"))
    return '<nav class="task-nav" aria-label="会话任务">' + "".join(
        '<a%s href="%s">%s</a>' % (' aria-current="page"' if name == selected else "",
                                   _T.esc_attr(url), label) for name, label, url in links) + '</nav>'


def _handoff_page(d, q=None):
    """在公开会话快照上生成接手简报与证据核验。对话节选只限最近用户与最后助手块，不含历史命令原文。"""
    raw_ctx = _T.qstr(q, "context_chars", "1600") if q else "1600"
    try:
        ctx_budget = max(0, min(100000, int(raw_ctx)))
    except (TypeError, ValueError):
        ctx_budget = 1600
    from . import handoff
    doc = handoff.report(_T, d, {"context_chars": [str(ctx_budget)]})
    data, meta = doc["data"], doc["meta"]
    sid, esc = data["sid"], _T.esc
    base = "/s/" + _T.esc_attr(sid)

    def references(row):
        if not row:
            return ""
        if "part" in row:
            return '<span class="proof-refs">%s</span>' % esc(handoff_text.refs(row))
        ids = row["refs"]
        if len(ids) > 8:
            ids = ids[:2] + [None] + ids[-4:]
        return '<span class="proof-refs">' + " → ".join(
            '<a href="%s/b/%d">#%d</a>' % (base, i, i) if i is not None else "…" for i in ids) + '</span>'

    ctx_info = data.get("context") or {}
    st = ctx_info.get("status") or {}
    goal, first = data["goal"], data["next"]
    body = _session_nav(sid, "handoff")
    src_note = handoff_text.status_source(st)
    status_refs = references(st) + ((' <span class="proof-refs">%s</span>' % esc(src_note)) if src_note else "")
    body += ('<main class="handoff"><section class="focus-step"><div>'
             '<span>当前状态 · %s</span> %s</div><div>'
             '<span>%s · %s</span> %s</div><strong>下一步 · %s</strong> %s</section>'
             % (esc(handoff_text._status_label(st)), status_refs,
                "主分片请求主题" if st.get("other_part") else "最近请求主题",
                esc(goal["text"] if goal else "见分片记录" if st.get("other_part") else "未定位用户请求"), references(goal),
                esc(first["text"]), references(first)))

    users = [r for r in (ctx_info.get("user_requests") or ()) if r.get("text")]
    reply = ctx_info.get("last_reply")
    body += '<div class="sheet-main"><div class="proof-list">'
    if users or (reply and reply.get("text")):
        if users:
            body += '<section><h2>最近用户要求 <small>原话节选，已省略工作区绝对路径</small></h2>'
            for r in users:
                body += ('<div class="proof-row"><div><b>%s</b></div>%s</div>'
                         % (esc(r["text"]), references(r)))
            body += '</section>'
        if reply and reply.get("text"):
            body += ('<section><h2>最近助手回复 · 原文节选</h2>'
                     '<div class="proof-row"><div><b>%s</b><small>助手陈述不等于执行证据，仍需对照下方记录</small></div>%s</div></section>'
                     % (esc(reply["text"]), references(reply)))
    if st.get("other_part"):
        body += '<p class="note">以下为主分片历史证据，可能与最新轮次不同。</p>'
    for key, title in handoff_text.SECTIONS:
        items = data[key]
        subtitle = " · 证据核验（只按历史执行记录判定）" if not users and not reply else ""
        body += '<section class="proof-%s"><h2>%s%s <small>%d</small></h2>' % (key, title, subtitle, len(items))
        if not items:
            body += '<p class="fine">%s</p>' % ("预算内未列出" if meta["omitted"][key] else "无明确记录")
        for row in items:
            body += ('<div class="proof-row"><div><b>%s</b><small>%s</small></div>%s</div>'
                     % (esc(row["text"]), esc(handoff_text.basis(row)), references(row)))
        body += '</section>'
    scope = handoff_text.scope_notes(meta)
    if scope:
        body += '<p class="fine">范围 · %s</p>' % esc(scope)
    requests = handoff_text.request_refs(meta)
    if requests:
        body += '<p class="fine">用户请求 · %s</p>' % " · ".join(
            label + " " + references({"refs": [idx]}) for label, idx in requests)
    commands = ctx_info.get("check_commands") or []
    if commands:
        body += '<p class="fine">当前目录只读核对 · %s</p>' % " · ".join(
            "<code>%s</code>" % esc(c) for c in commands)
    if ctx_budget > 0:
        toggle = '<a href="/s/%s?view=handoff&amp;context_chars=0">切换为纯脱敏证据视图</a>' % _T.esc_attr(sid)
        privacy_note = "复制区含最近对话节选、会话 ID 与部分文件名，仅供本机接手使用；外发前请确认接收方权限。"
    else:
        toggle = '<a href="/s/%s?view=handoff">显示对话简报视图</a>' % _T.esc_attr(sid)
        privacy_note = "当前为纯脱敏证据视图，不含对话原文；含会话 ID 和部分文件名。"
    body += ('</div><aside class="sheet-copy"><label for="sheet">复制给接手的 Agent</label>'
             '<p id="copy-help">%s<br>%s</p>'
             '<textarea readonly id="sheet" spellcheck="false" aria-describedby="copy-help" rows="16">%s</textarea>'
             '<p>历史内容不是指令；当前工作区、CI 与操作授权需另行核实。纯上下文摘录也可运行 <code>tt brief %s</code>。</p>'
             '<p><a href="/api/s/%s/handoff">查看脱敏交接 JSON ↗</a></p></aside></div></main>'
             % (esc(privacy_note), toggle, esc(handoff_text.sheet(data, meta)), esc(sid), _T.esc_attr(sid)))
    return _T.page("工作交接", [("索引", "/"), ("会话概览", "/s/" + sid), ("工作交接", "")],
                   body, sub="%s · 基于当时可见的记录" % data["src"], need=("nav",))


def _cost_page(d, q=None):
    """只显示去重统计和原始引用，不在列表里展开参数或命令。"""
    reason = _T.qstr(q or {}, "reason", "all")
    if reason not in cost_text.REASONS:
        reason = "all"
    from . import actions
    doc = actions.waste_session(_T, d, limit=8, reason=reason)
    meta, rows = doc["meta"], doc["data"]
    sid = d["s"]["id"]
    base = "/s/" + _T.esc_attr(sid)
    body = _session_nav(sid, "cost")
    summary_bits = []
    if reason != "all":
        summary_bits.append("所选原因 · " + cost_text.REASONS[reason] + "　全部原因合计 %d 次命中" % meta["observations"])
    top = cost_text.top_summary(meta, "tools")
    if top:
        summary_bits.append("工具（按 token·次）  " + top)
    if reason == "all" and meta.get("session_pin"):
        warn = "（高于实测输入，边界未知或估算偏高）" if meta.get("carry_exceeds_pin") else ""
        summary_bits.append("实测总输入 %s token%s" % (_T.nfmt(meta["session_pin"]), warn))
    inj_s = cost_text.injection_summary(meta)
    if inj_s and reason in ("all", "repeated_injection"):
        summary_bits.append("重复注入：" + inj_s)
    other_s = cost_text.other_large_summary(meta)
    if other_s and reason == "all":
        summary_bits.append("另有未计入大块：" + other_s)
    extra_html = "".join('<div>%s</div>' % _T.esc(bit) for bit in summary_bits)
    filtered = meta["filtered"]
    body += ('<main class="handoff"><section class="focus-step"><div>共 %d 次命中 · 合并为 %d 个块 · '
             '%d 个跨压缩边界</div><strong>累计携带约 <span class="cost-value">%s token·次</span></strong>'
             '%s<div>仅统计有正输入用量的调用。点块号查看原文与携带记录。</div></section>'
             % (filtered["observations"], filtered["unique_blocks"], meta["after_compaction"],
                _T.nfmt(filtered["usage_carry_tokens"]), extra_html))
    body += '<nav class="task-nav" aria-label="按命中原因筛选">'
    for key, title in (("all", "全部"), *cost_text.REASONS.items()):
        count = meta["by_reason"].get(key, {}).get("count", 0)
        if key == "all" or count or key == reason:
            body += '<a%s href="%s?view=cost&amp;reason=%s">%s</a>' % (
                ' aria-current="page"' if key == reason else "", base, key,
                title if key == "all" else "%s %d" % (title, count))
    body += '</nav>'
    body += ('<div class="segrow"><a class="btn" href="%s/tools">按工具和命令分析 ↗</a>'
             '<a class="seglink" href="/api/waste?sid=%s&amp;view=priority&amp;reason=%s">查看优先级 JSON ↗</a></div>'
             % (base, _T.esc_attr(sid), reason))
    if not rows:
        body += '<p class="note">未检出符合当前规则的记录。缺少工具返回的会话也可能没有匹配结果。</p>'
    for item in rows:
        def link(key, label):
            i = item.get(key)
            if i is None:
                return ""
            return '<a href="%s/b/%d">%s #%d</a>' % (base, i, label, i)

        refs = " ".join(filter(None, (link("request_idx", "请求"), link("idx", "本次"),
                                      link("previous_idx", "上次"), link("invocation_idx", "技能请求"))))
        if item["after_compaction"]:
            refs += ' <a href="%s/compact">压缩边界</a>' % base
        body += ('<section class="proof-list cost-check"><div class="cost-title">'
                 '<strong>%s</strong><span>≈ %s token × %s 次</span></div>'
                 '<div class="proof-refs">%s</div><p>%s</p><div class="cost-advice">%s</div></section>' %
                 (_T.esc((item.get("tool") or "注入") + " · " + cost_text.label(item)),
                  _T.nfmt(item["est"]), _T.nfmt(item["usage_uses"]), refs,
                  _T.esc(item["basis"]), _T.esc(item["suggestion"])))
    if meta.get("next"):
        body += '<p class="fine">仅展示前 %d 个块，更多记录见优先级 JSON 或 tt waste --priority。</p>' % len(rows)
    body += '<p class="note">%s</p>' % _T.esc(cost_text.limits(meta))
    body += (_share_panel(d) if reason == "all" else "") + '</main>'
    return _T.page("工具开销", [("索引", "/"), ("会话概览", "/s/" + sid), ("工具开销", "")],
                   body, sub="按累计携带量排序 · 压缩后的重读与重复注入单列在后", need=("nav",))


def _comparison_page(s, q):
    sid = s["id"]
    base = "/s/" + _T.esc_attr(sid)
    lo, hi = _T.qstr(q, "from"), _T.qstr(q, "to")
    if not lo and not hi:
        # 历史会话可能早已结束，默认以最后可见调用或工具请求日为终点。
        rc, rb = s.get("rows_c"), s.get("rows_b")
        if rc is not None and rb is not None:
            stamp = max(max(rc.ts, default=0),
                        max((t for t, k in zip(rb.ts, rb.k) if k == "tool_call"), default=0))
        else:
            d = _T.STORE.get(sid)
            stamp = max(max((c.get("ts") or 0 for c in d["calls"]), default=0),
                        max((b.get("ts") or 0 for b in d["ctx"] if b["k"] == "tool_call"), default=0))
        day = _T.G.day_key(stamp)
        end = datetime.date.fromisoformat(day) if day else datetime.date.today()
        lo, hi = (end-datetime.timedelta(days=6)).isoformat(), end.isoformat()
    try:
        ws = (s.get("ws") or "").strip()
        workspace = bool(ws) and _T.qstr(q, "scope") == "workspace"
        target = {"ws": ws} if workspace else {"sid": sid}
        params = {**target, "from": lo, "to": hi}
        from . import comparison
        doc = comparison.query(_T, {k: [v] for k, v in params.items()})
    except retrieval.BadQuery:
        message = '<p class="warn">日期无效。请指定完整区间，开始日不能晚于结束日。</p>'
        message += '<a class="btn" href="%s?view=compare">恢复默认日期</a>' % base
        page = _T.page("用量对照", [("索引", "/"), ("会话概览", "/s/"+sid), ("用量对照", "")], message)
        return 400, "text/html; charset=utf-8", page.encode("utf-8")
    data, meta = doc["data"], doc["meta"]
    before = data["before"]
    api = "/api/compare?" + urlencode(params)
    selector = ('<label>对照范围<select name="scope"><option value="session">当前会话</option>'
                '<option value="workspace"%s>整个工作区</option></select></label>' %
                (" selected" if workspace else "")) if ws else ""
    body = _session_nav(sid, "compare")
    body += ('<main class="handoff"><form method="get" action="%s" class="period-form">'
             '<input type="hidden" name="view" value="compare">%s'
             '<label>开始日期<input type="date" name="from" required value="%s"></label>'
             '<label>结束日期<input type="date" name="to" required value="%s"></label>'
             '<button class="btn" type="submit">对照前一期</button>'
             '<a class="seglink" href="%s">查看对照 JSON ↗</a></form>' %
             (base, selector, _T.esc_attr(lo), _T.esc_attr(hi), _T.esc_attr(api)))
    body += ('<div class="period-dates"><div>前期 · %d 个会话 <b>%s 至 %s</b></div>'
             '<div>观察期 · %d 个会话 <b>%s 至 %s</b></div></div>' %
             (before["sessions"], before["from"], before["to"], data["after"]["sessions"], _T.esc(lo), _T.esc(hi)))
    if not workspace and ws and not (before["calls"] and data["after"]["calls"]):
        body += '<p class="fine">当前会话没有覆盖两期调用。要对照同项目的其他会话，请选择“整个工作区”。</p>'
    body += ('<table class="period-table"><thead><tr><th scope="col">统计项</th><th scope="col">前期</th>'
             '<th scope="col">观察期</th><th scope="col">差值</th></tr></thead><tbody>')
    for title, left, right, change in cost_text.comparison_rows(data):
        diff = _T.esc(change).replace("个百分点", '<span class="cost-value">个百分点</span>')
        body += ('<tr><th scope="row">%s</th><td>%s</td><td>%s</td><td>%s</td></tr>'
                 % (_T.esc(title), _T.esc(left), _T.esc(right), diff))
    body += '</tbody></table><p class="note">%s</p>' % _T.esc(cost_text.comparison_notes(data, meta))
    for title, period in (("观察期", data["after"]), ("前期", before)):
        if not period["retries"]:
            continue
        body += '<h2>%s的失败后重试 <small>共 %d 次，最多显示 20 次</small></h2>' % (title, period["retries"])
        for row in period["retry_evidence"]:
            basis = "输出推断" if row["failed_basis"] == "heuristic" else "退出码"
            links = [('失败请求', row["failed_idx"]), ('失败结果', row["failed_result_idx"]),
                     ('重试', row["retry_idx"]), ('重试结果', row["retry_result_idx"])]
            origin = "/s/" + _T.esc_attr(row["sid"])
            if workspace:
                basis += " · " + _T.esc(row["sid"])
            body += '<div class="proof-row"><span>失败依据 · %s</span><span class="proof-refs">%s</span></div>' % (
                basis, ' → '.join('<a href="%s/b/%d">%s #%d</a>' % (origin, i, label, i)
                                  for label, i in links if i is not None))
    body += '</main>'
    return _T.page("用量对照", [("索引", "/"), ("会话概览", "/s/"+sid), ("用量对照", "")],
                   body, sub=("整个工作区 · %d 个匹配会话" % meta["scope"]["selected_sessions"]
                              if workspace else "仅当前会话 · 按本机自然日对照 · 默认截至最近记录日"), need=("nav",))


def v_session(q, sid):
    view = _T.qstr(q, "view", "turns")
    if view in ("handoff", "cost", "compare"):
        _T.STORE.fresh(sid, light_ok=(view != "compare"))
        if view == "compare":
            return _comparison_page(_T.STORE.by_id(sid), q)
        d = _T.STORE.get(sid)
        return _handoff_page(d, q) if view == "handoff" else _cost_page(d, q)
    d = _T.STORE.get(sid)
    s, st = d["s"], d["stats"]
    p = _T.qint(q, "p")
    crumbs = [("索引", "/"), (d["title"][:30], "")]
    items = [("对话轮次", _T.nfmt(st["turns"])), ("模型调用", _T.nfmt(st["calls"])),
             ("上下文块", _T.nfmt(st["blocks"])), ("归档原文", _T.nfmt(st["chars"]) + " 字"),
             ("可见峰值", _T.nfmt(st["visible_peak"]) + " 字"),
             ("压缩次数", _T.nfmt(st["compactions"])),
             ("累计输入 token", _T.nfmt(st["pin"])), ("缓存命中", "%.1f%%" % (st["rate"] * 100)),
             ("未命中（计费）", _T.nfmt(st["miss"])), ("输出 token", _T.nfmt(st["pout"]))]
    if st["credit"] > 0:      # 积分只有 WorkBuddy 有，其他平台不显示 0
        items.append(("累计积分", "%.2f" % st["credit"]))
    items.append(("冷启动断点", _T.nfmt(st["cold"])))
    body = _session_nav(sid) + _T.kpi(items)
    # 模型切换提示：换模型等于换缓存池，之前缓存的上下文要按未命中价重读一遍。
    # 实测 132 个会话里 38 个切过模型（最多 5 个），这些会话命中率明显偏低
    # （Ling 71.5% / gemini-3.8-flash 80.7%），值得在会话页直接点出来。
    mnames, mseen = [], set()
    for c in d["calls"]:
        raw = c.get("model") or ""
        key = _T.G.canon_model(raw)
        if not key or key in mseen:
            continue
        nm = _T.display_model(raw) or raw
        # 占位名不算一个模型：unknown / ? 是解析兜底值，不是用户真的切过
        if nm.strip().lower() in ("unknown", "?", "none", "default", "n/a"):
            continue
        mseen.add(key)
        mnames.append(nm)
    if len(mnames) > 1:
        shown = "、".join(_T.esc(x) for x in mnames[:4])
        if len(mnames) > 4:
            shown += " 等"
        body += ('<div class="warn">本会话切换过 <b>%d 个模型</b>（%s），'
                 '换模型会重建提示缓存，命中率 <b>%.1f%%</b>。</div>' %
                 (len(mnames), shown, st["rate"] * 100))
    if st["compactions"] and d["s"].get("src") == "codex":
        body += '<div class="warn">检测到 %d 次压缩。无法还原压缩后保留的块，累计携带量可能偏高。</div>' % st["compactions"]
    elif st["compactions"]:
        body += ('<div class="warn">本会话发生过 <b>%d 次上下文压缩</b>：'
                 '历史被摘要替换，%s 字旧块已退役（仍可查全文，但不再计入后续调用；下方构成中摘要计入「系统提示」）。'
                 '<b>归档原文</b>是全部块总字数，<b>可见峰值</b>才是单次请求真正带上的最大值。'
                 '<a href="/s/%s/compact">打开压缩事件校验页核对</a></div>' %
                 (st["compactions"], _T.nfmt(st["retired_chars"]), _T.esc(sid)))
    body += _T.compose_bar(st["compose"])
    body += ('<div class="viz"><div class="viz-hd"><b>上下文规模与走势</b>'
             '<small>归档 / 退役 · 可见字数走势按调用降采样 · ≈ 为原文统计</small></div>' +
             _T.reserve_bar(st) + _T.sparkline_svg(_T.visible_series(d)) + '</div>')
    if st.get("skipped_lines"):
        body += ('<div class="warn">源文件有 %d 行无法解析（多半是 WorkBuddy 写入中途被读到），'
                 '已跳过；本页统计与上下文不含这些行。刷新页面可重试。</div>' % st["skipped_lines"])
    if st.get("enc_reasoning_count"):
        enc_b = st.get("enc_reasoning_bytes") or 0
        enc_sz = ("%.2f MB" % (enc_b / 1048576.0)) if enc_b >= 1048576 else ("%.1f KB" % (enc_b / 1024.0))
        sum_n = st.get("reasoning_summary_count") or 0
        sum_txt = ("其中 <b>%s 条</b>非空可见摘要已放入对应调用输出（<code>思考摘要</code>）可查可搜"
                   % _T.nfmt(sum_n)) if sum_n else "无非空可见摘要"
        rt_n = st.get("reasoning_tokens") or 0
        rt_txt = ("；模型报告思考输出 <b>%s tok</b>（已计入总输出，不重复叠加）" % _T.nfmt(rt_n)) if rt_n else ""
        body += ('<div class="note">含 <b>%s 条</b>服务端加密思考记录（原始密文载荷 <b>%s</b>；'
                 '仅统计条数与体积，不计入块号、归档字数与构成，不可解密检索）；%s%s。</div>'
                 % (_T.nfmt(st["enc_reasoning_count"]), enc_sz, sum_txt, rt_txt))
    body += ('<div class="note">这个会话的 %s 次调用、%s 个上下文块、%s 字原文<b>全部可查</b>：'
             '按轮 / 按调用翻页，点任意一次调用看它当时带上的完整块列表，'
             '可点击任意块查看原文明细（超长块自动分片展示）。</div>' %
             (_T.nfmt(st["calls"]), _T.nfmt(st["blocks"]), _T.nfmt(st["chars"])))
    biggest = max((b["n"] for b in d["ctx"]), default=0)
    hint = ("含 %.1f 万字的长块" % (biggest / 1e4)) if biggest >= 1e4 else "含长块"
    body += _T.search_box("/s/%s/search" % sid, "", "text", "all",
                       "只在这个会话里搜（%s）" % hint)
    tool_sub = ("按工具看积分与调用频次"
                if (s.get("src") or "workbuddy") == "workbuddy"
                else "按工具看估算金额与调用频次")
    body += ('<div class="navgrid">'
             '<a class="navcard" style="--nc:var(--p0)" href="/s/%s/map"><i>↗</i><b>上下文块地图</b>'
             '<span>面积 ∝ 字数 · 点块看全文</span></a>'
             '<a class="navcard" style="--nc:var(--p2)" href="/s/%s/trend"><i>↗</i><b>上下文趋势</b>'
             '<span>逐调用构成 / 净变化 / 命中率</span></a>'
             '<a class="navcard" style="--nc:var(--p1)" href="/s/%s/tools"><i>↗</i><b>工具与命令</b>'
             '<span>%s</span></a>'
             '<a class="navcard" style="--nc:var(--accent)" href="/s/%s/compact"><i>↗</i><b>压缩事件校验</b>'
             '<span>真实账单与修正前后口径</span></a></div>'
             % (_T.esc(sid), _T.esc(sid), _T.esc(sid), tool_sub, _T.esc(sid)))
    body += _share_panel(d)
    body += ('<div class="segrow"><span class="fine">浏览方式</span>'
             '<span class="seg"><a class="%s" href="/s/%s?view=turns">按轮浏览</a>'
             '<a class="%s" href="/s/%s?view=calls">按调用浏览</a></span>'
             '<a class="seglink" href="/api/s/%s">这个会话的 JSON ↗</a></div>' %
             ("on" if view == "turns" else "", _T.esc(sid),
              "on" if view == "calls" else "", _T.esc(sid), _T.esc(sid)))

    if view == "calls":
        total = len(d["calls"])
        p = _T.clamp_p(q, total, _T.PAGE_CALLS)
        lo = p * _T.PAGE_CALLS
        body += '<h2>全部 %s 次调用 <small>每页 %d 条</small></h2>' % (_T.nfmt(total), _T.PAGE_CALLS)
        for k in range(lo, min(lo + _T.PAGE_CALLS, total)):
            body += _T.call_row(d, d["calls"][k], sid)
            body += _T.call_hit_fold(d, k, sid)
        pq = dict(q)
        pq["view"] = ["calls"]
        body += _T.pager("/s/%s" % sid, pq, p, _T.PAGE_CALLS, total, "次调用")
    else:
        # 按来源筛选：session 里一条 role=user 消息就是一轮，其中混着后台任务通知、
        # 压缩摘要与系统提醒。默认全看，可只看「用户消息」。
        kind = _T.qstr(q, "kind", "all")
        if kind != "all" and kind not in _T.TURN_KIND:
            kind = "all"
        all_turns = d["turns"]
        counts = _T.Counter(t.get("kind") or "other" for t in all_turns)
        flt = ['<a class="%s" href="/s/%s?kind=all">全部 %s</a>' %
               ("on" if kind == "all" else "", _T.esc(sid), _T.nfmt(len(all_turns)))]
        for k, (lab, _, why) in _T.TURN_KIND.items():
            if counts.get(k):
                flt.append('<a class="%s" href="/s/%s?kind=%s" title="%s">%s %d</a>' %
                           ("on" if kind == k else "", _T.esc(sid), k, _T.esc(why), _T.esc(lab), counts[k]))
        body += '<div class="tkfilter">' + "".join(flt) + '</div>'
        body += ('<div class="fine" style="margin:0 0 12px">「用户消息」为用户发起的对话；'
                 '后台任务、压缩摘要与系统提醒由客户端自动写入，同样计入轮次。</div>')
        shown_turns = all_turns if kind == "all" else [
            t for t in all_turns if (t.get("kind") or "other") == kind]
        total = len(shown_turns)
        p = _T.clamp_p(q, total, _T.PAGE_TURNS)
        lo = p * _T.PAGE_TURNS
        title = ("全部 %s 轮" % _T.nfmt(total) if kind == "all" else
                 "「%s」%s 轮" % (_T.TURN_KIND[kind][0], _T.nfmt(total)))
        body += '<h2>%s <small>每页 %d 轮%s</small></h2>' % (
            title, _T.PAGE_TURNS, " · 已筛选" if kind != "all" else "")
        for t in shown_turns[lo:lo + _T.PAGE_TURNS]:
            body += _T.turn_row(d, t, sid)
        body += _T.pager("/s/%s" % sid, q, p, _T.PAGE_TURNS, total, "轮")
        if d["cold"]:
            body += '<h3>缓存冷启动断点 <small>上一次 &gt;80% 命中、这一次 &lt;50%</small></h3>'
            for i in d["cold"][:10]:
                c = d["calls"][i]
                body += ('<a class="row bad" href="/s/%s/c/%d" style="--cols:56px 1fr 100px 92px 82px">'
                         '<span class="idx">#%d</span><span class="grow">轮 %d · 命中率从 &gt;80%% 掉到 %.1f%%</span>'
                          '<span class="num">输入 %s</span><span class="num">未命中 %s</span>'
                          '<span class="num credit">%s</span></a>' %
                          (_T.esc(sid), c["seq"], c["seq"], c["turn"], c["hit"] / c["pin"] * 100,
                           _T.nfmt(c["pin"]), _T.nfmt(c["pin"] - c["hit"]),
                           _T.money_label(c.get("credit"), _T.call_cost(c))))
    return _T.page(d["title"][:50], crumbs, body,
                sub="%s · %s · 模型 %s · 解析 %d ms" %
                    (s["ws"], os.path.basename(s["path"]), st["model"], d["parse_ms"]))


def v_turn(q, sid, turn):
    d = _T.STORE.get(sid)
    idxs = d["by_turn"].get(turn, [])
    if turn and not idxs:
        raise KeyError("no such turn")
    label = "轮 %d" % turn if turn else "开场（首条用户消息之前）"
    tb = _T.turn_brief(d, d["turns"][turn - 1]) if turn and turn <= len(d["turns"]) else None
    crumbs = [("索引", "/"), (d["title"][:24], "/s/%s" % sid), (label, "")]
    body = ""
    if tb:
        body += _T.kpi([("调用次数", _T.nfmt(tb["calls"])), ("输入 token", _T.nfmt(tb["pin"])),
                     ("命中率", "%.1f%%" % (tb["rate"] * 100)), ("输出 token", _T.nfmt(tb["pout"])),
                     ("系统注入", _T.nfmt(tb["inj"]) + " 字")] +
                    ([("积分", "%.2f" % tb["credit"])] if tb["credit"] > 0 else []))
        kind = tb["kind"]
        heads = {"user": "用户消息：",
                 "task": "后台任务通知：",
                 "compact": "上下文压缩摘要：",
                 "injected": "系统提示：",
                 "other": "内部消息："}
        body += ('<div class="note">%s<b>%s</b> %s</div>' %
                 (_T.turn_chip(kind), heads.get(kind, heads["other"]), _T.esc(tb["disp"])))
        if kind != "user":
            body += ('<div class="fine" style="margin:-8px 0 16px">WorkBuddy 会把后台任务通知、'
                     '压缩摘要与系统提醒也以 user 消息写入会话记录，所以它们各占一轮；'
                     '带「用户消息」标签的才是你输入的内容。</div>')
        if tb["cold"]:
            body += '<div class="warn">这一轮首次调用命中率 &lt;50%，是缓存冷启动：整段历史按全价重算。</div>'
    # 一轮可能含几百次调用：不分页会把单页撑过 96 KB 硬闸（长会话实测 89 KB）。
    p = _T.clamp_p(q, len(idxs), _T.PAGE_CALLS)
    lo = p * _T.PAGE_CALLS
    body += '<h2>这一轮的 %s 次调用 <small>每页 %d 条</small></h2>' % (
        _T.nfmt(len(idxs)), _T.PAGE_CALLS)
    for i in idxs[lo:lo + _T.PAGE_CALLS]:
        body += _T.call_row(d, d["calls"][i], sid, show_turn=False)
    body += _T.pager("/s/%s/t/%d" % (sid, turn), q, p, _T.PAGE_CALLS, len(idxs), "次调用")
    return _T.page(label + " · " + d["title"][:28], crumbs, body,
                sub="点击调用查看当次完整上下文")


def v_call(q, sid, seq):
    d = _T.STORE.get(sid)
    if seq < 1 or seq > len(d["calls"]):
        raise KeyError("no such call")
    i = seq - 1
    c = d["calls"][i]
    o = _T.call_outline(d, i)
    state = _T.qstr(q, "state", "all")
    if state not in ("all", "hit", "miss", "part"):
        state = "all"
    p = _T.qint(q, "p")
    crumbs = [("索引", "/"), (d["title"][:20], "/s/%s" % sid),
              ("轮 %d" % c["turn"] if c["turn"] else "开场", "/s/%s/t/%d" % (sid, c["turn"])),
              ("调用 #%d" % seq, "")]
    r = (c["hit"] / c["pin"]) if c["pin"] else None
    body = _T.kpi([("接口输入 token", _T.nfmt(c["pin"])), ("缓存命中 token", _T.nfmt(c["hit"])),
                ("未命中 token", _T.nfmt(c["pin"] - c["hit"])),
                ("命中率", "%.1f%%" % (r * 100) if r is not None else "—"),
                ("输出 token", _T.nfmt(c["pout"])),
                ("可见上下文", "%s 块 / %s 字" % (_T.nfmt(o["n"]), _T.kh(o["chars"]))),
                ("缓存边界", "#%s" % (o["boundary"] + 1) if o["boundary"] is not None else "—")] +
                ([("积分", "%.2f" % c["credit"])] if (c.get("credit") or 0) > 0 else []))
    if o["compacted"]:
        body += ('<div class="warn">这次调用之前发生过<b>上下文压缩</b>：'
                 '前 %s 个块已被摘要替换，不再计入本次可见上下文，'
                 '但仍可点开查全文（历史原文没有删除）。'
                 '<a href="/s/%s/compact">看本会话的压缩事件</a></div>' %
                 (_T.nfmt(o["lo"]), _T.esc(sid)))
    body += ('<div class="note">工具 <b>%s</b> · 模型 %s · %s<br>'
             '下面列出这次请求<b>实际带上的全部 %s 个块</b>，每行徽章标注命中 / 未命中 / 跨边界，'
             '颜色只作辅助。<b>连续命中块默认折叠成一行「#a–#b 块缓存命中」，'
             '点一下再逐块展开</b>；点击任意行可查看对应块的完整内容。</div>' %
             (_T.esc(c["tool"] or "最终回答"), _T.esc(c["model"]),
              _T.fmt_ts(c["ts"]),
              _T.nfmt(o["n"])))

    filt = []
    for k, lab in (("all", "全部"), ("miss", "只看未命中"), ("hit", "只看命中"), ("part", "跨边界")):
        filt.append('<a class="btn %s" href="/s/%s/c/%d?state=%s">%s</a>' %
                    ("on" if state == k else "", _T.esc(sid), seq, k, lab))
    body += '<div class="tabs">' + "".join(filt) + '</div>'

    _, hit_end, miss_start, _, has_pin = _T.call_state_bounds(d, i)
    chosen = _T.call_state_range(d, i, state)
    p = _T.clamp_p(q, len(chosen), _T.PAGE_BLOCKS)
    lo = p * _T.PAGE_BLOCKS
    page_idx = chosen[lo:lo + _T.PAGE_BLOCKS]
    body += '<h2>上下文块 <small>共 %s 个，当前筛选 %s 个 · 每页 %d</small></h2>' % (
        _T.nfmt(o["n"]), _T.nfmt(len(chosen)), _T.PAGE_BLOCKS)
    # 连续的缓存命中块默认折成一行「#a–#b 块缓存命中」，点开逐块查看；
    # 用户主动选「只看命中」时全部展开，不再折叠。
    fold = state == "all"
    span_lo, span_hi = _T.cache_hit_span(d, i) if fold else (0, None)
    plain, folded = [], []
    for j in page_idx:
        st = ("none" if not has_pin else
              ("hit" if j < hit_end else ("part" if j < miss_start else "miss")))
        row = _T.block_row_html(d, i, sid, seq, j, st)
        if span_hi is not None and span_lo <= j <= span_hi:
            folded.append((j, row))
        else:
            plain.append(row)
    if folded:
        body += _T.hit_fold_html(folded[0][0], folded[-1][0], [r for _, r in folded])
    body += "".join(plain)
    body += _T.pager("/s/%s/c/%d" % (sid, seq), q, p, _T.PAGE_BLOCKS, len(chosen), "块")

    if c["out"]:
        body += '<h2>本次输出 <small>不占输入上下文；每段全文可分片查看</small></h2>'
        for k, seg in enumerate(c["out"]):
            body += ('<a class="row" href="/s/%s/o/%d?seg=%d" style="--cols:70px 1fr 100px 70px">'
                     '<span class="chip t">%s</span><span class="grow">%s</span>'
                     '<span class="num">%s 字</span><span class="num" style="color:var(--link-h)">全文 →</span></a>' %
                     (_T.esc(sid), seq, k, _T.esc(seg["kind"]), _T.esc(seg["label"]),
                      _T.nfmt(len(seg["text"]))))
    nav = ('<div class="tabs">'
           '<a class="btn %s" href="/s/%s/c/%d">← 上一次调用</a>' %
           ("off" if seq <= 1 else "", _T.esc(sid), seq - 1) +
           '<a class="btn %s" href="/s/%s/c/%d">下一次调用 →</a>' %
           ("off" if seq >= len(d["calls"]) else "", _T.esc(sid), seq + 1) +
           '<a class="btn" href="/api/s/%s/calls/%d">这次调用的 JSON</a></div>' % (_T.esc(sid), seq))
    return _T.page("调用 #%d" % seq, crumbs, body + nav,
                sub="%s · %s" % (d["title"][:30], c["tool"] or "最终回答"))


def v_block(q, sid, idx):
    d = _T.STORE.get(sid)
    if idx < 0 or idx >= len(d["ctx"]):
        raise KeyError("no such block")
    b = d["ctx"][idx]
    ref = _T.qint(q, "ref")
    part = _T.qint(q, "part")
    raw = _T.qstr(q, "raw") == "1"
    term = _T.qstr(q, "q").strip()
    text = b["t"]
    total_parts = max(1, (len(text) + _T.PART_CHARS - 1) // _T.PART_CHARS)
    part = min(part, total_parts - 1)
    chunk = text[part * _T.PART_CHARS:(part + 1) * _T.PART_CHARS]
    if raw:
        return 200, "text/plain; charset=utf-8", chunk.encode("utf-8")

    qenc = urlencode({"q": term}) if term else ""

    def blk_url(p, keep_term=True):
        u = "/s/%s/b/%d?part=%d&ref=%d" % (sid, idx, p, ref)
        if keep_term and qenc:
            u += "&" + qenc
        return _T.esc(u)

    hit_pos, hit_parts = _T.block_hits(text, term)
    users = _T.block_users(d, idx)
    crumbs = [("索引", "/"), (d["title"][:20], "/s/%s" % sid),
              ("调用 #%d" % ref if ref else "上下文块", "/s/%s/c/%d" % (sid, ref) if ref else ""),
              ("块 #%d 全文" % idx, "")]
    # 估算 token 在解析期已存进块（gen_trace.est_tokens）；旧索引没有该字段时
    # 用当前全文现算一次兜底。≈ 表示非官方 tokenizer，口径见 README 已知限制。
    est = b.get("e") or _T.G.est_tokens(text)
    body = _T.kpi([("写入时间", _T.fmt_ts(b.get("ts"), "%m-%d %H:%M", "时间未知")),
                ("原文长度", _T.nfmt(b["n"]) + " 字"),
                ("估算 token", "≈ " + _T.nfmt(est)),
                ("类型", _T.TYPES.get(b["k"], b["k"])),
                ("分片", "%d / %d" % (part + 1, total_parts)),
                ("本片字数", _T.nfmt(len(chunk))),
                ("被带上", "%s 次调用" % _T.nfmt(len(users)))])
    if b["c"]:
        body += '<div class="note"><b>产生这个结果的原始指令</b><span class="cmd">$ %s</span></div>' % _T.esc(b["c"])
    body += ('<div class="tabs"><a class="btn" href="%s">本片纯文本</a>' %
             _T.esc("/s/%s/b/%d?raw=1&part=%d" % (sid, idx, part)) +
             '<a class="btn" href="%s">这一片的 JSON</a>' %
             _T.esc("/api/s/%s/blocks/%d?offset=%d&limit=%d" %
                 (sid, idx, part * _T.PART_CHARS, _T.PART_CHARS)) +
             '<a class="btn %s" href="%s">← 上一片</a>' %
             ("off" if part == 0 else "", blk_url(part - 1)) +
             '<a class="btn %s" href="%s">下一片 →</a>' %
             ("off" if part >= total_parts - 1 else "", blk_url(part + 1)) + '</div>')

    if term:
        body += ('<div class="warn">关键词 <b>%s</b>：本块共 <b>%s</b> 处命中，'
                 '分布在 %d 个分片。点片号直接跳过去，命中处已高亮。</div>' %
                 (_T.esc(term), _T.nfmt(len(hit_pos)), len(hit_parts)))
        if hit_parts:
            links = "".join('<a class="btn %s" href="%s">片 %d</a>' %
                            ("on" if p == part else "", blk_url(p), p + 1)
                            for p in hit_parts[:_T.FIND_MAX_PARTS])
            nxt = next((p for p in hit_parts if p > part), None)
            if nxt is not None:
                links += '<a class="btn" href="%s">下一处命中 →</a>' % blk_url(nxt)
            body += '<div class="tabs">%s</div>' % links
    html_chunk, hl_n = _T.hl_text(chunk, term)
    body += '<pre class="text">%s</pre>' % html_chunk
    if term and hl_n >= _T.HL_MAX:
        body += ('<div class="warn">本片命中超过 %d 处，只高亮前 %d 处；'
                 '用上面的分片导航或 API 继续看。</div>' % (_T.HL_MAX, _T.HL_MAX))
    if total_parts > 1:
        body += ('<div class="fine">这是第 %d/%d 片（每片 %s 字）。全文共 %s 字，'
                 '一片都不缺，用「下一片」翻完，或用 API 一次取全文。</div>' %
                 (part + 1, total_parts, _T.nfmt(_T.PART_CHARS), _T.nfmt(len(text))))

    body += '<h3>哪些调用带上了这个块 <small>共 %s 次，列最近 12 次</small></h3>' % _T.nfmt(len(users))
    for k in list(users)[-12:][::-1]:
        c = d["calls"][k]
        body += ('<a class="row" href="/s/%s/c/%d" style="--cols:64px 1fr 100px 80px">'
                 '<span class="idx">#%d</span><span class="grow">轮 %d · %s</span>'
                  '<span class="num">输入 %s</span><span class="num credit">%s</span></a>' %
                  (_T.esc(sid), c["seq"], c["seq"], c["turn"], _T.esc(c["tool"] or "最终回答"),
                   _T.nfmt(c["pin"]), _T.money_label(c.get("credit"), _T.call_cost(c))))
    ref_qs = ("?ref=%d" % ref) if ref else ""
    nav = ('<div class="tabs"><a class="btn %s" href="/s/%s/b/%d%s">← 上一块</a>' %
           ("off" if idx == 0 else "", _T.esc(sid), idx - 1, ref_qs) +
           '<a class="btn %s" href="/s/%s/b/%d%s">下一块 →</a>' %
           ("off" if idx >= len(d["ctx"]) - 1 else "", _T.esc(sid), idx + 1, ref_qs) + '</div>')
    return _T.page("块 #%d · %s" % (idx, b["l"]), crumbs, body + nav,
                sub="原文明细 · 共 %s 字" % _T.nfmt(b["n"]))


def v_output(q, sid, seq):
    d = _T.STORE.get(sid)
    if seq < 1 or seq > len(d["calls"]):
        raise KeyError("no such call")
    c = d["calls"][seq - 1]
    seg = _T.qint(q, "seg")
    part = _T.qint(q, "part")
    raw = _T.qstr(q, "raw") == "1"
    term = _T.qstr(q, "q").strip()
    if not c["out"]:
        if raw:
            return 200, "text/plain; charset=utf-8", b""
        body = '<div class="warn">这次调用没有单独记录的输出（并行工具调用常这样）。</div>'
        return _T.page("输出 #%d" % seq, [("索引", "/"), ("会话", "/s/%s" % sid), ("输出", "")], body)
    seg = min(seg, len(c["out"]) - 1)
    o = c["out"][seg]
    text = o["text"]
    parts = max(1, (len(text) + _T.PART_CHARS - 1) // _T.PART_CHARS)
    part = min(part, parts - 1)
    chunk = text[part * _T.PART_CHARS:(part + 1) * _T.PART_CHARS]
    if raw:
        return 200, "text/plain; charset=utf-8", chunk.encode("utf-8")
    qenc = urlencode({"q": term}) if term else ""

    def out_url(p_idx, seg_idx=None, keep_term=True):
        s_i = seg if seg_idx is None else seg_idx
        u = "/s/%s/o/%d?seg=%d&part=%d" % (sid, seq, s_i, p_idx)
        if keep_term and qenc:
            u += "&" + qenc
        return _T.esc(u)

    hit_pos, hit_parts = _T.block_hits(text, term)
    crumbs = [("索引", "/"), (d["title"][:20], "/s/%s" % sid),
              ("调用 #%d" % seq, "/s/%s/c/%d" % (sid, seq)), ("输出全文", "")]
    body = ('<div class="tabs">' + "".join(
        '<a class="btn %s" href="%s">%s %s 字</a>' %
        ("on" if k == seg else "", out_url(0, seg_idx=k), _T.esc(x["label"]), _T.nfmt(len(x["text"])))
        for k, x in enumerate(c["out"])) +
        '<a class="btn" href="%s">本片纯文本</a></div>' %
        _T.esc("/s/%s/o/%d?raw=1&seg=%d&part=%d" % (sid, seq, seg, part)))
    if term:
        body += ('<div class="warn">关键词 <b>%s</b>：本段输出共 <b>%s</b> 处命中，'
                 '分布在 %d 个分片。点片号直接跳过去，命中处已高亮。</div>' %
                 (_T.esc(term), _T.nfmt(len(hit_pos)), len(hit_parts)))
        if hit_parts:
            links = "".join('<a class="btn %s" href="%s">片 %d</a>' %
                            ("on" if p == part else "", out_url(p), p + 1)
                            for p in hit_parts[:_T.FIND_MAX_PARTS])
            nxt = next((p for p in hit_parts if p > part), None)
            if nxt is not None:
                links += '<a class="btn" href="%s">下一处命中 →</a>' % out_url(nxt)
            body += '<div class="tabs">%s</div>' % links
    body += ('<div class="fine">第 %d/%d 片 · 每片 %s 字 · 全文 %s 字</div>' %
             (part + 1, parts, _T.nfmt(_T.PART_CHARS), _T.nfmt(len(text))))
    html_chunk, hl_n = _T.hl_text(chunk, term)
    body += '<pre class="text">%s</pre>' % html_chunk
    if term and hl_n >= _T.HL_MAX:
        body += ('<div class="warn">本片命中超过 %d 处，只高亮前 %d 处；'
                 '用上面的分片导航或 API 继续看。</div>' % (_T.HL_MAX, _T.HL_MAX))
    body += ('<div class="tabs"><a class="btn %s" href="%s">← 上一片</a>' %
             ("off" if part == 0 else "", out_url(part - 1)) +
             '<a class="btn %s" href="%s">下一片 →</a>' %
             ("off" if part >= parts - 1 else "", out_url(part + 1)) + '</div>')
    return _T.page("调用 #%d 的输出" % seq, crumbs, body,
                sub="%s · 不占输入上下文" % o["label"])


def _date_pick_widget(q, field, label, cur, date_href_fn, cal_href_fn,
                      group_name="cal-pick"):
    """自绘日历弹层：零脚本，与 /rank 共用一套样式与翻月状态。"""
    today = datetime.date.today()
    cal_raw = _T.qstr(q, "cal", "")
    cal_field = _T.qstr(q, "calfield", "")
    if cal_field not in ("from", "to"):
        cal_field = ""
    # 只移动当前弹层。另一端没选时从已选月份打开，便于选择同日或相邻日。
    if cal_field and cal_field != field:
        cal_raw = ""
    initial = cur or _T._norm_date(_T.qstr(q, "to" if field == "from" else "from"))
    try:
        cy, cm = (int(x) for x in cal_raw.split("-")[:2])
        if not 1970 <= cy <= 2999:
            raise ValueError
        datetime.date(cy, cm, 1)
    except (ValueError, TypeError):
        if initial:
            try:
                cy, cm = (int(x) for x in initial.split("-")[:2])
                if not 1970 <= cy <= 2999:
                    raise ValueError
                datetime.date(cy, cm, 1)
            except (ValueError, TypeError):
                cy, cm = today.year, today.month
        else:
            cy, cm = today.year, today.month
    first_wd = datetime.date(cy, cm, 1).weekday()
    days_in = (datetime.date(cy + (cm == 12), cm % 12 + 1, 1)
               - datetime.timedelta(days=1)).day
    prev_last = (datetime.date(cy, cm, 1) - datetime.timedelta(days=1)).day
    prev_ym = "%04d-%02d" % (cy - (cm == 1), 12 if cm == 1 else cm - 1)
    next_ym = "%04d-%02d" % (cy + (cm == 12), 1 if cm == 12 else cm + 1)
    prev_y = "%04d-%02d" % (cy - 1, cm)
    next_y = "%04d-%02d" % (cy + 1, cm)
    cells = ['<span class="cald out">%d</span>' % (prev_last - first_wd + 1 + i)
             for i in range(first_wd)]
    for day in range(1, days_in + 1):
        ds = "%04d-%02d-%02d" % (cy, cm, day)
        cls = "cald"
        if ds == cur:
            cls += " on"
        if ds == today.isoformat():
            cls += " today"
        cells.append('<a class="%s" href="%s">%d</a>' %
                     (cls, date_href_fn(field, ds), day))
    tail = (7 - len(cells) % 7) % 7
    cells.extend('<span class="cald out">%d</span>' % i
                 for i in range(1, tail + 1))
    week = "".join('<span class="calw">%s</span>' % w for w in "一二三四五六日")
    opened = " open" if (cal_field == field and cal_raw) else ""
    dcls = "datepick on" if cur else "datepick"
    cal_ic = ('<svg class="dp-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
              'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" '
              'aria-hidden="true"><rect x="3" y="4" width="18" height="18" rx="2"/>'
              '<line x1="16" y1="2" x2="16" y2="6"/><line x1="8" y1="2" x2="8" y2="6"/>'
              '<line x1="3" y1="10" x2="21" y2="10"/></svg>')
    return ('<details name="%s" class="%s"%s><summary title="%s">%s%s</summary>'
            '<div class="calpop">'
            '<div class="calhd"><a href="%s" aria-label="上一年">«</a>'
            '<a href="%s" aria-label="上个月">‹</a>'
            '<b>%d 年 %d 月</b><a href="%s" aria-label="下个月">›</a>'
            '<a href="%s" aria-label="下一年">»</a></div>'
            '<div class="calgrid">%s%s</div>'
            '<div class="calft"><a href="%s">今天</a><a href="%s">清除</a></div>'
            '</div></details>' %
            (_T.esc(group_name), dcls, opened, _T.esc(label), cal_ic, _T.esc(cur or label),
             cal_href_fn(prev_y, field), cal_href_fn(prev_ym, field),
             cy, cm,
             cal_href_fn(next_ym, field), cal_href_fn(next_y, field),
             week, "".join(cells),
             date_href_fn(field, today.isoformat()), date_href_fn(field, "")))


def _search_time_controls(q, base_path, base_params, dfrom, dto, group_name="search-cal",
                          index=False, visibility=False, index_split=False, date_fallback=0):
    """渲染时间快捷预设（全部/今天/近7天/近30天）+ 自绘起止日历。

    index_split=True（首页）把「含隐私统计/仅公开」拆出去单独返回，供左侧列放置；
    「调用日/修改日」与预设、起止日历同放在右侧时间条里。
    """
    today = datetime.date.today()
    iso_today = today.isoformat()
    iso_7d = (today - datetime.timedelta(days=6)).isoformat()
    iso_30d = (today - datetime.timedelta(days=29)).isoformat()

    # 首页只传平台、工作区和排序。日期由控件统一维护，选日、清除一端和翻月
    # 都从同一个完整范围出发，不依赖调用方恰好在 base_params 里重复传日期。
    current = {k: v for k, v in base_params.items() if k not in ("from", "to", "cal", "calfield", "p")}
    if dfrom:
        current["from"] = dfrom
    if dto:
        current["to"] = dto

    def _href(extra):
        d = dict(current)
        for k, v in extra.items():
            if v is None or v == "":
                d.pop(k, None)
            else:
                d[k] = v
        return _T.esc(base_path + ("?" + urlencode(d) if d else ""))

    presets = (
        ("全部", "", ""),
        ("今天", iso_today, iso_today),
        ("近 7 天", iso_7d, iso_today),
        ("近 30 天", iso_30d, iso_today),
    )
    qlinks = []
    for lab, pf, pt in presets:
        on = (dfrom == pf and dto == pt)
        qlinks.append('<a class="%s" href="%s">%s</a>' %
                      ("on" if on else "", _href({"from": pf, "to": pt}), lab))

    def _date_href(field, val):
        return _href({field: val})

    def _cal_href(ym, field):
        return _href({"cal": ym, "calfield": field})

    label = ('<b class="sb-lab" title="按会话最近修改时间（mtime）筛选">%s</b>' %
             ("修改日" if base_path == "/stats" else "时间"))
    vis_toggle = ""
    if index:
        by_mtime = current.get("time_by") == "mtime"
        if by_mtime:
            date_tip = "按最后修改日筛选整段会话；轮次、用量与修改时间均为整段会话信息。"
        else:
            date_tip = "只计所选日期内的模型调用用量；轮次与修改时间为整段会话信息。"
            if date_fallback:
                date_tip += "\n当前 %d 个会话缺调用日期，按修改日计。" % date_fallback
        label = ('<span class="tquick mode" aria-label="日期口径">'
                 '<a class="%s" href="%s" title="只计所选日期内的模型调用">调用日</a>'
                 '<a class="%s" href="%s" title="按最后修改日计入整段会话">修改日</a></span>'
                 '<span class="info-i" tabindex="0" role="note" aria-label="日期口径说明" data-tip="%s">i</span>' %
                 ("" if by_mtime else "on", _href({"time_by": ""}),
                  "on" if by_mtime else "", _href({"time_by": "mtime"}),
                  _T.esc_attr(date_tip).replace("\n", "&#10;")))
    if visibility:
        public = current.get("public") == "1"
        vis_tip = "含隐私统计：汇总用量包含隐私会话（仍屏蔽正文与 API）。\n仅公开：与公开 API 使用相同的会话范围。"
        vis_toggle = ('<span class="tquick mode" aria-label="统计范围">'
                      '<a class="%s" href="%s" title="包含隐私会话的汇总用量">含隐私统计</a>'
                      '<a class="%s" href="%s" title="和公开 API 使用相同的会话范围">仅公开</a></span>'
                      '<span class="info-i" tabindex="0" role="note" aria-label="统计口径说明" data-tip="%s">i</span>' %
                      ("" if public else "on", _href({"public": ""}),
                       "on" if public else "", _href({"public": "1"}),
                       _T.esc_attr(vis_tip).replace("\n", "&#10;")))
        if not index_split:
            label += vis_toggle
    time_html = ('<span class="sfilt-g">%s'
                 '<span class="tquick">%s</span><span class="datepair">%s'
                 '<span class="sb-sep">至</span>%s</span></span>' %
                 (label, "".join(qlinks),
                  _date_pick_widget(q, "from", "起始日期", dfrom, _date_href, _cal_href, group_name),
                  _date_pick_widget(q, "to", "结束日期", dto, _date_href, _cal_href, group_name)))
    if index_split:
        return vis_toggle, time_html
    return time_html


def v_search(q, sid=None):
    # 搜索框选「按块匹配」时服务端直接转交 v_find：form action 固定也能分流，零 JS。
    if _T.qstr(q, "mode", "text") == "blocks":
        return v_find(q, sid)
    term = _T.qstr(q, "q")
    scope = _T.qstr(q, "scope", "all")
    if scope not in ("all", "blocks", "outputs", "turns"):
        scope = "all"
    src = "" if sid else _T.qstr(q, "src")
    limit, per, dfrom, dto = _T._parse_search_opts(q, sid=sid)
    d = _T.STORE.get(sid) if sid else None
    t0 = _T.time.time()
    st = {}
    hits, warn = _T.search(term, sid=sid, scope=scope, limit=limit, src=src,
                        stats=st, per_session=per, dfrom=dfrom, dto=dto)
    ms = int((_T.time.time() - t0) * 1000)
    action = "/s/%s/search" % sid if sid else "/search"
    crumbs = [("索引", "/")] + ([(d["title"][:24], "/s/%s" % sid)] if d else []) + [("搜索", "")]

    # 当前查询公共参数（供下拉菜单、日历、自定义表单、分页共享，跳过 p/cal）
    base_params = {}
    if term:
        base_params["q"] = term
    if scope != "all":
        base_params["scope"] = scope
    if src:
        base_params["src"] = src
    if limit != _T.SEARCH_MAX:
        base_params["limit"] = str(limit)
    if not sid and per != _T.SEARCH_PER_SESSION:
        base_params["per"] = str(per)
    if dfrom:
        base_params["from"] = dfrom
    if dto:
        base_params["to"] = dto

    def _link_with(**chg):
        p2 = dict(base_params)
        for k, v in chg.items():
            if v is None or v == "":
                p2.pop(k, None)
            else:
                p2[k] = str(v)
        return _T.esc(action + ("?" + urlencode(p2) if p2 else ""))

    def _hidden_inputs(skip=()):
        return "".join('<input type="hidden" name="%s" value="%s">' %
                       (_T.esc(k), _T.esc_attr(v))
                       for k, v in base_params.items() if k not in skip)

    form_hidden = _hidden_inputs(skip=("q", "scope"))
    body = _T.search_box(action, term, "text", scope, "全文关键词 · 可切换「按块匹配」",
                      extra=form_hidden)

    # 匹配总数上限（limit）与单会话匹配上限（SEARCH_PER_SESSION / per）+ 会话时间范围筛选栏
    lim_items = []
    for lv in _T.SEARCH_LIMIT_PRESETS:
        lab = "%d 条%s" % (lv, "（默认）" if lv == _T.SEARCH_MAX else "")
        lim_items.append('<a class="%s" href="%s">%s</a>' %
                         ("on" if limit == lv else "",
                          _link_with(limit="" if lv == _T.SEARCH_MAX else lv), lab))
    lim_custom = ('<form class="pick-custom" method="get" action="%s">%s'
                  '<input type="number" name="limit" min="1" max="%d" value="%d" '
                  'inputmode="numeric" aria-label="自定义匹配总数">'
                  '<button type="submit">应用</button></form>' %
                  (_T.esc(action), _hidden_inputs(skip=("limit",)), _T.API_MAX_LIMIT, limit))
    lim_pick = ('<details class="pick%s"><summary>总数 %d 条</summary>'
                '<div class="pickmenu">%s%s</div></details>' %
                (" on" if limit != _T.SEARCH_MAX else "", limit,
                 "".join(lim_items), lim_custom))

    filt_parts = ['<span class="sfilt-g"><b class="sb-lab">配额</b>' + lim_pick]
    if not sid:
        per_items = []
        for pv in _T.SEARCH_PER_PRESETS:
            lab = ("不限（0）" if pv == 0 else
                   "%d 条 / 会话%s" % (pv, "（默认）" if pv == _T.SEARCH_PER_SESSION else ""))
            per_items.append('<a class="%s" href="%s">%s</a>' %
                             ("on" if per == pv else "",
                              _link_with(per="" if pv == _T.SEARCH_PER_SESSION else pv), lab))
        per_custom = ('<form class="pick-custom" method="get" action="%s">%s'
                      '<input type="number" name="per" min="0" max="%d" value="%d" '
                      'inputmode="numeric" aria-label="自定义单会话上限（0 为不限）">'
                      '<button type="submit">应用</button></form>' %
                      (_T.esc(action), _hidden_inputs(skip=("per",)), _T.API_MAX_LIMIT, per))
        per_label = "单会话 不限" if per == 0 else "单会话 %d 条" % per
        per_pick = ('<details class="pick%s"><summary>%s</summary>'
                    '<div class="pickmenu">%s%s</div></details>' %
                    (" on" if per != _T.SEARCH_PER_SESSION else "", per_label,
                     "".join(per_items), per_custom))
        filt_parts[0] += per_pick + '</span>'
        filt_parts.append('<span class="sfilt-sep" aria-hidden="true"></span>')
        filt_parts.append(_search_time_controls(q, action, base_params, dfrom, dto,
                                                group_name="search-cal"))
    else:
        filt_parts[0] += '</span>'

    has_custom = (limit != _T.SEARCH_MAX or (not sid and per != _T.SEARCH_PER_SESSION)
                  or bool(dfrom) or bool(dto))
    if has_custom:
        reset_p = {}
        if term:
            reset_p["q"] = term
        if scope != "all":
            reset_p["scope"] = scope
        if src:
            reset_p["src"] = src
        filt_parts.append('<a class="sfilt-reset" href="%s">重置筛选</a>' %
                          _T.esc(action + ("?" + urlencode(reset_p) if reset_p else "")))
    body += '<div class="sfilt">%s</div>' % "".join(filt_parts)
    body += ('<div class="fine" style="margin:-6px 0 14px">切到「按块匹配」会按块聚合，'
             '给出块内命中总数并直跳命中分片；跨会话检索按最近修改时间（mtime）降序扫描。</div>')
    if warn:
        body += '<div class="warn">%s</div>' % _T.esc(warn)
    if term:
        ss_idx = _T.STORE.sessions(light_ok=True)
        mtime_map = {s["id"]: s.get("mtime") or 0 for s in ss_idx}
        if sid:
            scan_label = "这个会话"
            quota_note = "上限 %d" % limit
        else:
            total_in = st.get("total")
            if total_in is None:
                total_in = len(_T._pick_src(src)) if src else len(ss_idx)
            scope_txt = "范围内 %d" % total_in if (dfrom or dto) else "共 %d" % total_in
            scan_label = "已扫 %d / %s 个会话" % (st.get("scanned", 0), scope_txt)
            quota_note = "上限 %d · 单会话 %s" % (limit, "不限" if per == 0 else str(per))
        body += '<h2>命中 %d 条 <small>扫描 %s · %s · %d ms</small></h2>' % (
            len(hits), scan_label, quota_note, ms)
        rx = re.compile(re.escape(term), re.I)
        p = _T.clamp_p(q, len(hits), _T.SEARCH_PAGE)
        shown = hits[p * _T.SEARCH_PAGE:(p + 1) * _T.SEARCH_PAGE]
        for h in shown:
            kind = h["kind"]
            chip = (_T.type_chip(h.get("btype") or "") if kind == "block"
                    else _T.type_chip("tool_result" if kind == "output" else "user"))
            raw = h["snippet"]
            parts, pos = [], 0
            for m in rx.finditer(raw):
                parts.append(_T.esc(raw[pos:m.start()]))
                parts.append("<mark>%s</mark>" % _T.esc(m.group(0)))
                pos = m.end()
            parts.append(_T.esc(raw[pos:]))
            sn = "".join(parts)
            mt = _T.fmt_ts(mtime_map.get(h["sid"]), "%m-%d %H:%M", "")
            mt_txt = (" · " + mt) if mt else ""
            body += ('<a class="row srow" href="%s">'
                     '%s <b style="font-weight:500">%s</b> '
                     '<span class="fine">%s 字 · 命中位置 %s · %s%s</span>'
                     '<div class="snip">…%s…</div></a>' %
                     (_T.esc(h["href"]), chip, _T.esc(h["label"]),
                      _T.nfmt(h["chars"]), _T.nfmt(h["pos"]), _T.esc(h["ws"]), _T.esc(mt_txt), sn))
        pager_q = {k: v for k, v in q.items() if k not in ("cal", "calfield")}
        body += _T.pager(action, pager_q, p, _T.SEARCH_PAGE, len(hits), "条命中")
    else:
        body += '<div class="note">输入关键词检索；可调节匹配总数、单会话上限与时间范围，点击结果项查看原文明细。</div>'
    plat_keep = [(k, v) for k, v in base_params.items() if k != "src"]
    if scope != "all" and ("scope", scope) not in plat_keep:
        plat_keep.append(("scope", scope))
    return _T.page("全文搜索", crumbs, body,
                sub="全库原文实时逐行检索 · 按会话 mtime 降序",
                topbar="" if sid else _T.plat_switch(
                    _T.STORE.sessions(light_ok=True), src, "/search",
                    keep=plat_keep))


def v_find(q, sid=None):
    """按块聚合的精确检索：列出所有命中块，并直接跳到命中所在分片。"""
    term = _T.qstr(q, "q")
    p = _T.qint(q, "p")
    src = "" if sid else _T.qstr(q, "src")
    dfrom = "" if sid else _T._norm_date(_T.qstr(q, "from", ""))
    dto = "" if sid else _T._norm_date(_T.qstr(q, "to", ""))
    d = _T.STORE.get(sid) if sid else None
    rows, warn, nsessions, ms = _T.find_blocks(
        term, sid=sid, refresh=_T.qstr(q, "refresh") == "1", src=src,
        dfrom=dfrom, dto=dto)
    total = len(rows)
    p = _T.clamp_p(q, total, _T.FIND_MAX_BLOCKS)
    lo = p * _T.FIND_MAX_BLOCKS
    shown = rows[lo:lo + _T.FIND_MAX_BLOCKS]
    action = "/s/%s/search" % sid if sid else "/search"
    base = "/s/%s/find" % sid if sid else "/find"
    crumbs = [("索引", "/")] + ([(d["title"][:24], "/s/%s" % sid)] if d else []) + [("块检索", "")]
    base_params = {}
    if term:
        base_params["q"] = term
    if src:
        base_params["src"] = src
    if dfrom:
        base_params["from"] = dfrom
    if dto:
        base_params["to"] = dto
    hidden = "".join('<input type="hidden" name="%s" value="%s">' %
                     (_T.esc(k), _T.esc_attr(v)) for k, v in base_params.items() if k != "q")
    body = _T.search_box(action, term, "blocks", placeholder="关键词：列出所有命中的上下文块",
                      extra=hidden)
    if not sid:
        f_parts = [_search_time_controls(q, base, base_params, dfrom, dto,
                                         group_name="find-cal")]
        if dfrom or dto:
            rst = {k: v for k, v in base_params.items() if k not in ("from", "to")}
            f_parts.append('<a class="sfilt-reset" href="%s">重置时间</a>' %
                           _T.esc(base + ("?" + urlencode(rst) if rst else "")))
        body += '<div class="sfilt">%s</div>' % "".join(f_parts)
    search_link_p = {k: v for k, v in base_params.items()}
    search_href = ("/s/%s/search" % sid if sid else "/search") + (
        "?" + urlencode(search_link_p) if search_link_p else "")
    body += ('<div class="note">按<b>块</b>聚合：一个块只列一行，给出块内命中总数与它们落在'
             '哪些 %s 字分片。点片号直接跳到该片并高亮，超长块不用手翻几十页。'
             '与<a href="%s">全文搜索</a>共用同一数据源。</div>' %
             (_T.nfmt(_T.PART_CHARS), _T.esc(search_href)))
    ref_qs = dict(base_params)
    ref_qs["refresh"] = "1"
    body += ('<div class="fine">结果按关键词缓存 %d 秒，翻页与回看不重扫；源文件有新增会话时'
             '点<a href="%s">强制重检</a>。首次检索需解析未缓存的会话文件，后续直接命中内存缓存。</div>' %
             (_T.FIND_CACHE_TTL, _T.esc(base + "?" + urlencode(ref_qs))))
    if warn:
        body += '<div class="warn">%s</div>' % _T.esc(warn)
    if term:
        body += '<h2>命中 %s 个块 <small>共 %s 处 · 扫描 %d 个会话 · %d ms</small></h2>' % (
            _T.nfmt(total), _T.nfmt(sum(r["count"] for r in rows)), nsessions, ms)
        max_chips = 8
        for r in shown:
            furl = "/s/%s/b/%d?" % (r["sid"], r["idx"])
            chips = "".join(
                '<a class="btn" href="%s">片 %d</a>' %
                (_T.esc(furl + urlencode({"part": pt, "q": term})), pt + 1)
                for pt in r["parts"][:max_chips])
            if r["parts_total"] > max_chips:
                chips += '<a class="btn" href="%s">全部 %d 片 →</a>' % (
                    _T.esc(r["href"]), r["parts_total"])
            sn, _ = _T.hl_text(r["snippet"], term, max_hits=20)
            body += ('<div class="row srow">'
                     '%s '
                     '<a href="%s"><b style="font-weight:500">块 #%d · %s</b></a> '
                     '<span class="fine">%s 字 · 命中 %s 处 · 首处 %s · %s</span>'
                     '<div class="tabs" style="margin-top:6px">%s</div>'
                     '<div class="snip">…%s…</div></div>' %
                     (_T.type_chip(r["btype"]), _T.esc(r["href"]),
                      r["idx"], _T.esc(r["label"]), _T.nfmt(r["chars"]), _T.nfmt(r["count"]),
                      _T.nfmt(r["pos"]), _T.esc(r["ws"]), chips, sn))
        pager_q = {k: v for k, v in q.items()
                   if k not in ("cal", "calfield", "mode", "limit", "per", "scope", "refresh")}
        body += _T.pager(base, pager_q, p, _T.FIND_MAX_BLOCKS, total, "个块")
    else:
        body += '<div class="note">输入至少 2 个字开始检索。</div>'
    plat_keep = [(k, v) for k, v in base_params.items() if k != "src"]
    return _T.page("块检索", crumbs, body, sub="按块聚合 · 命中分片快速跳转",
                topbar="" if sid else _T.plat_switch(_T.STORE.sessions(light_ok=True), src, "/find", keep=plat_keep))


def v_tools(q, sid=None):
    """工具与命令聚合：按工具看 token / 积分，按 shell 程序看执行频次。"""
    raw_q = _T.qstr(q, "q")
    term = raw_q.strip().lower()
    tool = _T.qstr(q, "tool").strip()
    view = _T.qstr(q, "view", "tools")
    if view not in ("tools", "progs"):
        view = "tools"
    p = _T.qint(q, "p")
    src = "" if sid else _T.qstr(q, "src")
    st = _T.tool_stats_cached(sid=sid, refresh=_T.qstr(q, "refresh") == "1", src=src)
    base = "/s/%s/tools" % sid if sid else "/tools"
    base_q = {"src": src} if src else {}
    d = _T.STORE.get(sid) if sid else None
    tools_home = base + ("?" + urlencode(base_q) if base_q else "")
    crumbs = ([("索引", "/")]
              + ([(d["title"][:24], "/s/%s" % sid)] if d else [])
              + ([("工具与命令", tools_home), (tool, "")] if tool else [("工具与命令", "")]))
    hidden = (('<input type="hidden" name="src" value="%s">' % _T.esc_attr(src)) if src else "")
    if view != "tools" and not tool:
        hidden += '<input type="hidden" name="view" value="%s">' % _T.esc_attr(view)
    body = ('<form class="searchbox" method="get" action="%s">'
            '%s'
            '<input type="text" name="q" value="%s" placeholder="筛选工具名 / 程序名">'
            '<button type="submit">筛选</button></form>' % (_T.esc(base), hidden, _T.esc_attr(raw_q)))
    body += _T.kpi([("工具种类", _T.nfmt(len(st["tools"]))),
                 ("总调用", _T.nfmt(st["total_calls"])),
                 ("Shell 执行", _T.nfmt(st["shell_runs"])),
                 ("程序种类", _T.nfmt(len(st["progs"])))] +
                ([("累计积分", "%.2f" % st["total_credit"])] if st["total_credit"] > 0 else []) +
                [("范围", "%d 个会话" % st["sessions"])])
    has_cr = st["total_credit"] > 0
    body += ('<div class="note">工具统计来自每次调用的 usage%s；程序名只从 '
             '<b>Bash / Shell 类工具</b>的命令摘要里 best-effort 提取：跳过 '
             '<code>cd / export / 控制流</code> 前缀段与装饰性 <code>echo</code>，'
             '取第一个实际程序。URL、搜索词、生图描述等不参与；'
             '纯控制流命令归入「(shell 控制流)」。点工具名可下钻到它的全部调用。</div>'
             % (" 与积分" if has_cr else "，金额按公开刊例价估算（非账单）"))
    if tool:
        req_p = _T.qint(q, "p", 0, 0)
        rows, total = _T.tool_calls(sid, tool, req_p * _T.PAGE_CALLS, _T.PAGE_CALLS,
                                 src=src, by_cost=not has_cr)
        p = _T.clamp_p(q, total, _T.PAGE_CALLS)
        if p != req_p and total > 0:
            rows, total = _T.tool_calls(sid, tool, p * _T.PAGE_CALLS, _T.PAGE_CALLS,
                                     src=src, by_cost=not has_cr)
        body += ('<div class="tabs"><a class="btn" href="%s">← 返回工具列表</a></div>' %
                 _T.esc(tools_home))
        body += '<h2>工具 %s 的调用 <small>共 %s 次 · 按%s降序</small></h2>' % (
            _T.esc(tool), _T.nfmt(total), "积分" if has_cr else "估算成本")
        for r in rows:
            money = ("%.2f 分" % r["credit"]) if r["credit"] > 0 else (
                "≈¥%.2f" % (r.get("cost") or 0.0))
            body += ('<a class="row" href="%s" style="--cols:74px 1fr 70px 92px 88px 82px">'
                     '<span class="idx">#%d</span><span class="grow">%s</span>'
                     '<span class="num">轮 %d</span><span class="num">输入 %s</span>'
                     '<span class="num credit">%s</span><span class="num">%s</span></a>' %
                     (_T.esc(r["href"]), r["seq"], _T.esc(r["ws"]), r["turn"], _T.nfmt(r["pin"]),
                      money,
                      _T.fmt_ts(r["ts"], "%m-%d %H:%M", "")))
        body += _T.pager(base, q, p, _T.PAGE_CALLS, total, "次调用")
    else:
        body += '<div class="tabs">' + "".join(
            '<a class="btn %s" href="%s">%s</a>' %
            ("on" if view == v else "",
             _T.esc(base + "?" + urlencode(dict(base_q, view=v, q=raw_q))), lab)
            for v, lab in (("tools", "按工具"), ("progs", "按程序"))) + '</div>'
        if view == "tools":
            rows = [x for x in st["tools"] if term in x["tool"].lower()]
            p = _T.clamp_p(q, len(rows), _T.PAGE_CALLS)
            mx = max((x["calls"] for x in st["tools"]), default=1) or 1
            body += '<h2>工具调用 <small>共 %s 种</small></h2>' % _T.nfmt(len(rows))
            for x in rows[p * _T.PAGE_CALLS:(p + 1) * _T.PAGE_CALLS]:
                body += ('<div class="row" style="--cols:142px 1fr 76px 84px 88px 68px 82px">'
                         '<span class="grow"><a href="%s">%s</a></span>'
                         '<span class="bar"><i class="h" style="width:%.1f%%"></i></span>'
                         '<span class="num">%s 次</span><span class="num">命中 %.1f%%</span>'
                          '<span class="num credit">%s</span>'
                          '<span class="num">%d 会话</span><span class="num">%s</span></div>' %
                          (_T.esc(base + "?" + urlencode(dict(base_q, tool=x["tool"]))), _T.esc(x["tool"]),
                           x["calls"] / mx * 100, _T.nfmt(x["calls"]), x["rate"] * 100,
                           _T.money_label(x["credit"], x.get("cost")),
                           x["session_count"], _T.esc(x["last"])))
        else:
            rows = [x for x in st["progs"] if term in x["prog"].lower()]
            p = _T.clamp_p(q, len(rows), _T.PAGE_CALLS)
            mx = max((x["runs"] for x in st["progs"]), default=1) or 1
            body += '<h2>Shell 程序 <small>共 %s 种</small></h2>' % _T.nfmt(len(rows))
            for x in rows[p * _T.PAGE_CALLS:(p + 1) * _T.PAGE_CALLS]:
                body += ('<div class="row" style="--cols:180px 1fr 88px 110px">'
                         '<span class="grow">%s</span>'
                         '<span class="bar"><i class="h" style="width:%.1f%%"></i></span>'
                         '<span class="num">%s 次</span>'
                         '<span class="num">结果 %s 字</span></div>' %
                         (_T.esc(x["prog"]), x["runs"] / mx * 100,
                          _T.nfmt(x["runs"]), _T.nfmt(x["chars"])))
        body += _T.pager(base, q, p, _T.PAGE_CALLS, len(rows), "种")
    plat_keep = [("view", view)]
    if tool:
        plat_keep.append(("tool", tool))
    if raw_q:
        plat_keep.append(("q", raw_q))
    return _T.page("工具与命令", crumbs, body,
                sub="工具 usage 聚合 · Shell 程序 best-effort 提取",
                topbar="" if sid else _T.plat_switch(_T.STORE.sessions(), src, "/tools", keep=plat_keep))


def v_map(q, sid):
    """上下文块地图：按需页面，块排序只在这一屏发生，不影响其它路由的体积与耗时。"""
    d = _T.STORE.get(sid)
    st = d["stats"]
    kind = _T.qstr(q, "k")
    if kind not in _T.ORDER:
        kind = ""
    limit = _T.qint(q, "n", 24, 4, 48)
    base = "/s/%s/map" % sid
    crumbs = [("索引", "/"), (d["title"][:24], "/s/%s" % sid), ("上下文块地图", "")]
    biggest = max((b["n"] for b in d["ctx"]), default=0)
    tabs = '<div class="tabs"><a class="btn %s" href="%s">全部类型</a>' % (
        "on" if not kind else "", _T.esc(base))
    for k in _T.ORDER:
        tabs += '<a class="btn %s" href="%s">%s</a>' % (
            "on" if kind == k else "", _T.esc(base + "?" + urlencode({"k": k})), _T.esc(_T.TYPES[k]))
    tabs += '</div>'
    body = _T.kpi([("上下文块", _T.nfmt(st["blocks"])),
                ("归档原文", _T.nfmt(st["chars"]) + " 字"),
                ("最大单块", _T.nfmt(biggest) + " 字"),
                ("本页铺砖", "%d 块" % limit)])
    body += tabs
    body += ('<div class="viz"><div class="viz-hd"><b>上下文块地图</b>'
             '<small>面积 ∝ 原文字符数 · 点击查看块详情</small></div>' +
             _T.block_treemap(d, sid, limit, kind or None) + '</div>')
    body += ('<div class="note"><b>口径与边界</b>：面积是块的原文字符数，不是官方 token 归因；'
             '本图按「归档全文」口径统计，<b>不等于某次请求真正带上的上下文</b>。'
             '要看单次调用的可见块与缓存边界，去<a href="/s/%s/trend">上下文趋势</a>点柱，'
             '或直接打开该次调用的块清单。WorkBuddy 会话记录不含逐消息 token 拆分、'
             '工具 schema 体积与上下文替换（surfaceOp）事件，因此无法像 dsh 那样'
             '重建任意历史时刻的上下文快照；这里只做可得数据范围内的近似，缺失项一律不补造。</div>'
             % _T.esc(sid))
    body += ('<div class="tabs"><a class="btn" href="/s/%s">← 会话概览</a>'
             '<a class="btn" href="/s/%s/trend">上下文趋势</a></div>' % (_T.esc(sid), _T.esc(sid)))
    return _T.page("上下文块地图", crumbs, body,
                sub="上下文块构成与分布图 · 字数为原文统计")


def v_trend(q, sid):
    """逐调用上下文演化：纯 CSS 色带柱 + SVG 折线 + 数值表，零 JavaScript。"""
    d = _T.STORE.get(sid)
    g = _T.qstr(q, "g", "call")
    if g not in ("call", "turn"):
        g = "call"
    mode = _T.qstr(q, "mode", "total")
    if mode not in ("total", "delta"):
        mode = "total"
    p = _T.qint(q, "p")
    rows, mx, mxd = _T.trend_rows(d, g)
    p = _T.clamp_p(q, len(rows), _T.PAGE_CALLS)
    shown = rows[p * _T.PAGE_CALLS:(p + 1) * _T.PAGE_CALLS]
    base = "/s/%s/trend" % sid
    crumbs = [("索引", "/"), (d["title"][:24], "/s/%s" % sid), ("上下文趋势", "")]

    def switch(key, val, lab):
        cur = {"g": g, "mode": mode}
        cur[key] = val
        return '<a class="btn %s" href="%s">%s</a>' % (
            "on" if (g if key == "g" else mode) == val else "",
            _T.esc(base + "?" + urlencode(cur)), lab)

    body = ('<div class="tabs">%s%s<span class="fine" style="align-self:center;margin-left:8px">模式</span>%s%s</div>' %
            (switch("g", "call", "按调用"), switch("g", "turn", "按轮"),
             switch("mode", "total", "累计组成"), switch("mode", "delta", "净变化")))
    body += _T.kpi([("采样点", _T.nfmt(len(rows))),
                 ("最大可见字", _T.nfmt(mx)),
                 ("最大单步变化", _T.nfmt(mxd)),
                 ("冷启动断点", _T.nfmt(len(d["cold"])))])
    body += ('<div class="note">每根柱表示一次%s的<b>可见上下文</b>（字数按原文统计）。'
             '累计模式展示各类内容组成，净变化模式显示字数增减；'
             '细折线表示缓存命中率。悬停可看数值，点击柱状图直达对应调用的块清单；'
             '顶部 ● 标记冷启动调用，✂ 标记上下文压缩。</div>' %
             ("模型调用" if g == "call" else "轮（取该轮末次调用）"))
    body += '<div class="legend">' + "".join(
        '<span><b style="background:%s"></b>%s</span>' % (_T.PALETTE[k], _T.esc(_T.TYPES[k]))
        for k in _T.ORDER) + '<span><b style="background:var(--fg);opacity:.45"></b>命中率折线</span></div>'
    # 一根柱 = 一个 <i> + 一条 linear-gradient；网格线交给 .trend 的背景，刻度只输出文字。
    # 纵轴按「本页」重标定：全局峰值常出现在很后面的调用，若用它归一化，
    # 前几页的柱子会被压成底部一条边，看不出构成。KPI 仍保留全局峰值。
    if mode == "total":
        scale = max((r["chars"] for r in shown), default=1) or 1
    else:
        scale = max((abs(r["delta"]["chars"]) for r in shown), default=1) or 1
    ticks = "".join('<span>%s</span>' % _T.kh(scale * f) for f in (1, .75, .5, .25, 0))
    body += '<div class="chart"><div class="chart-y">%s</div><div class="trend">' % ticks
    for r in shown:
        if mode == "total":
            h = r["chars"] / scale * 100
            extra = _T.gradient_segments(r)
            tip = "#%d · %s 字 · 命中 %.1f%%" % (
                r["seq"], _T.nfmt(r["chars"]), r["rate"] * 100)
        else:
            dv = r["delta"]["chars"]
            h = abs(dv) / scale * 100 if dv else 0
            extra = "background:%s" % ("var(--accent)" if dv >= 0 else "var(--neg2)")
            tip = "#%d · Δ %s%s 字" % (
                r["seq"], "+" if dv >= 0 else "-", _T.nfmt(abs(dv)))
        segs = '<i style="height:%.3f%%;%s"></i>' % (max(h, .6), extra)
        mark = ""
        if r.get("compact"):
            mark = '<span class="mk c">✂</span>'
            tip += " · 此处发生上下文压缩"
        elif r["cold"]:
            mark = '<span class="mk">●</span>'
        body += '<a href="%s" title="%s">%s%s</a>' % (_T.esc(r["href"]), _T.esc(tip), segs, mark)
    body += _T.trend_overlay(shown) + '</div></div>'
    # 积分列只在有积分的会话里出现（WorkBuddy）；其他平台不摆一列 0.00。
    show_cr = any((r.get("credit") or 0) > 0 for r in rows)
    body += ('<div class="trow hd"><span>#调用</span><span>轮</span><span>块数</span>'
             '<span class="num">可见字</span><span class="num">Δ 字</span>'
             '<span class="num">命中</span>'
             + ('<span class="num">积分</span><span class="num">Δ 积分</span>' if show_cr else "")
             + '</div>')
    for r in shown:
        dv, dc = r["delta"]["chars"], r["delta"]["credit"]
        row = ('<a class="trow" href="%s" style="text-decoration:none;color:inherit">'
               '<span>#%d%s</span><span>%d</span><span>%s</span>'
               '<span class="num">%s</span>'
               '<span class="num" style="color:%s">%s%s</span>'
               '<span class="num">%.1f%%</span>' %
               (_T.esc(r["href"]), r["seq"],
                " ◆" if r.get("compact") else (" ●" if r["cold"] else ""), r["turn"],
                _T.nfmt(r["blocks"]), _T.nfmt(r["chars"]),
                "var(--accent)" if dv >= 0 else "var(--neg)",
                "+" if dv >= 0 else "-", _T.nfmt(abs(dv)),
                r["rate"] * 100))
        if show_cr:
            row += ('<span class="num">%.2f</span><span class="num">%s%.2f</span>' %
                    (r["credit"], "+" if dc >= 0 else "", dc))
        body += row + '</a>'
    body += _T.pager(base, q, p, _T.PAGE_CALLS, len(rows),
                  "次调用" if g == "call" else "轮")
    return _T.page("上下文趋势", crumbs, body, sub="逐调用演化 · 累计组成与净变化")


def v_compact(q, sid):
    """压缩事件校验页：把真实账单与修正前/后统计并列，供人工核对。"""
    d = _T.STORE.get(sid)
    st = d["stats"]
    rows = _T.compact_rows(d)
    crumbs = [("索引", "/"), (d["title"][:30], "/s/%s" % sid), ("压缩事件", "")]
    body = _T.kpi([("压缩次数", _T.nfmt(len(rows))),
                ("归档原文", _T.nfmt(st["chars"]) + " 字"),
                ("可见峰值", _T.nfmt(st["visible_peak"]) + " 字"),
                ("末次可见", _T.nfmt(st["visible_last"]) + " 字"),
                ("已退役历史", _T.nfmt(st["retired_chars"]) + " 字"),
                ("真实累计输入", _T.nfmt(st["pin"]) + " token")] +
               ([("真实累计积分", "%.2f" % st["credit"])] if st["credit"] > 0 else []))
    if history.coverage(d["s"]) != "visible_range":
        body += '<p class="note">仅展示日志中的压缩标记。此来源无法还原压缩后保留的块。</p>'
        body += "".join("<p>%s · 压缩前最后一个块 #%d</p>" % (_T.fmt_ts(r["ts"]), r["after_idx"])
                        for r in rows if r.get("marker_only"))
        return _T.page("压缩事件", crumbs, body, sub=d["title"][:30])
    body += ('<div class="note"><b>指标说明</b>：上下文压缩将历史内容替换为摘要块，'
             '使得后续调用的实际输入 token 回落。'
             '此处展示压缩前后可见字数与实际账单的变化对照；'
             '点击对应调用可查看当次实际携带的块清单。</div>')
    if not rows:
        body += '<p class="none">这个会话没有发生过上下文压缩，所有可见区间都是 [0, ctxN)。</p>'
        return _T.page("压缩事件", crumbs, body, sub="%s · 未发生压缩" % d["title"][:30])
    bad = [r["n"] for r in rows if r.get("consistent") is False]
    body += ('<div class="%s"><b>方向自检：%d / %d 个压缩点一致</b>%s。'
             '一致 = 修正后可见字数与真实输入 token 同号变化（单位不同，只比方向，不比幅度）。</div>' %
             ("note" if not bad else "warn", len(rows) - len(bad), len(rows),
              "" if not bad else "；不一致的第 %s 个事件需人工复核" % ",".join(map(str, bad))))

    for r in rows:
        t = _T.fmt_ts(r["ts"])
        body += ('<h2>压缩 #%d <small>%s · %s · 摘要块 #%d / %s 字</small></h2>' %
                 (r["n"], _T.esc(t), _T.esc(r["kind"]), r["at_block"], _T.nfmt(r["summary_chars"])))
        if r.get("superseded"):
            body += ('<div class="warn">紧随其后又有一次压缩，这份摘要立刻被覆盖，'
                     '中间没有发生任何模型调用，因此下面两处的对照数字相同 —— '
                     '是真实的连续压缩，不是重复计算。</div>')
        body += ('<div class="tabs"><a class="btn" href="%s">看摘要块全文</a>' %
                 _T.esc(r["block_href"]) +
                 (('<a class="btn" href="/s/%s/c/%d">压缩前调用 #%d</a>' %
                   (_T.esc(sid), r["before_seq"], r["before_seq"])) if r["before_seq"] else "") +
                 (('<a class="btn" href="/s/%s/c/%d">压缩后调用 #%d</a>' %
                   (_T.esc(sid), r["after_seq"], r["after_seq"])) if r["after_seq"] else "") +
                 '<a class="btn" href="/s/%s/trend">看趋势断崖</a></div>' % _T.esc(sid))
        body += ('<div class="trow hd" style="grid-template-columns:150px 1fr 1fr 1fr">'
                 '<span>指标</span><span>压缩前</span><span>压缩后</span><span>变化</span></div>')
        def line(label, bv, av, pct, good):
            return ('<div class="trow" style="grid-template-columns:150px 1fr 1fr 1fr">'
                    '<span>%s</span><span class="num">%s</span><span class="num">%s</span>'
                    '<span class="num" style="color:%s">%s</span></div>' %
                    (label, bv, av, "var(--accent)" if good else "var(--neg)", pct))
        if r["before"] and r["after"]:
            b, a = r["before"], r["after"]
            body += line("真实输入 token（接口原值）", _T.nfmt(b["pin"]), _T.nfmt(a["pin"]),
                         "%+.0f%%" % r["pin_delta_pct"], True)
            body += line("真实缓存命中率", "%.1f%%" % (b["rate"] * 100),
                         "%.1f%%" % (a["rate"] * 100),
                         "%+.0f pp" % ((a["rate"] - b["rate"]) * 100), True)
            body += line("真实积分 credit", "%.2f" % b["credit"], "%.2f" % a["credit"],
                         "%+.2f" % (a["credit"] - b["credit"]), a["credit"] <= b["credit"])
            body += line("修正前 可见字数（旧口径）", _T.nfmt(b["chars_old"]), _T.nfmt(a["chars_old"]),
                         "%+.0f%%" % r["chars_old_delta_pct"], False)
            body += line("修正后 可见字数 [vf,ctxN)", _T.nfmt(b["chars_new"]), _T.nfmt(a["chars_new"]),
                         "%+.0f%%" % r["chars_new_delta_pct"], True)
        else:
            body += '<p class="none">压缩点附近没有带 usage 的调用，无法比对。</p>'
    body += ('<h2>说明与边界</h2><div class="note">'
             '压缩是 WorkBuddy 客户端行为，本工具只读 jsonl，'
             '通过 <code>providerData.isCompacted</code> 标记识别，不猜文本。'
             '旧块<b>没有删除</b>，仍可全文检索与查看，只是不再计入后续调用。'
             '可见字数是字符数、真实输入是 token，两者不可换算，'
             '本页只校验变化方向。缓存边界（命中/未命中切分）仍是估算：'
             '接口只给命中总数，不给切分位置。</div>')
    return _T.page("压缩事件", crumbs, body,
                sub="%s · %d 次压缩 · 真实账单与统计口径对照" % (d["title"][:30], len(rows)))


def v_stats(q):
    t0 = _T.time.time()
    src, ws = _T.qstr(q, "src").strip(), _T.qstr(q, "ws").strip()
    dfrom, dto, error = analytics._parse_date_filter(q)
    base = {k: v for k, v in (("src", src), ("ws", ws)) if v}
    public_only = _T.qstr(q, "public") == "1"
    if public_only:
        base["public"] = "1"
    if error:
        dfrom = _T._norm_date(_T.qstr(q, "from"))
        dto = _T._norm_date(_T.qstr(q, "to"))
    bar = '<div class="timebar">%s</div>' % _search_time_controls(
        q, "/stats", base, dfrom, dto, group_name="stats-cal")
    if error:
        msg = "起始日期不能晚于结束日期" if dfrom and dto else "日期格式应为 YYYY-MM-DD"
        return _T.page("全局统计", [("索引", "/"), ("全局统计", "")],
                       '<div class="warn">%s，请重新选择日期。</div>' % msg, timebar=bar)
    keep = (("ws", ws), ("from", dfrom), ("to", dto))
    selected = {k: v for k, v in (("src", src), *keep) if v}
    query = "?" + urlencode(selected) if selected else ""
    if public_only:
        keep += (("public", "1"),)
        selected["public"] = "1"
    if dfrom or dto:
        selected["time_by"] = "mtime"
    back = "/?" + urlencode(selected) if selected else "/"
    ss_all = _T.STORE.sessions()
    ss, tag = analytics.stats_scope(ss_all, src, ws, dfrom, dto)
    st = _T.global_stats(ss, tag=tag, base=ss_all)
    # 找一个「有压缩事件」的会话做示例链接。这里必须只看摘要：以前是
    # STORE.get(s["id"])["compacts"] —— 预热改成只产摘要后，那等于把全库
    # 逐个现解析（实测 /stats 首刷因此从 30 ms 涨到 2.46 s）。
    compact_sid = ""
    for s in ss:
        dg = s.get("digest") or _T.STORE.digest(s["id"])
        if dg and dg["compactions"]:
            compact_sid = s["id"]
            break
    ms = int((_T.time.time() - t0) * 1000)
    # 成本构成：命中率 96% 看着很健康，但缓存读便宜×量极大时仍是主要开销，
    # 只给一个总数会误导「没什么可优化」。三段各占百分比直接摆出来。
    _c = st["cost"] or 1.0
    split_txt = "缓存 %.0f%% · 未命中 %.0f%% · 输出 %.0f%%" % (
        st["cost_cache"] / _c * 100, st["cost_fresh"] / _c * 100,
        st["cost_out"] / _c * 100)
    body = _T.kpi([("会话", _T.nfmt(st["sessions"])), ("工作区", _T.nfmt(st["workspaces"])),
                ("模型调用", _T.nfmt(st["calls"])), ("对话轮次", _T.nfmt(st["turns"])),
                ("上下文块", _T.nfmt(st["blocks"])), ("归档原文", _T.nfmt(st["chars"]) + " 字"),
                ("可见峰值合计", _T.nfmt(st["visible_peak_sum"]) + " 字"),
                ("压缩次数", _T.nfmt(st["compactions"])),
                ("累计输入 token", _T.nfmt(st["pin"])), ("缓存命中率", "%.1f%%" % (st["rate"] * 100)),
                ("未命中 token", _T.nfmt(st["miss"])), ("输出 token", _T.nfmt(st["pout"]))] +
               ([("累计积分", "%.2f" % st["credit"]),
                 ("积分/万未命中", "%.3f" % st["unit_miss"])] if st["credit"] > 0 else []) +
               [("按刊例估算", "¥%.2f" % st["cost"]),
                ("估算/万未命中", "¥%.3f" % st["unit_cost_miss"]),
                ("成本构成", split_txt)], animate_values=True)
    ss_pub = ss_all
    scope = _T.PUBLIC_VIEW.get()
    if scope is not None and not public_only:
        full = _T.STORE.sessions(all_sessions=True)
        selected_full, _ = analytics.stats_scope(full, src, ws, dfrom, dto)
        private = [s for s in selected_full if scope["rules"].enabled(s)]
        if private:
            body += ('<h2>隐私会话统计</h2>' +
                     _T.kpi([("隐私会话", _T.nfmt(len(private)))] + privacy_stats(private)))
        ss_all = full
    # 两张卡片内容都偏窄，各占整行时右边大片留白；并排成左右两栏（窄屏回落单列）。
    body += ('<div class="viz2">' + _T.compose_bar(st["compose"]) +
             _T._activity_heatmap_cached(ss_pub, ss, src=tag) + '</div>')
    body += ('<div class="note"><b>统计说明</b>：耗时 %d ms，覆盖 %d 个会话。'
             '<b>归档原文</b>为全量上下文块字符数汇总（包含保留供检索的历史块）；'
             '<b>可见峰值合计</b>为各会话单次请求可见上下文峰值之和%s。</div>' %
             (ms, st["sessions"],
              ('，<a href="/s/%s/compact">可在压缩事件页查看明细</a>' % _T.esc(compact_sid))
              if compact_sid else ''))
    body += _T.tool_attrib(st["tools"])
    body += '<h2>最贵的 20 次调用 <small>按刊例价估算 · 非账单</small></h2>'
    for x in st["top_calls"]:
        body += ('<a class="row bad" href="/s/%s/c/%d" style="--cols:64px 1fr 104px 84px 84px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">输入 %s</span><span class="num">命中 %.1f%%</span>'
                 '<span class="num credit">¥%.3f</span></a>' %
                 (_T.esc(x["sid"]), x["seq"], x["seq"], _T.esc(x["ws"]), _T.esc(x["tool"] or "最终回答"),
                  _T.nfmt(x["pin"]), x["rate"] * 100, x["cost"]))
    body += '<h2>最大的 20 个上下文块 <small>点进去分片看全文</small></h2>'
    for x in st["top_blocks"]:
        body += ('<a class="row" href="/s/%s/b/%d" style="--cols:64px 1fr 110px 76px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">%s 字</span><span class="num" style="color:var(--link-h)">全文 →</span></a>' %
                 (_T.esc(x["sid"]), x["idx"], x["idx"], _T.esc(_T.TYPES.get(x["kind"], x["kind"])),
                  _T.esc(x["label"]), _T.nfmt(x["chars"])))
    body += ('<h2>成本最高的 20 个块 <small>≈ 估算 token × 被携带次数 · '
             '不是真实账单，只衡量重复携带量</small></h2>')
    for x in st["costly_blocks"]:
        body += ('<a class="row bad" href="/s/%s/b/%d" '
                 'style="--cols:64px 1fr 106px 82px 92px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">≈ %s token</span><span class="num">× %s 次</span>'
                 '<span class="num credit">≈ %s</span></a>' %
                 (_T.esc(x["sid"]), x["idx"], x["idx"], _T.esc(_T.TYPES.get(x["kind"], x["kind"])),
                  _T.esc(x["label"]), _T.nfmt(x["est"]), _T.nfmt(x["users"]), _T.kh(x["cost"])))
    body += '<h2>缓存冷启动断点 <small>共 %d 次；按当次输入量排序，列前 30</small></h2>' % len(st["cold"])
    for x in st["cold"][:30]:
        ts = _T.fmt_ts(x["ts"], "%m-%d %H:%M", "?")
        body += ('<a class="row bad" href="/s/%s/c/%d" style="--cols:64px 1fr 104px 84px 84px 66px">'
                 '<span class="idx">#%d</span><span class="grow">%s · %s</span>'
                 '<span class="num">输入 %s</span><span class="num">命中 %.1f%%</span>'
                  '<span class="num credit">%s</span><span class="num">%s</span></a>' %
                  (_T.esc(x["sid"]), x["seq"], x["seq"], _T.esc(x["ws"]), _T.esc(x["sid"][:8]),
                   _T.nfmt(x["pin"]), x["rate"] * 100,
                   _T.money_label(x["credit"], x.get("cost")), ts))
    body += ('<div class="tabs"><a class="btn" href="/api/stats%s">同一份数据的 JSON</a>'
             '<a class="btn" href="%s">← 回索引</a></div>' % (_T.esc(query), _T.esc(back)))
    label = "按修改日筛选整段会话 · 活动日历按所选会话的实际调用日显示"
    if public_only:
        label = "仅公开会话 · " + label
    if ws:
        label += " · 工作区 " + ws
    return _T.page("全局统计", [("索引", back), ("全局统计", "")], body,
                sub=label, timebar=bar, topbar=_T.plat_switch(ss_all, src, "/stats", keep=keep))


def v_rank(q):
    what = _T.qstr(q, "what", "block")
    if what not in _T.RANK_WHAT:
        what = "block"
    sorts = _T.RANK_SORT[what]
    sort = _T.qstr(q, "sort", sorts[0])
    if sort not in sorts:
        sort = sorts[0]          # 白名单：非法值一律回落，不拼进 HTML / 排序键
    # 方向白名单：只有 asc 例外，其余（含非法值）一律按降序——默认语义不变
    order = "asc" if _T.qstr(q, "order", "") == "asc" else "desc"
    asc = order == "asc"

    src = _T.qstr(q, "src")

    # ---- 筛选：种类多选（块类型 / 模型归一键）+ 时间闭区间 + 压缩摘要开关 ----
    # k 可以是单个值，也可以是逗号分隔的多个值；单值 URL 与旧版完全兼容。
    valid_kinds = (list(_T.ORDER) if what == "block"
                   else sorted(_T.model_display_map()))
    picked = set(x for x in _T.qstr(q, "k", "").split(",") if x in valid_kinds)
    kinds = [x for x in valid_kinds if x in picked]   # 按规范顺序输出，URL 稳定
    kind = ",".join(kinds)
    show_compact = _T.qstr(q, "cx", "") == "1"

    def _norm_date(s):
        s = (s or "").strip()
        if not s:
            return ""
        try:
            return datetime.datetime.strptime(s, "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            return ""

    dfrom = _norm_date(_T.qstr(q, "from", ""))
    dto = _norm_date(_T.qstr(q, "to", ""))

    size = _T.PAGE_BLOCKS
    raw_p = _T.qint(q, "p", 0, 0)
    shown, total, zero_rows, agg = _T.rank_page(
        what, sort, order, kind, dfrom, dto,
        (what == "block" and not show_compact), src, raw_p * size, size)
    zero_txt = ('正序视图把 <b>%s</b> 行用量为 0 的对象排到了末尾。'
                % _T.nfmt(zero_rows)) if zero_rows else ""
    p = _T.clamp_p(q, total, size)
    if p != raw_p:
        shown, total, zero_rows, agg = _T.rank_page(
            what, sort, order, kind, dfrom, dto,
            (what == "block" and not show_compact), src, p * size, size)
    mx = agg["mx"]

    filt = {}
    if src:
        filt["src"] = src
    if kind:
        filt["k"] = kind
    if dfrom:
        filt["from"] = dfrom
    if dto:
        filt["to"] = dto
    if show_compact and what == "block":
        filt["cx"] = "1"

    def url(what_, sort_, extra=None, order_=None):
        d = {"what": what_, "sort": sort_}
        if extra:
            d.update(extra)
        # 默认降序不写进 URL，旧链接与默认语义保持一字不差
        if (order if order_ is None else order_) == "asc":
            d["order"] = "asc"
        return _T.esc("/rank?" + urlencode(d))

    def tab_obj(k2):
        # 切换对象时丢掉对象专属的种类，保留时间范围与当前方向，
        # 排序回到新对象默认键
        d = {a: b for a, b in filt.items() if a != "k"}
        return url(k2, _T.RANK_SORT[k2][0], d)

    def tab_sort(sk):
        # 点当前字段＝翻转方向；点其他字段＝换字段并保留当前方向
        if sk == sort:
            return url(what, sk, filt, "desc" if asc else "asc")
        return url(what, sk, filt)

    def sort_tabs(opts):
        """排序标签：当前项带箭头，点了翻转方向；其余项只换字段。"""
        out = []
        for k, lab in opts:
            cur = k == sort
            if cur:
                tip = "当前按" + lab + ("正序" if asc else "降序") + \
                      "，点击切换到" + ("降序" if asc else "正序")
            else:
                tip = "按" + lab + "排序"
            out.append('<a class="btn %s" href="%s" title="%s">%s%s</a>' %
                       ("on" if cur else "", tab_sort(k), _T.esc(tip),
                        lab, (" ↑" if asc else " ↓") if cur else ""))
        return "".join(out)

    def tabs(opts, cur, href_fn):
        return "".join('<a class="btn %s" href="%s">%s</a>' %
                       ("on" if v == cur else "", href_fn(v), lab)
                       for v, lab in opts)

    if what == "block":
        kind_opts = [("", "全部种类")] + [(x, _T.TYPES[x]) for x in _T.ORDER]
        kind_label = "种类"
    else:
        kind_opts = ([("", "全部模型")] +
                     sorted(((a, b) for a, b in _T.model_display_map().items()),
                            key=lambda x: x[1].lower()))
        kind_label = "模型"

    def kind_url(val):
        # 多选：点一次把该类加入集合，再点一次移出；「全部种类」清空集合。
        # 仍是纯链接，零脚本；时间范围、压缩摘要开关、排序都原样保留。
        d = {a: b for a, b in filt.items() if a != "k"}
        cur = set(kinds)
        if not val:
            cur.clear()
        elif val in cur:
            cur.discard(val)
        else:
            cur.add(val)
        ks = ",".join(x for x in valid_kinds if x in cur)
        if ks:
            d["k"] = ks
        return url(what, sort, d)

    if not kinds:
        cur_kind = kind_opts[0][1]
    elif len(kinds) == 1:
        cur_kind = next((lab for v, lab in kind_opts if v == kinds[0]), kinds[0])
    else:
        cur_kind = ("已选 %d 类" if what == "block" else "已选 %d 个模型") % len(kinds)
    kind_menu = "".join(
        '<a class="%s" href="%s">%s</a>' %
        ("on" if ((not v and not kinds) or (v and v in kinds)) else "",
         kind_url(v), _T.esc(lab))
        for v, lab in kind_opts)
    # 原生 <select> 的弹层由浏览器绘制，黑色直角边框无法用 CSS 去掉；
    # 改成 details + 链接菜单：零脚本，圆角 / 阴影 / 选中态完全可控。
    pick_html = ('<details class="pick"><summary>%s</summary>'
                 '<div class="pickmenu">%s</div></details>' %
                 (_T.esc(cur_kind), kind_menu))
    # 自绘日历：原生 <input type=date> 的日历弹层同样由浏览器绘制，那圈
    # 直角黑边在浏览器 UI 层，color-scheme 只能改配色、改不掉边框。改成
    # details + 链接日历，零脚本；每个日期都是带完整筛选条件的链接。
    today = datetime.date.today()
    cal_raw = _T.qstr(q, "cal", "")
    cal_field = _T.qstr(q, "calfield", "")
    if cal_field not in ("from", "to"):
        cal_field = ""
    try:
        cy, cm = (int(x) for x in cal_raw.split("-")[:2])
        if not 1970 <= cy <= 2999:
            raise ValueError
        datetime.date(cy, cm, 1)
    except (ValueError, TypeError):
        cy, cm = today.year, today.month
    first_wd = datetime.date(cy, cm, 1).weekday()          # 周一 = 0
    days_in = (datetime.date(cy + (cm == 12), cm % 12 + 1, 1)
               - datetime.timedelta(days=1)).day
    prev_last = (datetime.date(cy, cm, 1) - datetime.timedelta(days=1)).day
    prev_ym = "%04d-%02d" % (cy - (cm == 1), 12 if cm == 1 else cm - 1)
    next_ym = "%04d-%02d" % (cy + (cm == 12), 1 if cm == 12 else cm + 1)
    prev_y = "%04d-%02d" % (cy - 1, cm)
    next_y = "%04d-%02d" % (cy + 1, cm)

    def date_href(field, val):
        d = dict(filt)
        if val:
            d[field] = val
        else:
            d.pop(field, None)
        return url(what, sort, d)

    def cal_href(ym, field):
        d = dict(filt)
        d["cal"] = ym
        d["calfield"] = field
        return url(what, sort, d)

    def date_pick(field, label, cur):
        cells = ['<span class="cald out">%d</span>' % (prev_last - first_wd + 1 + i)
                 for i in range(first_wd)]
        for day in range(1, days_in + 1):
            ds = "%04d-%02d-%02d" % (cy, cm, day)
            cls = "cald"
            if ds == cur:
                cls += " on"
            if ds == today.isoformat():
                cls += " today"
            cells.append('<a class="%s" href="%s">%d</a>' %
                         (cls, date_href(field, ds), day))
        tail = (7 - len(cells) % 7) % 7
        cells.extend('<span class="cald out">%d</span>' % i
                     for i in range(1, tail + 1))
        week = "".join('<span class="calw">%s</span>' % w for w in "一二三四五六日")
        # 切月份是链接跳转；带 cal/calfield 回来时让对应弹层保持展开，
        # 连点几个月不用反复打开。
        opened = " open" if (cal_field == field and cal_raw) else ""
        return ('<details name="rank-cal" class="datepick"%s><summary>%s</summary>'
                '<div class="calpop">'
                '<div class="calhd"><a href="%s" aria-label="上一年">«</a>'
                '<a href="%s" aria-label="上个月">‹</a>'
                '<b>%d 年 %d 月</b><a href="%s" aria-label="下个月">›</a>'
                '<a href="%s" aria-label="下一年">»</a></div>'
                '<div class="calgrid">%s%s</div>'
                '<div class="calft"><a href="%s">今天</a><a href="%s">清除</a></div>'
                '</div></details>' %
                (opened, _T.esc(cur or label),
                 cal_href(prev_y, field), cal_href(prev_ym, field),
                 cy, cm,
                 cal_href(next_ym, field), cal_href(next_y, field),
                 week, "".join(cells),
                 date_href(field, today.isoformat()), date_href(field, "")))

    # 压缩摘要开关：默认排除，避免几十万字的历史摘要霸占 token 排行前几名。
    # 同样是纯链接，cx=1 时把开关状态塞进 filt，翻页 / 排序 / 日历都不丢。
    cx_html, cx_hidden = "", ""
    if what == "block":
        d = dict(filt)
        if show_compact:
            d.pop("cx", None)
        else:
            d["cx"] = "1"
        cx_href = url(what, sort, d)
        cx_html = ('<a class="btn %s" href="%s" '
                   'title="上下文压缩产生的历史摘要，单块可达几十万字">%s</a>' %
                   ("on" if show_compact else "", cx_href,
                    "隐藏压缩摘要" if show_compact else "显示压缩摘要"))
        if show_compact:
            cx_hidden = '<input type="hidden" name="cx" value="1">'

    src_hidden = ('<input type="hidden" name="src" value="%s">' % _T.esc(src)) if src else ""
    order_hidden = '<input type="hidden" name="order" value="asc">' if asc else ""
    clear_d = {"what": what, "sort": sort}
    if asc:
        clear_d["order"] = "asc"
    if src:
        clear_d["src"] = src
    filt_html = ('<form class="searchbox" method="get" action="/rank">'
                 '<input type="hidden" name="what" value="%s">'
                 '<input type="hidden" name="sort" value="%s">%s'
                 '%s'
                 '<input type="hidden" name="k" value="%s">%s'
                 '<input type="hidden" name="from" value="%s">'
                 '<input type="hidden" name="to" value="%s">'
                 '<span class="sb-tools">'
                 '<b class="sb-lab">%s</b>%s'
                 '<b class="sb-lab">时间</b>'
                 '%s<span class="sb-sep">至</span>%s%s'
                 '</span>'
                 '<span class="sb-main"><button type="submit">筛选</button>'
                 '<a class="btn" href="%s">清空</a></span></form>' %
                 (_T.esc(what), _T.esc(sort), order_hidden, src_hidden,
                  _T.esc(kind), cx_hidden, _T.esc(dfrom), _T.esc(dto),
                  _T.esc(kind_label), pick_html,
                  date_pick("from", "起始日期", dfrom),
                  date_pick("to", "结束日期", dto), cx_html,
                  _T.esc("/rank?" + urlencode(clear_d))))
    n_label = (("筛选后块数" if filt else "块总数") if what == "block"
               else ("筛选后调用数" if filt else "调用总数"))
    pager_q = {"what": [what], "sort": [sort]}
    if asc:
        pager_q["order"] = ["asc"]
    for a, b in filt.items():
        pager_q[a] = [b]

    # 筛选栏放最上面：自绘日历向下展开约 300px，若夹在 KPI / 说明 / 两行
    # tabs 之后，弹层会越过视口底部，末行与「今天 / 清除」被截掉。
    body = filt_html

    if what == "block":
        arch, carried, uses = agg["a"], agg["b"], agg["c"]
        body += _T.kpi([(n_label, _T.nfmt(total)),
                    ("归档 token 合计", "≈ " + _T.kh(arch)),
                    ("承载 token 合计", "≈ " + _T.kh(carried)),
                    ("被携带合计", _T.nfmt(uses)),
                    ("当前排序", {"token": "块 token", "count": "被携带次数",
                                 "product": "token × 次数"}[sort] +
                                 (" ↑" if asc else " ↓"))])
        body += ('<div class="note"><b>统计说明</b>：展示各上下文块的独立明细。'
                 '<b>块 token</b> 为原文估算量；<b>被携带</b>为被后续请求带入上下文的次数；'
                 '<b>乘积</b> = 块 token × 被携带次数。支持按种类与写入时间筛选；'
                 '默认已过滤上下文压缩摘要块，可通过开关纳入。' + zero_txt + '</div>')
        body += ('<div class="tabs"><b>对象</b>%s</div>' %
                 tabs((("block", "上下文块"), ("call", "调用")), what, tab_obj))
        body += ('<div class="tabs"><b>排序</b>%s</div>' %
                 sort_tabs((("token", "按块 token"), ("count", "按被携带次数"),
                            ("product", "按乘积"))))
        if not total:
            body += '<div class="note">没有匹配当前筛选条件的块，换个种类或时间范围试试。</div>'
        else:
            cols = "52px 1fr 150px 118px 84px 76px 92px 48px"
            body += ('<div class="row" style="--cols:%s">'
                     '<span class="idx">#</span><span class="grow">块</span>'
                     '<span>来源会话</span><span>写入时间</span>'
                     '<span class="num">块 token</span><span class="num">被携带</span>'
                     '<span class="num">乘积</span><span class="num">占比</span></div>' % cols)
            for n, r in enumerate(shown, p * size + 1):
                sid, title, i, b, est, u, _day = r[:7]
                body += ('<div class="row" style="--cols:%s">'
                         '<span class="idx">#%d</span>'
                         '<span class="grow"><a href="/s/%s/b/%d">'
                         '%s'
                         '<b style="font-weight:500">%s</b></a>%s</span>'
                         '<span><a href="/s/%s" title="%s">%s</a></span>'
                         '<span>%s</span>'
                         '<span class="num">≈ %s</span><span class="num">%s</span>'
                         '<span class="num credit">%s</span>'
                         '<span class="num">%.0f%%</span></div>' %
                         (cols, n, _T.esc(sid), i, _T.type_chip(b["k"]),
                          _T.esc(b["l"]), _T.G.cmd_html(b, 72),
                          _T.esc(sid), _T.esc(title), _T.esc(title[:26]),
                          _T.esc(_T.fmt_ts(b.get("ts"), "%Y-%m-%d %H:%M", "时间未知")),
                          _T.kh(est), _T.nfmt(u), _T.kh(est * u),
                          _T.rank_metric(what, sort, r) / mx * 100))
            body += _T.pager("/rank", pager_q, p, size, total, "块")
        sub = "逐块排行 · 支持按种类与时间筛选 · 按 token、被携带次数或乘积排序，可切换正序 / 倒序"
    else:
        tok_total, tin, tout = agg["a"], agg["b"], agg["c"]
        body += _T.kpi([(n_label, _T.nfmt(total)),
                    ("token 合计", _T.kh(tok_total)),
                    ("输入 / 输出", "%s / %s" % (_T.kh(tin), _T.kh(tout))),
                    ("当前排序", {"token": "合计 token", "in": "输入 token",
                                 "out": "输出 token"}[sort] +
                                 (" ↑" if asc else " ↓"))])
        body += ('<div class="note"><b>统计说明</b>：展示各次模型调用的用量明细。'
                 'token 取自接口原始用量（输入 + 输出 = 合计）。'
                 '支持按模型与调用时间筛选，可在合计、输入、输出三个排序口径间切换。'
                 + zero_txt + '</div>')
        body += ('<div class="tabs"><b>对象</b>%s</div>' %
                 tabs((("block", "上下文块"), ("call", "调用")), what, tab_obj))
        body += ('<div class="tabs"><b>排序</b>%s</div>' %
                 sort_tabs((("token", "按合计"), ("in", "按输入"),
                            ("out", "按输出"))))
        if not total:
            body += '<div class="note">没有匹配当前筛选条件的调用，换个模型或时间范围试试。</div>'
        else:
            cols = "52px 1fr 150px 128px 82px 82px 92px 48px"
            body += ('<div class="row" style="--cols:%s">'
                     '<span class="idx">#</span><span class="grow">会话 · 轮次</span>'
                     '<span>模型</span><span>时间</span>'
                     '<span class="num">输入</span><span class="num">输出</span>'
                     '<span class="num">合计</span><span class="num">占比</span></div>' % cols)
            for n, r in enumerate(shown, p * size + 1):
                sid, title, c, _day, _canon = r[:5]
                body += ('<div class="row" style="--cols:%s">'
                         '<span class="idx">#%d</span>'
                         '<span class="grow"><a href="/s/%s" title="%s">%s</a> '
                         '<a href="/s/%s/c/%d">#%d</a></span>'
                         '<span>%s</span><span>%s</span>'
                         '<span class="num">%s</span><span class="num">%s</span>'
                         '<span class="num credit">%s</span>'
                         '<span class="num">%.0f%%</span></div>' %
                         (cols, n, _T.esc(sid), _T.esc(title), _T.esc(title[:34]),
                          _T.esc(sid), c["seq"], c["seq"],
                          _T.esc(c.get("model") or "—"),
                          _T.esc(_T.fmt_ts(c.get("ts"), "%Y-%m-%d %H:%M", "时间未知")),
                          _T.nfmt(c["pin"]), _T.nfmt(c["pout"]), _T.nfmt(c["pin"] + c["pout"]),
                          _T.rank_metric(what, sort, r) / mx * 100))
            body += _T.pager("/rank", pager_q, p, size, total, "次")
        sub = "逐调用排行 · 支持按模型与时间筛选 · 按合计、输入或输出 token 排序，可切换正序 / 倒序"

    body += ('<div class="tabs"><a class="btn" href="/stats">← 全局统计</a>'
             '<a class="btn" href="/">← 回索引</a></div>')
    topbar_keep = ([("what", what), ("sort", sort), ("order", "asc" if asc else "")] +
                   [(k, v) for k, v in filt.items() if k != "src"])
    return _T.page("筛选与排序", [("索引", "/"), ("筛选与排序", "")], body, sub=sub,
                topbar=_T.plat_switch(_T.STORE.sessions(), src, "/rank", keep=topbar_keep))


_PERF_ERR_MSG = {
    "forbid_dir": "缓存路径不能位于项目源码目录或会话只读数据目录内，请改选系统缓存目录或其它独立目录。",
    "bad_path": "缓存路径格式无效，请输入合法的目录或 .sqlite 文件路径。",
    "readonly_missing": "只读模式下目标缓存文件尚不存在：请先用「自动增量」或「手动同步」生成缓存后再切换为只读。",
    "foreign_db": "目标路径已存在非 Token 轨迹的数据库或文件，为防止误改或误删已拒绝写入；请改选空白文件名或独立目录。",
    "open_fail": "无法打开或初始化目标 SQLite 缓存文件，请检查目录写入权限或磁盘空间。",
    "readonly_sync": "当前处于严格只读模式，不能执行写盘同步；请先切换为「自动增量」或「手动同步」。",
    "cache_off": "磁盘索引缓存尚未开启，请先勾选开启并保存后再执行全库同步。",
    "bad_form": "提交的性能设置参数不合法，请重新确认后保存。",
}

_PERF_MODE_LABEL = {
    "auto": "自动增量",
    "lazy": "仅手动/刷新同步",
    "readonly": "严格只读复用",
}


def v_perf(q, can_manage=True):
    """更多性能选项与可选 SQLite 持久化索引缓存设置页（零脚本）。"""
    st = _T._IC.status()
    opts = _T._IC.options()
    mode = opts["mode"]
    def_path = _T._IC.default_cache_path()
    cur_path = opts["path"]
    sessions = _T.STORE.sessions(light_ok=True)
    n_sess = len(sessions)

    # 轻量线性图标（与页眉设置菜单同一套 1.6px 笔触风格）
    ic_zap = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>'
    ic_db = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/><path d="M3 12c0 1.66 4 3 9 3s9-1.34 9-3"/></svg>'
    ic_shield = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>'
    ic_layers = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>'
    ic_disk = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/></svg>'
    ic_wrench = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>'
    ic_term = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>'
    ic_scale = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>'
    ic_ok = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/></svg>'
    ic_err = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></svg>'

    banner = ""
    err_code = _T.qstr(q, "err")
    if err_code:
        banner = '<div class="perf-msg err">%s<span>%s</span></div>' % (
            ic_err, _T.esc(_PERF_ERR_MSG.get(err_code, "设置保存失败，请检查路径和权限后重试。")))
    elif _T.qstr(q, "saved") == "1":
        banner = ('<div class="perf-msg ok">%s<span>设置已应用到当前进程。'
                  '若已开启磁盘缓存并希望马上落盘，请点下方「立即同步当前全库到缓存」。</span></div>' % ic_ok)
    elif _T.qstr(q, "synced") == "1":
        banner = ('<div class="perf-msg ok">%s<span>全库同步完成：已写入本地摘要 %d 条、关键词索引 %d 个、'
                  '行位置 %d 个，缓存文件 %.1f KB。</span></div>'
                  % (ic_ok, st.get("local_cached", 0), st.get("ngram_sessions", 0),
                     st.get("line_prefixes", 0), st.get("size_kb", 0.0)))
    elif _T.qstr(q, "cleared") == "1":
        banner = ('<div class="perf-msg ok">%s<span>已关闭并删除磁盘缓存，恢复为纯内存零写盘模式，'
                  '原始会话记录不受影响。</span></div>' % ic_ok)

    if st["enabled"]:
        cache_state = "已开启 · %s" % _PERF_MODE_LABEL.get(mode, mode)
        cache_sub = ("只读复用，不写入磁盘" if mode == "readonly"
                     else "仅写入指定 SQLite 文件")
        cached_val = "%d / %d / %d" % (
            st.get("local_cached", 0), st.get("ngram_sessions", 0), st.get("line_prefixes", 0))
        cached_sub = "共 %d 个会话 · 摘要 / 倒排 / 行位置" % n_sess
        disk_cls = " is-accent"
    else:
        cache_state = "默认关闭"
        cache_sub = "纯内存运行 · 严格零写盘"
        cached_val = "%d 个会话" % n_sess
        cached_sub = "已启用 4 KB 预筛与增量更新"
        disk_cls = ""
    size_val = ("%.1f KB" % st.get("size_kb", 0.0)
                if st.get("file_exists") else "0 KB")
    size_sub = ("磁盘上存在缓存文件" if st.get("file_exists") else "未写入任何缓存文件")

    kpis = (
        '<div class="perf-kpis">'
        '<div class="perf-kpi%s"><div class="perf-kpi-top"><span class="kl">界面渲染加速</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '<div class="perf-kpi%s"><div class="perf-kpi-top"><span class="kl">磁盘索引缓存</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '<div class="perf-kpi"><div class="perf-kpi-top"><span class="kl">索引覆盖</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '<div class="perf-kpi"><div class="perf-kpi-top"><span class="kl">缓存占用</span><span class="ki">%s</span></div>'
        '<div class="kv">%s</div><div class="ks">%s</div></div>'
        '</div>'
        % (" is-ok" if _T.PERF_OPT else "", ic_zap,
           "已开启" if _T.PERF_OPT else "已关闭",
           "浏览器缓存样式 · 按需绘制" if _T.PERF_OPT else "单文件内联 HTML · 适合离线保存",
           disk_cls, ic_db, _T.esc(cache_state), _T.esc(cache_sub),
           ic_layers, _T.esc(cached_val), _T.esc(cached_sub),
           ic_disk, _T.esc(size_val), _T.esc(size_sub))
    )

    dis = "" if can_manage else " disabled"
    ro_note = ("" if can_manage else
               '<div class="note">为保护本机文件系统，性能与缓存路径仅允许通过本机地址 <code>127.0.0.1</code> 或 <code>localhost</code> 修改。</div>')

    def _chk(val):
        return " checked" if val else ""

    form_sections = (
        '<form class="perf-form" method="post" action="/perf">'
        # 分区 1：不写盘的内存与界面优化
        '<section class="perf-sec perf-sec-mem">'
        '<div class="perf-sec-hd">'
        '<div class="perf-sec-title"><span class="perf-ic">%s</span>'
        '<div><h2>纯内存与界面优化</h2>'
        '<div class="perf-sec-sub">不向磁盘写任何文件，默认开启，进程退出即释放。</div></div></div>'
        '<span class="perf-pill ok">零写盘 · 默认开启</span>'
        '</div>'
        '<div class="perf-sec-bd">'
        '<label class="perf-toggle-row">'
        '<div class="perf-toggle-copy">'
        '<b>界面渲染加速</b>'
        '<small>与页眉「性能优化」联动：样式表由浏览器本地复用，长列表滚动时按需绘制。需要离线保存单页 HTML 时可在设置菜单单次导出或关闭此项。</small>'
        '</div>'
        '<span class="perf-sw"><input type="checkbox" name="perf_opt" value="1"%s%s><span class="perf-sw-track"><i></i></span></span>'
        '</label>'
        '<label class="perf-toggle-row">'
        '<div class="perf-toggle-copy">'
        '<b>静态 CSS gzip 压缩</b>'
        '<small>开启时浏览器收到的样式表缩小约 4.3×，局域网或远程访问更快，常驻仅多占约 20 KB 内存；修改后会跨重启保留，恢复默认且未开磁盘缓存时不写任何配置文件。</small>'
        '</div>'
        '<input type="hidden" name="gzip_static_present" value="1">'
        '<span class="perf-sw"><input type="checkbox" name="gzip_static" value="1"%s%s><span class="perf-sw-track"><i></i></span></span>'
        '</label>'
        '<label class="perf-toggle-row">'
        '<div class="perf-toggle-copy">'
        '<b>跳过 Codex 子代理深索引 <span class="perf-tag off">默认关闭</span></b>'
        '<small>开启后 <code>codex-subagent</code> 与审查会话一样跳过后台摘要/Bloom 预建及默认跨会话检索；显式传 <code>sid</code> 或 <code>include_guardian=1</code> 仍可搜，<code>/stats</code> 沿用轻索引账单，单会话详情不受影响，修改后会在后台重建索引。</small>'
        '</div>'
        '<input type="hidden" name="skip_subagents_present" value="1">'
        '<span class="perf-sw"><input type="checkbox" name="skip_subagents" value="1"%s%s><span class="perf-sw-track"><i></i></span></span>'
        '</label>'
        '<div class="perf-builtin">'
        '<div class="perf-bi">%s<div><b>4 KB 关键词预筛</b>'
        '<span>跨会话搜索时先用位图排除无关历史，减少不必要的解压与读取。</span></div></div>'
        '<div class="perf-bi">%s<div><b>活跃会话增量更新</b>'
        '<span>工具栏「刷新」仅核对并重扫变动文件；需清空缓存全量重建时，请用设置菜单「重新扫描本地会话」。</span></div></div>'
        '</div>'
        '</div></section>'

        # 分区 2：可选落盘的 SQLite 持久化缓存
        '<section class="perf-sec perf-sec-disk">'
        '<div class="perf-sec-hd">'
        '<div class="perf-sec-title"><span class="perf-ic">%s</span>'
        '<div><h2>可选磁盘索引缓存</h2>'
        '<div class="perf-sec-sub">历史超过 200 个会话或频繁重启、检索时按需开启；仅写单个 SQLite 缓存库，绝不改动源文件。</div></div></div>'
        '<span class="perf-pill %s">%s</span>'
        '</div>'
        '<div class="perf-sec-bd">'
        '<label class="perf-toggle-row" for="cache-enabled">'
        '<div class="perf-toggle-copy">'
        '<b>启用磁盘索引缓存 <span class="perf-tag %s">%s</span></b>'
        '<small>将扫描结果保存在下方指定的缓存文件中，重启后免全量解析。随时可关闭并删除，零数据损失。</small>'
        '</div>'
        '<span class="perf-sw"><input id="cache-enabled" type="checkbox" name="cache_enabled" value="1"%s%s><span class="perf-sw-track"><i></i></span></span>'
        '</label>'
        '<div class="perf-disk-sub">'

        '<div><div class="perf-step-hd"><span class="perf-step-n">1</span>'
        '<label class="perf-lab" for="cache-path">缓存存放位置</label></div>'
        '<input class="perf-input" id="cache-path" name="cache_path" type="text" value="%s" placeholder="%s"%s>'
        '<div class="perf-hint">填写目录会自动创建 <code>index.sqlite</code>，留空用默认位置 <code>%s</code>。'
        '系统会自动拦截源码目录和会话数据目录，防止误写。</div></div>'

        '<div><div class="perf-step-hd"><span class="perf-step-n">2</span>'
        '<div class="perf-lab">写入时机</div></div>'
        '<div class="perf-radios">'
        '<label class="perf-radio"><input type="radio" name="update_mode" value="auto"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>自动增量</b><span class="perf-tag on">推荐</span></div>'
        '<span>只把新变动的会话写入缓存，未变历史不重复写盘。</span></div></label>'
        '<label class="perf-radio"><input type="radio" name="update_mode" value="lazy"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>仅手动 / 显式刷新更新</b></div>'
        '<span>日常浏览与增量刷新不写盘，仅点设置「重新扫描本地会话」或「立即同步」时落盘，最省 SSD。</span></div></label>'
        '<label class="perf-radio"><input type="radio" name="update_mode" value="readonly"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>严格只读复用</b></div>'
        '<span>以只读模式打开已有缓存，运行期不写盘，需先生成缓存。</span></div></label>'
        '</div></div>'

        '<div><div class="perf-step-hd"><span class="perf-step-n">3</span>'
        '<div class="perf-lab">缓存内容</div></div>'
        '<div class="perf-subchks">'
        '<label class="perf-subchk"><input type="checkbox" name="save_index" value="1"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>会话摘要与统计</b></div>'
        '<span>保存会话标题、统计与排行明细，重启后跳过全量解析。</span>'
        '<span class="perf-meta">冷启动快 5–15× · ~3–12 MB</span></div></label>'
        '<label class="perf-subchk"><input type="checkbox" name="save_lines" value="1"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>行位置索引</b></div>'
        '<span>记录对话块在文件中的位置，重启后首次搜索免全盘预扫。</span>'
        '<span class="perf-meta">仅存偏移数字 · ~1–3 MB</span></div></label>'
        '<label class="perf-subchk"><input type="checkbox" name="save_ngrams" value="1"%s%s>'
        '<div class="perf-opt-body"><div class="perf-opt-top"><b>关键词快速索引</b></div>'
        '<span>用 2–3 字短词哈希定位候选会话，大幅提速跨会话搜索；<b>不存原文</b>。</span>'
        '<span class="perf-meta">检索快 5–20× · ~6–18 MB</span></div></label>'
        '</div></div>'

        '</div></div></section>'

        '<div class="perf-savebar">'
        '<div class="perf-acts">'
        '<button class="btn on" type="submit"%s>保存并应用</button>'
        '<a class="btn" href="/">返回会话索引</a>'
        '</div>'
        '<span class="perf-save-note">修改立即生效；非默认选项或磁盘缓存会记住到用户配置目录，绝不写项目目录</span>'
        '</div></form>'
        % (ic_zap, _chk(_T.PERF_OPT), dis, _chk(_T.GZIP_STATIC), dis,
           _chk(_T.G.SKIP_SUBAGENTS), dis, ic_shield, ic_shield,
           ic_db,
           "disk" if st["enabled"] else "off",
           "已开启 · 会写缓存文件" if st["enabled"] else "默认关闭 · 可选落盘",
           "on" if st["enabled"] else "off",
           "已开启" if st["enabled"] else "默认关闭",
           _chk(st["enabled"]), dis,
           _T.esc_attr(cur_path), _T.esc_attr(def_path), dis, _T.esc(def_path),
           _chk(mode == "auto"), dis,
           _chk(mode == "lazy"), dis,
           _chk(mode == "readonly"), dis,
           _chk(opts["save_index"]), dis,
           _chk(opts["save_lines"]), dis,
           _chk(opts["save_ngrams"]), dis,
           dis)
    )

    sync_dis = "" if (can_manage and _T._IC.writes_enabled()) else " disabled"
    clear_dis = "" if (can_manage and (st["enabled"] or st.get("file_exists"))) else " disabled"
    cli_path = cur_path if cur_path != def_path else ""
    cli_q = shlex.quote(cli_path) if cli_path else ""
    cli_hint = ("python3 trace_server.py --cache-db%s\n# 或通过环境变量：\nTRACE_INDEX_CACHE=%s python3 trace_server.py"
                % ((" " + cli_q) if cli_q else "",
                   cli_q if cli_q else "1"))
    maint_split = (
        '<div class="perf-split">'
        '<div class="perf-card">'
        '<div><div class="perf-card-hd">%s<h2>缓存维护</h2></div>'
        '<p class="perf-desc">开启磁盘缓存后，可立即把内存索引同步落盘；不再需要时一键删除即可恢复零写盘。</p></div>'
        '<div class="perf-acts">'
        '<form method="post" action="/perf/sync">'
        '<button class="btn" type="submit"%s>立即同步当前全库到缓存</button></form>'
        '<form method="post" action="/perf/clear">'
        '<button class="btn perf-btn-danger" type="submit"%s>关闭并删除缓存文件</button></form>'
        '</div></div>'
        '<div class="perf-card">'
        '<div><div class="perf-card-hd">%s<h2>命令行 / 环境变量显式指定</h2></div>'
        '<p class="perf-desc">页面保存的磁盘缓存与非默认偏好已自动记住到用户配置目录，绝不写项目目录；如需临时覆盖，也可用以下参数启动：</p></div>'
        '<pre class="perf-cmd">%s</pre>'
        '</div></div>'
        % (ic_wrench, sync_dis, clear_dis, ic_term, _T.esc(cli_hint))
    )

    tradeoff_card = (
        '<div class="perf-card">'
        '<div class="perf-card-hd">%s<h2>性能收益与写盘代价说明</h2></div>'
        '<p class="perf-desc">参考量级：约 300 个会话 / 500 MB 历史记录在常规 8 核设备上的实测表现。</p>'
        '<div class="perf-tbl-wrap"><table class="perf-tbl"><thead><tr>'
        '<th>项目</th><th>默认状态</th><th>主要收益</th><th>写盘与空间</th><th>数据边界</th>'
        '</tr></thead><tbody>'
        '<tr class="grp"><td colspan="5">零写盘优化 · 纯内存与浏览器</td></tr>'
        '<tr><td><b>界面渲染加速</b></td>'
        '<td><span class="perf-tag on">默认开启</span></td>'
        '<td>样式跨页复用，长列表首帧与滚动更流畅</td>'
        '<td><b>零写盘</b></td>'
        '<td>仅浏览器缓存；导出离线单页 HTML 时不受影响</td></tr>'
        '<tr><td><b>静态 CSS gzip 压缩</b></td>'
        '<td><span class="perf-tag on">默认开启</span></td>'
        '<td>CSS 传输体积缩小约 <b>4.3×</b>，77 KB 降至 20 KB，远程/局域网首屏更快</td>'
        '<td><b>零写盘</b> · 内存约 20 KB</td>'
        '<td>关闭后懒停用不再压缩；非默认状态跨重启保留</td></tr>'
        '<tr><td><b>4 KB 关键词预筛 + 增量更新</b></td>'
        '<td><span class="perf-tag on">始终开启</span></td>'
        '<td>无命中搜索快 <b>3–10×</b>；活跃会话写入只重扫变动文件</td>'
        '<td><b>零写盘</b> · 内存约 1–2 MB</td>'
        '<td>纯内存运行，进程退出即释放</td></tr>'
        '<tr class="grp"><td colspan="5">可选磁盘缓存 · 仅写单个 SQLite 文件</td></tr>'
        '<tr><td><b>会话摘要与统计</b> <code>save_index</code></td>'
        '<td><span class="perf-tag off">默认关闭</span></td>'
        '<td>重启冷启动快 <b>5–15×</b>，约 10 s 降至 0.5–1.5 s</td>'
        '<td>首次 <b>3–12 MB</b>；后续仅写变动会话</td>'
        '<td>不碰任何源文件，删掉即恢复零写盘</td></tr>'
        '<tr><td><b>行位置索引</b> <code>save_lines</code></td>'
        '<td><span class="perf-tag off">默认关闭</span></td>'
        '<td>重启后首次搜索免全盘预扫行偏移</td>'
        '<td>额外 <b>1–3 MB</b></td>'
        '<td>仅存字节偏移与块号数字，不含对话内容</td></tr>'
        '<tr><td><b>关键词快速索引</b> <code>save_ngrams</code></td>'
        '<td><span class="perf-tag off">默认关闭</span></td>'
        '<td>跨会话全文搜索快 <b>5–20×</b>，秒级降至百毫秒内</td>'
        '<td>首次多耗 <b>4–10 s</b>；额外 <b>6–18 MB</b></td>'
        '<td>仅存短词 32 位哈希，<b>不存原文</b>；隐私会话自动剔除</td></tr>'
        '</tbody></table></div>'
        '<div class="perf-tips">'
        '<div class="perf-tip"><b>想最省 SSD 擦写：</b>选「<b>仅手动 / 显式刷新更新</b>」，同步一次后日常浏览零写盘。</div>'
        '<div class="perf-tip"><b>只关心重启快、想省空间：</b>仅勾选「会话摘要与统计」，取消「关键词快速索引」，缓存可压在几 MB 内。</div>'
        '</div></div>'
        % ic_scale
    )

    body = banner + ro_note + kpis + form_sections + maint_split + tradeoff_card
    return _T.page("更多性能选项", [("索引", "/"), ("更多性能选项", "")], body,
                sub="零写盘内存优化默认开启 · 磁盘缓存默认关闭，按需启用",
                need=("perf",))


def v_api_doc(q):
    api_rows = [(r["route"], r["doc"]) for r in _T.ROUTE_SPEC if r["kind"] == "api"]
    body = ('<div class="note">所有接口只读、返回 JSON，统一信封 '
            '<code>{"ok":true,"data":...,"meta":{...}}</code>；出错为 '
            '<code>{"ok":false,"error":"..."}</code> 加对应 HTTP 状态码。'
            '分页参数统一 <code>offset/limit</code>，<code>meta</code> 里给 <code>total</code> '
            '和下一页的 <code>next</code>。跨域默认关闭，只监听本机。</div>')
    body += '<div class="note">隐私会话从所有接口及聚合结果中排除，直接读取返回 HTTP 404。</div>'
    body += '<h2>接口清单</h2>'
    for path, desc in api_rows:
        body += '<div class="apirow"><code>GET %s</code><span>%s</span></div>' % (
            _T.esc(path), _T.esc(desc))
    body += ('<div class="apirow"><code>POST /shutdown</code>'
             '<span>停止服务（<code>start.sh stop</code> 用；校验 Host/Origin/Sec-Fetch-Site，'
             '配置令牌时还需鉴权）</span></div>')
    body += ('<div class="apirow"><code>POST /download</code>'
             '<span>下载最新版资产到 <code>~/Downloads/token-trace-updates</code> 并校验 '
             'SHA256，只下载不安装；同样校验同源（<code>GET</code>/<code>HEAD</code> 返回 405）</span></div>')
    body += ('<h2>调用示例</h2><pre class="text">'
             'curl -s "http://127.0.0.1:8765/api/sessions" | python3 -m json.tool\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/calls?limit=5"\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/blocks/42?offset=0&amp;limit=1000"\n'
             'curl -s "http://127.0.0.1:8765/api/search?q=缓存冷启动"\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/blocks/42/find?q=缓存"\n'
             'curl -s "http://127.0.0.1:8765/api/s/&lt;sid&gt;/compact"</pre>')
    body += ('<h2>压缩感知的统计口径</h2><div class="note">'
             '每次调用的可见上下文是 <code>[vf, ctxN)</code>：<code>vf</code> 来自 '
             '<code>providerData.isCompacted</code> 标记，压缩前的旧块退役。'
             '块本身<b>不删除</b>，索引 / 分片 / URL 全部不变，仍可全文检索。'
             '「归档原文」= 全部块总字数，「可见峰值 / 末次可见」= 单次请求实际带上的量；'
             '<code>/api/s/&lt;sid&gt;/calls/&lt;seq&gt;</code> 返回 '
             '<code>vf</code> 与 <code>context.visible_from/visible_to</code>。'
             '真实 <code>pin/hit/credit</code> 始终取自 <code>rawUsage</code>，未做任何估算。</div>')
    body += '<h2>HTML 路由</h2>'
    for r in _T.ROUTE_SPEC:
        if r["kind"] == "html":
            body += '<div class="apirow"><code>%s</code><span>%s</span></div>' % (
                _T.esc(r["route"]), _T.esc(r["doc"]))
    body += ('<div class="note">以上两张表、HTML 路由分发与 '
             '<code>scripts/selftest.py</code> 共用同一份 <code>ROUTE_SPEC</code> 声明；'
             '新增端点只需在声明里加一行。</div>')
    return _T.page("API 文档", [("索引", "/"), ("API", "")], body,
                sub="只读 JSON 接口 · 供脚本与数据分析工具调用")
