"""只读操作记录及重复携带分析。所有字数及次数均来自选中的可见会话。"""
import bisect
import hashlib
import heapq
import re
from collections import Counter
from core.events import is_windows_path, session_workspace_key, workspace_key
from . import codex_runs, history, scans
from .retrieval import (BadQuery, choice, content, dates, event_in_range, event_matcher,
                        exclusion_meta, number, param, selected)


def _scope(host, q, base=None):
    bounds = dates(host, q)
    if base is None:
        base = host.STORE.sessions()
    targets = selected(host, q, base)
    # 时间过滤以块事件为准，不能用最后一次 usage 时间剪掉尾部工具结果。
    if any(bounds):
        in_range = event_matcher(bounds)
        targets = [s for s in targets if s.get("rows_b") is None or
                   any(in_range(ts) for ts in s["rows_b"].ts)]
    cap = number(q, "max_sessions", 12, 0, 100000)
    subset = targets[:cap] if cap else targets
    return subset, bounds, {"matched_sessions": len(targets), "selected_sessions": len(subset),
                            "max_sessions": cap, "partial": len(subset) < len(targets),
                            "selection": "session mtime desc", "time_by": "event",
                            "from": bounds[0], "to": bounds[1]}, base


def _page(host, path, q, rows, **meta):
    lim = number(q, "limit", 30, 1, host.API_MAX_LIMIT)
    off = number(q, "offset", 0, 0, 10000000)
    doc = host.paged(rows[off:off+lim], len(rows), off, lim, path, q)
    doc["meta"].update(meta, ts_unit="unix_ms")
    return doc


def _target(s, path):
    if not path.startswith(("/", "file:///")) and not is_windows_path(path):
        root = session_workspace_key(s)
        path = root.rstrip("/") + "/" + path
    return workspace_key(path)


def _matches_file(target, wanted, suffix):
    if target == wanted:
        return True
    return bool(suffix) and target.endswith(suffix.casefold() if is_windows_path(target) else suffix)


def query(host, q):
    targets, bounds, scope, base = _scope(host, q)
    name, term = param(q, "tool").casefold(), param(q, "q").casefold()
    file = workspace_key(param(q, "file").replace("\\", "/"))
    # 只有相对路径允许按完整路径段匹配后缀。绝对路径必须完整命中。
    suffix = "/" + file if file and not file.startswith("/") and not is_windows_path(file) else ""
    status = choice(q, "status", ("all", "ok", "failed", "unknown"))
    op = choice(q, "operation", ("all", "read", "write", "shell", "other"))
    size = number(q, "snippet_chars", 180, 0, 4000)
    limit = number(q, "limit", 30, 1, host.API_MAX_LIMIT)
    offset = number(q, "offset", 0, 0, 10000000)
    options = bounds, name, term, file, suffix, status, op, size, offset + limit
    targets = [s for s in targets if s.get("rows_b") is None or "tool_call" in s["rows_b"].k]
    total = missing = 0

    def pages(resolve):
        nonlocal total, missing
        for s in scans.tracked(targets):
            def local():
                return _session_actions(s, content(host, s, keep_outputs=False), options)

            rows, count, gaps = resolve(s, local)
            total += count
            missing += gaps
            yield from rows

    with scans.prefetch(host, targets, _session_actions, options) as resolve:
        rows = heapq.nlargest(offset + limit, pages(resolve), key=_action_order)[offset:]
    doc = host.paged(rows, total, offset, limit, "/api/actions", q)
    doc["meta"].update(scope=scope, missing_results=missing, ts_unit="unix_ms",
                       **exclusion_meta(host, q, base))
    return doc


def _action_order(a):
    return a["ts"] or 0, a["idx"]


