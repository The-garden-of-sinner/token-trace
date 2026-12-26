"""只接受统计数值。分享图不接触会话对象、文件路径、工具名或原文。"""


def carry_svg(tokens, uses, tool_total, *, demo=False, lang="zh"):
    """最大单块的累计携带量及其在同一工具中的占比。"""
    if any(type(n) is not int or n <= 0 for n in (tokens, uses, tool_total)):
        raise ValueError("需要正整数统计值")
    carried = tokens * uses
    if carried > tool_total:
        raise ValueError("单块携带量超过同一工具的总量")
    ratio = carried / tool_total
    if lang == "en":
        badge = "SYNTHETIC EXAMPLE" if demo else "SESSION METRICS"
        title = "How much context did one tool result use?"
        labels = ("Tokens in the result", "Calls carrying it", "Estimated token × calls")
        caption = "Share of this tool’s total carried output"
        note = "The largest contributor among tool results in one session. Only calls with input usage count."
        caveat = "Estimates can run high after compaction. Billing and potential savings depend on cache use."
    else:
        badge = "虚构样本" if demo else "会话统计"
        title = "一段工具输出，累计带入多少 token？"
        labels = ("输出长度 · 估算 token", "后续携带次数", "累计携带量 · 估算 token·次")
        caption = "这段输出占该工具累计携带量的比例"
        note = "取本会话累计携带量最大的单条工具结果，只统计有输入用量的调用。"
        caveat = "压缩后保留范围不明时可能高估。实际费用与可节省金额还受缓存命中等因素影响。"

    def number(x, n, width, color):
        value = f"{n:,}"
        size = min(78, int(width / (len(value) * 0.64)))
        return (f'<text x="{x}" y="266" font-size="{size}" font-weight="700" '
                f'fill="{color}">{value}</text>')

    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="1120" height="552" viewBox="0 0 1120 552" role="img">
  <title>{title} {tokens:,} × {uses:,} = {carried:,} · {ratio:.1%}</title>
  <rect width="1120" height="552" rx="24" fill="#f8f7f2"/>
  <rect x="1" y="1" width="1118" height="550" rx="23" fill="none" stroke="#d8dfd9" stroke-width="2"/>
  <g font-family="Inter, Segoe UI, Arial, PingFang SC, Microsoft YaHei, sans-serif" fill="#163b38">
    <path d="M54 67V45m11 22V33m11 34V52" stroke="#147669" stroke-width="7" stroke-linecap="round"/>
    <text x="95" y="62" font-size="29" font-weight="700">Token Trace</text>
    <text x="1066" y="60" font-size="19" font-weight="600" letter-spacing="2" fill="#50736d" text-anchor="end">{badge}</text>
    <path d="M54 93H1066M54 449H1066" stroke="#d3ded8" stroke-width="2"/>
    <text x="52" y="166" font-size="45" font-weight="700">{title}</text>
    <g font-family="Consolas, DejaVu Sans Mono, monospace">
      {number(50, tokens, 255, "#163b38")}
      {number(395, uses, 168, "#163b38")}
      {number(664, carried, 408, "#087566")}
    </g>
    <g fill="#84968d" font-size="52"><text x="320" y="255">×</text><text x="582" y="255">=</text></g>
    <g font-size="22" fill="#526861">
      <text x="54" y="308">{labels[0]}</text><text x="398" y="308">{labels[1]}</text><text x="668" y="308">{labels[2]}</text>
    </g>
    <text x="54" y="378" font-size="25" font-weight="600">{caption}</text>
    <text x="1066" y="378" font-size="38" font-weight="700" text-anchor="end" fill="#087566">{ratio:.1%}</text>
    <rect x="54" y="397" width="1012" height="20" rx="10" fill="#d7e4dd"/>
    <rect x="54" y="397" width="{1012 * ratio:.2f}" height="20" rx="10" fill="#118574"/>
    <g font-size="20" fill="#526861"><text x="54" y="487">{note}</text><text x="54" y="519">{caveat}</text></g>
  </g>
</svg>
'''