def _session_actions(s, values, options):
    """先数全量命中，只为可能进入当前页的操作提取结果片段。"""
    ctx = values[0]
    bounds, name, term, file, suffix, status, op, size, keep = options
    in_range = event_matcher(bounds)
    wanted = _target(s, file) if file else ""
    count = missing = 0

    def matches():
        nonlocal count, missing
        for a, final in history.action_evidence(s, ctx):
            if (not in_range(a["ts"]) or (name and a["tool"].casefold() != name)
                    or (op != "all" and a["operation"] != op)
                    or (status != "all" and a["status"] != status)):
                continue
            if file and not any(_matches_file(_target(s, p), wanted, suffix) for p in a["files"]):
                continue
            i, j = a["idx"], a["result_idx"]
            text = ctx[j]["t"] if j is not None else ""
            if term and not any(term in value.casefold() for value in (a["tool"], ctx[i]["t"], text, final or "")):
                continue
            count += 1
            missing += j is None
            yield a, final, text

    rows = []
    for a, final, text in heapq.nlargest(keep, matches(), key=lambda item: _action_order(item[0])):
        i, j = a["idx"], a["result_idx"]
        if final is not None:
            run = a["execution"]
            run["final_snippet"] = history.evidence(final, size, tail=True) if size else ""
            run["final_url"] = "/api/s/%s/blocks/%d" % (a["sid"], run["final_idx"])
        a["command_truncated"] = len(a["command"]) > 800
        a["command"] = history.excerpt(a["command"], 800)
        a["result_snippet"] = history.evidence(text, size) if size else ""
        a["url"] = "/api/s/%s/blocks/%d" % (a["sid"], i)
        a["result_url"] = "/api/s/%s/blocks/%d" % (a["sid"], j) if j is not None else None
        rows.append(a)
    return rows, count, missing


def carry(host, q):
    base = host.STORE.sessions()
    sessions = selected(host, q, base)
    dfrom, dto = dates(host, q)
    extra = exclusion_meta(host, q, base)
    if dfrom or dto:
        # 携带量来自会话级预聚合 digest，日期只能按会话修改日圈选整段会话。
        sessions = host._filter_sessions_mtime(sessions, dfrom, dto)
        extra.update({"from": dfrom, "to": dto, "date_basis": "session_mtime"})
    totals = {}
    for s in scans.tracked(sessions):
        if host.G.skip_codex_deep(s) and not s.get("digest"):
            continue
        dig = s.get("digest") or host.STORE.digest_of(s["id"])
        slots = dig.get("tool_carry")
        if slots is None:
            d = host.STORE.get(s["id"])
            slots = host.G.tool_carry(d["ctx"], d["calls"], host.block_use_counts(d))
        for tool, metrics in slots.items():
            rec = totals.setdefault((s["src"], tool), {
                "src": s["src"], "tool": tool, "sessions": 0, "coverage": history.coverage(s)})
            rec["sessions"] += 1
            for key in ("results", "est", "uses", "usage_uses", "carry_tokens", "usage_carry_tokens"):
                rec[key] = rec.get(key, 0) + metrics[key]
            if metrics["max_est"] > rec.get("max_est", -1):
                rec.update(max_est=metrics["max_est"], sid=s["id"], idx=metrics["idx"])
    rows = sorted(totals.values(), key=lambda r: -r["usage_carry_tokens"])
    return _page(host, "/api/tools", q, rows, sessions=len(sessions), estimated=True,
                 basis="tool_result est × visible calls; usage_uses requires pin > 0",
                 units="estimated tokens, not a bill", missing_results_by_src=dict(Counter(
                     s["src"] for s in sessions if s.get("rows_b") is not None and
                     "tool_call" in s["rows_b"].k and "tool_result" not in s["rows_b"].k)),
                 **extra)


def _fingerprint(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).digest()


_SKILL_ENTRY = re.compile(r"- ([\w.:-]+): .*\(file: [^()]+[/\\]SKILL\.md\)[ \t]*")


def _listed_skills(text):
    """只认 Available skills 标题后的连续目录项，忽略后文的代码示例等内容。"""
    section = text.replace("\r\n", "\n").partition("\n### Available skills\n")[2]
    names = set()
    for line in section.lstrip("\n").splitlines():
        entry = _SKILL_ENTRY.fullmatch(line)
        if not entry:
            break
        names.add(entry[1])
    return names


def _injection_kind(src, block, text):
    if src in ("zcode", "opencode") and block.get("l", "").startswith("附件 · "):
        return "attachment"
    if text.startswith("<skills_instructions>") and text.endswith("</skills_instructions>"):
        return "skills_instructions"
    if text.startswith("<recommended_plugins>") and text.endswith("</recommended_plugins>"):
        return "recommended_plugins"
    low = text[:64].lower()
    if low.startswith("<command_sessions"):
        return "command_sessions"
    if low.startswith("<codex_apps_client_time_context"):
        return "time_context"
    if low.startswith("<turn_aborted"):
        return "turn_aborted"
    if low.startswith(("<model_instructions", "<permissions instructions", "<permissions_instructions",
                       "<user_instructions")):
        return "instructions"
    if low.startswith("<environment_context"):
        return "environment_context"
    if low.startswith("<collaboration_mode"):
        return "collaboration_mode"
    return "unknown"


def _injections(s, ctx, in_range, boundaries, record):
    """仅认注入块里的显式目录和后续同名 Skill 请求。没有调用凭据时保留未知。"""
    seen, rows, counts = {}, [], Counter()
    catalog, names = None, set()
    for i, b in enumerate(ctx):
        if i in boundaries:
            catalog = None
        if b["k"] == "tool_call" and catalog is not None and b.get("tool") == "Skill":
            # 和异步请求凭据一样，排除键重复、无法解析或过长的 JSON。
            args = codex_runs._json(b["t"])
            name = args.get("skill") if isinstance(args, dict) else None
            if isinstance(name, str) and name in names and in_range(b["ts"]):
                catalog.update(invocation="matched", invocation_basis="listed_skill_name",
                               invocation_idx=catalog["invocation_idx"] or i,
                               invocation_count=(catalog["invocation_count"] or 0) + 1)
        if b["k"] != "injected" or not b["n"]:
            continue
        text = b["t"].strip()
        if text.startswith("<skills_instructions>"):
            catalog = None
        kind = _injection_kind(s["src"], b, text)
        if not in_range(b["ts"]):
            continue
        key = _fingerprint(b["t"])
        if key in seen:
            counts[key] += 1
            row = record("repeated_injection", i, seen[key])
            row.update(injection_kind=kind, invocation="unknown", invocation_basis="unknown",
                       invocation_idx=None, invocation_count=None, repeat_index=counts[key])
            rows.append(row)
            if kind == "skills_instructions":
                # 新目录和压缩标记截断匹配区间，一次请求至多归到一处。目录中的示例不作调用。
                names = _listed_skills(text)
                catalog = row if names else None
        seen[key] = i
    return rows


_WALL_HEADER_RX = re.compile(r"\A(?:Chunk ID: [^\r\n]*\r?\n)?Wall time: [^\r\n]*\r?\n")
_SCRIPT_HEADER_RX = re.compile(r"\AScript completed\r?\nWall time [\d.]+ seconds\r?\nOutput:\r?\n")
_CODEX_CHUNK_FIELDS_RX = re.compile(r'"chunk_id"\s*:\s*"[^"]*"\s*,\s*"wall_time_seconds"\s*:\s*[\d.]+\s*,\s*')
_JSON_SAMPLE_START_RX = re.compile(r'^\s*[\[{]')


def _strip_codex_envelope(text, limit=None):
    """剥开 Codex exec/wait 或 exec_command 外层易变信封（wall time / chunk_id），供去重与抽样。

    超过 256 KB 的巨型 JSON 包装也能在有界前缀内还原换行，避免整段被当成 1 行。
    """
    unwrapped = False
    if text.startswith("["):
        items = codex_runs._json(text)
        if isinstance(items, list) and items and all(
                isinstance(it, dict) and it.get("type") == "input_text" and isinstance(it.get("text"), str)
                for it in items):
            parts = [it["text"] for it in items]
            if _SCRIPT_HEADER_RX.match(parts[0]):
                parts = parts[1:]
                unwrapped = True
            body_parts = []
            for p in parts:
                ps = p.strip()
                obj = codex_runs._json(ps) if ps[:1] == "{" else None
                if (isinstance(obj, dict) and isinstance(obj.get("chunk_id"), str)
                        and type(obj.get("wall_time_seconds")) in (int, float)
                        and isinstance(obj.get("output"), str)):
                    code = obj.get("exit_code")
                    body_parts.append(("[exit=%s]\n" % code if type(code) is int else "") + obj["output"])
                    unwrapped = True
                else:
                    body_parts.append(p)
            text = "\n".join(body_parts)
        elif limit is not None and text.startswith('[{"type": "input_text", "text": "'):
            # 超大 (>256 KB) JSON 包装只解有界前缀中的常见转义（含 exec 内层双层 \\n），用于重复行与形状抽样。
            raw = text[33:33 + limit * 2]
            raw = raw.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')
            raw = _SCRIPT_HEADER_RX.sub("", raw, count=1)
            raw = _CODEX_CHUNK_FIELDS_RX.sub("", raw, count=1)
            if raw.count("\n") <= 3 and "\\n" in raw:
                raw = raw.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\t", "\t")
            text = raw
            unwrapped = True
    else:
        m = _WALL_HEADER_RX.match(text)
        if m:
            text = text[m.end():]
            unwrapped = True
        else:
            m2 = _SCRIPT_HEADER_RX.match(text)
            if m2:
                text = text[m2.end():]
                unwrapped = True
    return text, unwrapped


def _canonical_result(src, tool, text):
    """仅用于重复判定指纹：去掉易变的 Wall time / chunk_id，不影响展示与原文。"""
    if src == "codex" and tool in ("exec", "wait", "exec_command", "write_stdin"):
        body, _ = _strip_codex_envelope(text)
        return body
    return text


def _repeat_lines(text, *, shape=False):
    """有界抽样，统计重复完整行的字符量，不把原文放入分析结果。"""
    limit = 128 * 1024
    sample = text[:limit]
    clipped = len(text) > limit
    if clipped:
        sample = sample.rpartition("\n")[0]  # 排除截断的最后一行
    lines = sample.splitlines()
    # 重复日志按每种行内容计一次，避免为每个副本反复 strip。形状统计包含末尾半行。
    counts = Counter(lines)
    count = chars = 0
    for line, n in counts.items():
        if n > 1 and len(line.strip()) >= 12:
            count += n - 1
            chars += len(line) * (n - 1)
    out = dict(sample_chars=len(sample), partial=clipped, repeated_lines=count, repeated_chars=chars)
    if shape:
        if clipped:
            lines = text[:limit].splitlines()
        out.update(lines=len(lines), max_line_chars=max(map(len, lines if clipped else counts), default=0))
    return out


def _inspect_large_text(src, tool, text):
    """抽样大返回的结构形状与重复行，只输出计数和类别，不保留正文。"""
    limit = 128 * 1024
    unwrapped = False
    body = text
    if src == "codex" and tool in ("exec", "wait", "exec_command", "write_stdin"):
        body, unwrapped = _strip_codex_envelope(text, limit=limit)
    dup = _repeat_lines(body, shape=True)
    sample = body[:limit]
    if dup["repeated_lines"] >= 3 and dup["repeated_chars"] * 4 >= max(1, dup["sample_chars"]):
        shape = "repetitive_log"
    elif dup["max_line_chars"] >= 4096 and dup["lines"] <= 5:
        shape = "single_line_blob"
    elif _JSON_SAMPLE_START_RX.match(sample) and any(tok in sample[:512] for tok in ('":', '": ')):
        shape = "json_payload"
    elif sample.startswith(("diff --git ", "--- a/", "@@ ")):
        shape = "diff"
    else:
        shape = "text"
    dup.update(unwrapped=unwrapped, shape=shape)
    return dup


def _candidates(s, ctx, calls, meta, bounds, threshold, stats=None, counted=None):
    """仅匹配同会话内的相同请求与完整结果。压缩后读取作为单独观察项。"""
    from gen_trace import _block_uses
    n = len(ctx)
    uses = _block_uses(calls, n)
    if counted is None:
        counted = _block_uses((c for c in calls if c["pin"]), n)
    boundaries = [cp["at"] for cp in meta.get("_compactions", ())]
    in_range_fn = event_matcher(bounds)
    seen, edits = {}, {}
    previous = None

    def record(reason, i, prev=None, a=None):
        b = ctx[i]
        est = b["e"]
        boundary = None
        if prev is not None:
            start = bisect.bisect_right(boundaries, prev)
            if start < len(boundaries) and boundaries[start] <= i:
                boundary = boundaries[start]
        return {"reason": reason, "sid": s["id"], "src": s["src"], "idx": i,
                "previous_idx": prev, "after_compaction": boundary is not None, "ts": b.get("ts"),
                "previous_request_idx": ctx[prev].get("request_idx") if prev is not None else None,
                "compaction_idx": boundary, "link_basis": a["link_basis"] if a else None,
                "status": a["status"] if a else "unknown", "status_basis": a["status_basis"] if a else "none",
                "tool": a["tool"] if a else None, "request_idx": a["idx"] if a else None,
                "target": history.excerpt((a["command"] or ", ".join(a["files"])), 160) if a else "",
                "est": est, "uses": uses[i], "usage_uses": counted[i],
                "usage_carry_tokens": est * counted[i], "coverage": history.coverage(s)}

    for a in history.actions(s, ctx):
        i, j = a["idx"], a["result_idx"]
        targets = tuple(_target(s, p) for p in a["files"])
        if a["operation"] == "write":
            for p in targets:
                edits[p] = i
        in_range = in_range_fn(a["ts"])
        if j is None and in_range and stats is not None:
            stats["missing_results"] += 1
        if j is None or not ctx[j]["n"] or not in_range:
            previous = None
            continue
        if ctx[j]["e"] >= threshold:
            yield record("large_result", j, a=a)
        failed = a["status"] == "failed"
        comparable = a["operation"] in ("read", "shell") and (targets or a["command"])
        if not failed and not comparable:
            previous = None
            continue
        text = ctx[j]["t"]
        canon_res = _canonical_result(s["src"], a["tool"], text)
        # ctx 已持有所有原文，直接按字符串比对，避免再编码和散列一遍。
        # 解包衍生的大串只留指纹，避免整份 Codex 输出加倍驻留。
        sig = (a["tool"], ctx[i]["t"], _fingerprint(canon_res) if s["src"] == "codex" else canon_res)
        if failed and previous and sig == previous[0]:
            yield dict(record("repeated_failure", j, previous[1], a), previous_status_basis=previous[2])
        elif comparable:
            prev = seen.get(sig)
            if prev is not None and prev < i and not any(edits.get(p, -1) > prev for p in targets):
                yield record("repeated_" + a["operation"], j, prev, a)
            seen[sig] = j
        previous = (sig, j, a["status_basis"]) if failed else None

    yield from _injections(s, ctx, in_range_fn, set(boundaries), record)


def _explain(row, threshold):
    """仅对本页条目生成说明和原文链接。提示和依据不拼接历史正文。"""
    base = "/api/s/%s/blocks/" % row["sid"]
    for prefix in ("", "request_", "previous_", "previous_request_", "invocation_"):
        idx = row.get(prefix + "idx")
        row[prefix + "url"] = base + str(idx) if idx is not None else None
    row["uses_url"] = row["url"] + "/users"
    reason, prev = row["reason"], row["previous_idx"]
    basis, suggestion = "", ""
    if reason == "repeated_read":
        basis = "与 #%d 的读取参数和返回文本相同，期间未观察到目标文件写入。" % prev
        suggestion = "先确认文件版本，未变更时可复用前次结果或只读相关行。"
    elif reason == "repeated_shell":
        basis = "与 #%d 的命令参数和返回文本相同。" % prev
        suggestion = "核对输入、环境和副作用，确认是只读查询且结果仍有效时再复用。"
    elif reason == "repeated_failure":
        basis = "相邻两次请求的工具、参数和返回文本相同（对照 #%d）。" % prev
        if "heuristic" in (row["status_basis"], row["previous_status_basis"]):
            basis += "至少一次失败由文本推断。"
        else:
            basis += "两次退出码均非零。"
        suggestion = "先对照两次报错，定位输入或环境问题，再决定是否重试。"
    elif reason == "repeated_injection":
        basis = "与 #%d 的注入文本相同。" % prev
        suggestion = "核对注入来源和生效范围，保留必要约束，可将重复说明改为按需加载。"
        if row["injection_kind"] == "attachment":
            basis = "与 #%d 的附件名相同，未比较文件内容。" % prev
            suggestion = "先核对附件版本和内容，再判断是否重复附加。"
        elif row["invocation"] == "matched":
            basis += "后续有 %d 次 Skill 请求与目录列名匹配，首个请求见 #%d。" % (
                row["invocation_count"], row["invocation_idx"])
        elif row["injection_kind"] in ("skills_instructions", "recommended_plugins"):
            basis += "无法确认调用情况。"
    if row["after_compaction"]:
        basis += "两块间有压缩标记 #%d。" % row["compaction_idx"]
        if reason in ("repeated_read", "repeated_injection"):
            suggestion = "先核对压缩后仍可见的内容，必要时保留重读或重新注入。"
        else:
            suggestion = "压缩后可先回查原始返回。" + suggestion
    if "large_result" in row["reasons"]:
        basis += "返回约 %d token，达到 %d token 阈值。" % (row["est"], threshold)
        dup = row.get("line_sample")
        if dup and dup.get("unwrapped"):
            basis += "已剥离脚本包装层后抽样。"
        tool_low = (row.get("tool") or "").casefold()
        is_read = tool_low in ("read", "read_file", "view_file", "open_file")
        if dup and dup["repeated_lines"] >= 3 and dup["repeated_chars"] * 4 >= max(1, dup["sample_chars"]):
            basis += "%s有 %d 行与前文完全相同，重复部分共 %d 字符。" % (
                "开头样本中" if dup["partial"] else "其中", dup["repeated_lines"], dup["repeated_chars"])
            suggestion += "可先按相同行聚合并保留次数、时间范围与异常行，再回查完整记录。"
        elif dup and dup.get("shape") == "single_line_blob":
            basis += "样本含超长单行（最长 %d 字符，共 %d 行）。" % (dup["max_line_chars"], dup["lines"])
            suggestion += "可能是压缩 JSON、编码数据或单行转储，建议按字段提取、截断或先看摘要统计。"
        elif dup and dup.get("shape") == "json_payload":
            suggestion += "返回主要是结构化 JSON，建议用 jq / Python 仅抽取所需字段或计数。"
        elif dup and dup.get("shape") == "diff":
            suggestion += "返回主要是 diff 输出，建议先看 --stat 或限定目标文件路径。"
        elif tool_low == "webfetch":
            suggestion += "网页较长，可先限定章节或检索关键词，只保留需要核实的段落和来源链接。"
        elif tool_low == "deferexecutetool":
            suggestion += "先回查请求块，定位实际调用的工具。可缩小单次查询范围，或只返回需要核实的字段。"
        elif is_read:
            suggestion += "建议按行号范围读取（如 StartLine/EndLine 或 offset/limit），或先查大纲/符号再读相关片段。"
        else:
            suggestion += "如只需局部证据，可限定日志时段、行数或返回字段，保留原文供回查。"
    row.update(basis=basis, suggestion=suggestion)


def waste_session(host, d, limit=5, min_tokens=2000, reason="all"):
    """会话页复用本次已读的公开快照，避免跨版本拼接块号。"""
    q = {"sid": [d["s"]["id"]], "view": ["priority"], "limit": [str(limit)],
         "min_tokens": [str(min_tokens)]}
    if reason != "all":
        q["reason"] = [reason]
    return waste(host, q, snapshot=d)


def _session_waste(s, values, options):
    """一次只保留一个会话的上下文。优先级结果可复用，不能含命令或文件路径。"""
    from gen_trace import _block_uses
    bounds, threshold, priority = options
    ctx, calls, meta, _ = values
    stats = Counter(skipped_lines=meta.get("_skipped_lines", 0))
    stats["session_pin"] = sum(c["pin"] for c in calls if (c.get("pin") or 0) > 0)
    counted = _block_uses((c for c in calls if c["pin"]), len(ctx))
    in_range = event_matcher(bounds)
    for i, b in enumerate(ctx):
        k = b["k"]
        if k in ("injected", "tool_call") and b["e"] >= threshold and in_range(b.get("ts")):
            stats[k] += 1
            stats[k + "_carry"] += b["e"] * counted[i]

    rows, unique, samples = [], {}, {}
    for row in _candidates(s, ctx, calls, meta, bounds, threshold, stats, counted):
        stats["observations"] += 1
        i = row["idx"]
        row["reasons"] = [row["reason"]]
        if not priority:
            rows.append(row)
        else:
            row.pop("target", None)
            if row["reason"] == "large_result":
                tool, text = row.get("tool") or "", ctx[i]["t"]
                key = tool, text
                if key not in samples:
                    samples[key] = _inspect_large_text(s["src"], tool, text)
                row["line_sample"] = samples[key]
            elif i in unique:
                # 同一块先命中大返回，后续重复项保留上次请求与压缩边界。
                row["reasons"].extend(unique[i]["reasons"])
                row["line_sample"] = unique[i]["line_sample"]
        unique[i] = row
    stats["unique_blocks"] = len(unique)
    stats["usage_carry_tokens"] = sum(r["usage_carry_tokens"] for r in unique.values())
    return (list(unique.values()) if priority else rows), stats


def _top(groups, name):
    ordered = sorted(groups.items(), key=lambda pair: (-pair[1]["usage_carry_tokens"], -pair[1]["count"]))
    return [{name: key, **value} for key, value in ordered[:5]]


def waste(host, q, *, snapshot=None):
    targets, bounds, scope, base = _scope(host, q, [snapshot["s"]] if snapshot is not None else None)
    view = choice(q, "view", ("observations", "priority"))
    priority = view == "priority"
    reason_filter = choice(q, "reason", ("all", "large_result", "repeated_read",
                                          "repeated_shell", "repeated_failure", "repeated_injection"))
    threshold = number(q, "min_tokens", 2000, 1, 100000000)
    limit = number(q, "limit", 30, 1, host.API_MAX_LIMIT)
    offset = number(q, "offset", 0, 0, 10000000)
    stats = Counter()
    by_reason, injections, sessions, tools = {}, {}, {}, {}
    filtered = dict(observations=0, unique_blocks=0, usage_carry_tokens=0,
                    repeated_reads=0, reads_after_compaction=0)

    def add(groups, key, carry):
        item = groups.setdefault(key, dict(count=0, usage_carry_tokens=0))
        item["count"] += 1
        item["usage_carry_tokens"] += carry

    options = bounds, threshold, priority
    # 优先级结果不含命令/路径，单独存在 "waste" 槽；明细视图隔离存在 "waste_obs" 槽，
    # 同受版本指纹、权限隔离、隐私清空与 4 MiB 压缩预算约束。无版本快照始终就地计算。
    cache = (("waste" if priority else "waste_obs")
             if (snapshot is None or snapshot["s"].get("_rev")) else "")

    def matches(resolve):
        for s in scans.tracked(targets):
            def local():
                if snapshot is not None:
                    values = snapshot["ctx"], snapshot["calls"], snapshot["meta"], None
                else:
                    values = content(host, s, keep_outputs=False, tokens=True)
                return _session_waste(s, values, options)

            if cache:
                rows, counts = host.STORE.session_metrics(s, cache, options, lambda: resolve(s, local))
            else:
                rows, counts = resolve(s, local)
            stats.update(counts)
            seen = set()
            for row in rows:
                carry = row["usage_carry_tokens"]
                for reason in row["reasons"]:
                    add(by_reason, reason, carry)
                if row["reason"] == "repeated_injection":
                    add(injections, row["injection_kind"], carry)
                if reason_filter != "all" and reason_filter not in row["reasons"]:
                    continue
                stats["matched"] += 1
                stats["after_compaction"] += row["after_compaction"]
                filtered["observations"] += len(row["reasons"]) if reason_filter == "all" else 1
                if "repeated_read" in row["reasons"] and reason_filter in ("all", "repeated_read"):
                    key = "reads_after_compaction" if row["after_compaction"] else "repeated_reads"
                    filtered[key] += 1
                if row["idx"] not in seen:
                    seen.add(row["idx"])
                    filtered["unique_blocks"] += 1
                    filtered["usage_carry_tokens"] += carry
                    add(sessions, s["id"], carry)
                    add(tools, row["tool"], carry)
                yield row

    # 分页前累计筛选范围，不把全库结果和工具参数留到最后统一排序。
    cold = targets if snapshot is None else []
    with scans.prefetch(host, cold, _session_waste, options, cache=cache, tokens=True) as resolve:
        page = heapq.nsmallest(offset + limit, matches(resolve),
                               key=lambda r: (r["after_compaction"], -r["usage_carry_tokens"]))[offset:]
    if len(targets) > 12:
        host.trim_heap()
    doc = host.paged(page, stats["matched"], offset, limit, "/api/waste", q)
    other_large = {k: dict(count=stats[k], usage_carry_tokens=stats[k + "_carry"])
                   for k in ("injected", "tool_call")}
    inj_list = [dict(kind=key, **value) for key, value in injections.items()]
    inj_list.sort(key=lambda g: (-g["usage_carry_tokens"], -g["count"]))
    session_pin, total_carry = stats["session_pin"], stats["usage_carry_tokens"]
    doc["meta"].update(scope=scope, ts_unit="unix_ms", min_tokens=threshold, view=view,
                reason=reason_filter, filtered=filtered,
                top_sessions=_top(sessions, "sid"), top_tools=_top(tools, "tool"),
                candidates=stats["matched"]-stats["after_compaction"],
                after_compaction=stats["after_compaction"], estimated=True,
                observations=stats["observations"], unique_blocks=stats["unique_blocks"],
                usage_carry_tokens=total_carry, session_pin=session_pin,
                carry_exceeds_pin=bool(session_pin and total_carry > session_pin),
                by_reason=by_reason, injection_groups=inj_list, other_large_blocks=other_large,
                coverage_by_src={s["src"]: history.coverage(s) for s in targets},
                missing_results=stats["missing_results"], skipped_lines=stats["skipped_lines"],
                multipart_sessions=sum(s.get("_parts", 1) > 1 for s in targets),
                **exclusion_meta(host, q, base),
                note="重复和大返回仅供核查，观察项可能重叠。累计携带量按块去重，估算仅计有输入 usage 的调用，不能推算节省费用。"
                     "压缩后重读单列。Codex 只有标记，边界未知时可能高估，缺少返回或 usage 时可能低估。")
    for row in page:
        _explain(row, threshold)
    return doc


def family(host, sessions, sid):
    """沿公开快照的父子边遍历，不穿过隐藏会话，不按标题或工作区猜测归属。"""
    root = next((s for s in sessions if s["id"] == sid), None)
    if root is None:
        raise KeyError(sid)
    relations, _ = host._subagent_relations_cached(sessions)
    nodes, seen = [], set()
    pending = [(root, None, 0, "root")]
    while pending:
        s, parent, depth, basis = pending.pop()
        if s["id"] in seen:
            continue
        seen.add(s["id"])
        nodes.append((s, parent, depth, basis))
        for child in reversed(relations.get(s["id"], [])):
            kind = "id" if child.get("root") else "time_window"
            pending.append((child, s["id"], depth+1, kind))
    return nodes


def tree(host, sid):
    nodes = family(host, host.STORE.sessions(), sid)
    rows, totals = [], Counter()
    for s, parent, depth, basis in nodes:
        rc = s.get("rows_c")
        if rc is None:
            rc = host.STORE.get(s["id"])["calls"]
        if isinstance(rc, host.G.CallRows):
            pin = sum(rc.pin)
            hit = sum(rc.hit)
            metrics = {
                "pin": pin, "hit": hit, "pout": sum(rc.pout), "credit": sum(rc.credit),
                "calls": len(rc), "miss": pin - hit, "cost": sum(rc.cost),
            }
        else:
            metrics = {key: sum(c.get(key) or 0 for c in rc)
                       for key in ("pin", "hit", "pout", "credit")}
            metrics.update(calls=len(rc), miss=metrics["pin"] - metrics["hit"],
                           cost=sum(c["cost"] if c.get("cost") is not None else host.call_cost(c) for c in rc))
        totals.update(metrics)
        rows.append(dict(metrics, sid=s["id"], src=s["src"], title=s["title"],
                         parent=parent, depth=depth, basis=basis))
    src = rows[0]["src"]
    return host.env(rows, totals=dict(totals), units=host.AGG_UNITS,
                    inferred_edges=sum(r["basis"] == "time_window" for r in rows),
                    coverage={"antigravity": "unknown", "codex": "explicit_parent_only",
                              "workbuddy": "request_id_or_time_window"}.get(src, "explicit_parent"))
