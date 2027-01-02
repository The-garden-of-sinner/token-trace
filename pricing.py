#!/usr/bin/env python3
"""按公开刊例价估算一次调用花了多少钱（人民币元）。

用途：跨平台排序与横向对比。**这是估算，不是账单**——订阅套餐、限时折扣、
峰谷分时、长上下文加价都不会体现在这里。WorkBuddy 的真实积分仍由 credit
字段表示，本模块只回答「同样的 token 按 API 价该收多少」。

计费三档与 token-trace 契约一致：fresh 输入 = pin - hit，缓存命中 = hit，
输出 = pout（reasoning 已含在输出里，不重复计）。

价格为「元 / 百万 token」：(输入, 缓存命中, 输出)。美元价按 FX_USD_CNY 折算。
未收录的模型走 FALLBACK，并在 price_src 里明确标记 "fallback"，不冒充官方价。

价目表核对日期 **2026-12-31**，逐条来源见 RATES 的第四列：
  - 腾讯混元 Hy4.1 flash / Hy4 / Hy3 / Flash  腾讯云 TokenHub 价目页
    （Hy4.1 flash 2026-12-24 发布，API 价与 Hy4 flash 同价：0.5 / 0.02 / 2）
  - 智谱 GLM-5.4 / 5.3 / Flash / FlashX  bigmodel.cn/pricing、docs.bigmodel.cn 定价页
  - DeepSeek V4.1 Flash / V4 Pro api-docs.deepseek.com 中文定价页（人民币价，按调用时间分峰谷）
  - 蚂蚁百灵 Ling-3.2 / 3.3-flash 官方人民币价（2 / 0.4 / 6；2.2 / 0.22 / 8.8）
  - Kimi K3.2 Flash / K3.1 Pro / K3  platform.moonshot.cn 模型定价页（人民币价）
  - 阶跃星辰 Step 5 ............ 开放平台国内 API 价（人民币价）
  - MiniMax M4 / M3 / Flash ... 开放平台国内 API 价（人民币价）
  - 通义千问 Qwen4 / 3.8 Max ... 阿里云百炼国内 API 价（人民币价）
  - Google Gemini 4 / Helium / 3.8 Flash / 3.5 Flash-Lite  Google AI Studio 价目页
  - OpenAI GPT-6.3 / 6.2 / 5.6  openai.com 发布页与官方 API 价目（美元价）
  - Anthropic Claude 5.6 / 5.5 / 5.2  anthropic.com 定价页（美元价）
  - 汇率 ...................... 取 6.70：2026-12-31 央行中间价 6.6988
                                （12-21 为 6.7083；12-31 前一交易日 6.6998）

已知时点差异（按调用时间戳自动处理，或在读表时留意）：
  - Hy4 在腾讯云 TokenHub 至 2026-12-31 按刊例价五折（2027-01-01 恢复原价）；
    这里按刊例全价，12-31 当天的 Hy4 调用会略高估
  - hy4-flash 的五折活动已于 2026-11-30 到期；Hy4.1 flash 的 API 价与 hy4-flash 相同。
    WorkBuddy 端 Hy4.1 flash 限免至 2027-01-31 只影响积分，不影响 API 刊例价估算
  - Gemini 3.8 Flash 的 $0.75 / $0.075 / $3.75 是 2026-12-31 前的引导价，
    2027-01-01（北京时间零点）起翻倍为 $1.50 / $0.15 / $7.50。RATES 记 2027 标准价，
    cost_* 按调用 ts 自动对 2026-12-31 及以前的调用折半
  - DeepSeek 按调用时间分峰谷：北京时间周一至周五（不含中国法定节假日）
    9:00-12:00、14:00-18:00 为高峰，三档价格全部 ×2；其余时段含周末和法定节假日
    全天为空闲（RATES 基础价）。没有时间戳的调用按空闲时段计
  - GPT-5.6 Terra、GPT-6.2 与 GPT-6.3 Astra 均按 ≤272K 短上下文档；
    超过阈值输入 / 缓存翻倍、输出 1.5 倍，本表不做长上下文加价
  - GPT-5.6 Sol 促销价已于 2026-11 月底到期，已恢复基准价 $5 / $0.50 / $30
  - Claude Haiku 5.5 按 ≤100K 短上下文档计；超过 100K 为 $0.50 / $0.05 / $2.50
  - MiniMax M3 按 ≤512K 短上下文档计（当前为永久五折价）；超过 512K 翻倍
  - Ling-3.2-flash 上线前两周免费期（约至 2026-11-19）已结束，现按刊例价计
  - `deepseek-flash` 当前已指向 `DeepSeek-V4.1-Flash-1214`，旧名 `deepseek-v4-flash`、
    `deepseek-v4-flash-vision-exp` 也按 Flash 价计费
  - codex-auto-review 是 Codex 自动审查的任务别名，官方按套餐计、不公布按量价；
    这里沿用中端档并标 approx，不冒充厂商刊例价
"""

import time

FX_USD_CNY = 6.70     # 2026-12-31 央行中间价 6.6988，取 6.70，见模块 docstring

RATES = {
    # 腾讯混元（腾讯云 TokenHub 刊例价，2026-12-31 复核）
    "hy4": (6.0, 0.3, 18.0, "腾讯云 TokenHub"),
    "hy4-preview": (6.0, 0.3, 18.0, "腾讯云 TokenHub"),
    # Hy4.1 flash 2026-12-24 发布，API 价与 Hy4 flash 相同（0.5 / 0.02 / 2）。
    "hy4.1-flash": (0.5, 0.02, 2.0, "腾讯云 TokenHub（Hy4.1 flash，与 Hy4 flash 同价）"),
    # hy4-flash 与 hy4 同族但价差 12 倍：不单列会被前缀匹配成 hy4 档。
    "hy4-flash": (0.5, 0.02, 2.0, "腾讯云 TokenHub 刊例价（hy4-flash）"),
    # 本地 WB 旧记录里的限免别名（credit=0）：仍按对应模型的 API 刊例价估算。
    "hy4flash-free": (0.5, 0.02, 2.0, "腾讯云 TokenHub 刊例价（Hy4 flash 限免别名）"),
    "hy4free": (6.0, 0.3, 18.0, "腾讯云 TokenHub 刊例价（Hy4 限免别名）"),
    # 腾讯云「计费概述（套餐订阅）」：Hy3 1 / 0.25 / 4 元每百万，2026-11-23 核对
    "hy3": (1.0, 0.25, 4.0, "腾讯云 TokenHub / 计费概述"),
    "hy3-preview": (1.0, 0.25, 4.0, "腾讯云 TokenHub / 计费概述"),
    # 智谱 GLM（bigmodel.cn/pricing 与官方定价文档，2026-12-21 复核）
    # GLM-5.4（Loop Transformer / 1M / 原生多模态）按量刊例价与 GLM-5.3 一致。
    "glm-5.4": (8.0, 2.0, 28.0, "智谱开放平台（GLM-5.4，与 5.3 同价）"),
    "glm-5.3": (8.0, 2.0, 28.0, "智谱开放平台"),
    "glm-5.3-flash": (0.8, 0.23, 2.8, "智谱开放平台"),
    "glm-5.3-flashx": (2.0, 0.57, 7.0, "智谱开放平台（GLM-5.3-FlashX）"),
    # 这两条是沿用上一代档位的近似值，没有单独的官方价可核，标记为 approx
    "glm-5.2": (8.0, 2.0, 28.0, "沿用 GLM-5.3 档（近似）"),
    "glm-5.1": (6.0, 1.3, 24.0, "沿用上一代 32K 档（近似）"),
    # DeepSeek 官方中文定价页直接给人民币价，别用美元折算再乘汇率（会高估 6%）；
    # RATES 记空闲时段：Flash 命中 0.02 / 未命中 1 / 输出 4；Pro 命中 0.15 / 未命中 4.5 / 输出 13.5。
    # 高峰时段三档全部 ×2，由 cost_* 按调用 ts 自动套用，见 _effective_rate。
    "deepseek-v4.1-flash": (1.0, 0.02, 4.0, "DeepSeek 官方中文页（空闲时段）"),
    "deepseek-v4-flash": (1.0, 0.02, 4.0, "DeepSeek 官方中文页（空闲时段）"),
    "deepseek-flash": (1.0, 0.02, 4.0, "DeepSeek 官方中文页（空闲时段）"),
    "deepseek-v4-pro": (4.5, 0.15, 13.5, "DeepSeek 官方中文页（V4 Pro 空闲时段）"),
    "deepseek-v4-flash-vision-exp": (1.0, 0.02, 4.0,
                                      "DeepSeek 官方中文页（旧名按 Flash 空闲时段计）"),
    # 蚂蚁百灵（官方人民币价，2026-12-31 复核；3.2-flash 免费期已结束）
    "ling-3.2-flash": (2.0, 0.4, 6.0, "蚂蚁百灵官方人民币价（Ling-3.2-flash）"),
    "ling-3.3-flash": (2.2, 0.22, 8.8, "蚂蚁百灵官方人民币价（Ling-3.3-flash）"),
    # 阶跃星辰 StepFun（开放平台国内人民币价，2026-12-21 核对）
    "step-5": (7.0, 0.7, 20.0, "阶跃星辰开放平台（Step 5）"),
    "step-5-preview": (7.0, 0.7, 20.0, "阶跃星辰开放平台（Step 5 Preview）"),
    # MiniMax（开放平台国内人民币价，2026-12-21 核对）
    "minimax-m4": (5.0, 0.3, 20.0, "MiniMax 开放平台国内 API 价（M4）"),
    "minimax-m4-highspeed": (10.0, 0.6, 40.0, "MiniMax 开放平台国内 API 价（M4 高速版）"),
    "minimax-m3.1-flash": (1.0, 0.10, 4.0, "MiniMax 开放平台国内 API 价（M3.1 Flash）"),
    "minimax-m3": (2.1, 0.42, 8.4, "MiniMax 开放平台国内 API 价（M3，≤512K 短上下文）"),
    # 阿里云通义千问（百炼国内人民币价，2026-12-21 核对）
    "qwen4-max": (10.0, 0.5, 30.0, "阿里云百炼国内 API 价（Qwen4-Max）"),
    "qwen3.8-max": (12.0, 1.5, 36.0, "阿里云百炼国内 API 价（Qwen3.8-Max，隐式缓存命中 1.5）"),
    # OpenAI（$ / 1M × FX）
    "gpt-6-luna": (0.10 * FX_USD_CNY, 0.01 * FX_USD_CNY, 0.50 * FX_USD_CNY, "OpenAI 价目"),
    "gpt-6.1-sol": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY, "OpenAI 价目"),
    "gpt-6.1-terra": (1.0 * FX_USD_CNY, 0.05 * FX_USD_CNY, 5.0 * FX_USD_CNY, "OpenAI 价目"),
    "gpt-6-astra": (10.0 * FX_USD_CNY, 1.0 * FX_USD_CNY, 50.0 * FX_USD_CNY, "OpenAI 价目"),
    # GPT-5.6 Sol 促销价（$4 / $0.40 / $20）已于 2026-11 月底到期，恢复基准价。
    "gpt-5.6-sol": (5.0 * FX_USD_CNY, 0.50 * FX_USD_CNY, 30.0 * FX_USD_CNY,
                    "OpenAI 价目（促销到期恢复基准价）"),
    # 2026-11-17 发布的 GPT-6.2 与 2026-12-11 发布的 GPT-6.3 Astra：
    # 官方价 $8 / $0.40 / $40 与 $2 / $0.10 / $10，均按 ≤272K 短上下文档计。
    "gpt-6.3-astra": (8.0 * FX_USD_CNY, 0.40 * FX_USD_CNY, 40.0 * FX_USD_CNY,
                      "OpenAI 价目（GPT-6.3 Astra，≤272K 短上下文）"),
    "gpt-6.2-astra": (8.0 * FX_USD_CNY, 0.40 * FX_USD_CNY, 40.0 * FX_USD_CNY,
                      "OpenAI 价目（GPT-6.2 发布页）"),
    "gpt-6.2-sol": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY,
                    "OpenAI 价目（GPT-6.2 发布页）"),
    "gpt-5.6-terra": (2.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 12.0 * FX_USD_CNY,
                      "OpenAI 价目（≤272K 短上下文）"),
    # Codex 自动审查的任务别名，官方按套餐计、没有公开按量刊例价；
    # 沿用中端档并标记近似，避免伪装成官方价（price_src -> approx）。
    "codex-auto-review": (4.0, 1.0, 12.0, "Codex 自动审查无官方按量价，沿用中端档（近似）"),
    # Gemini 实验变体没有单独官方价，沿用基础档并标 approx。
    "gemini-3.8-flash-exp-a": (1.50 * FX_USD_CNY, 0.15 * FX_USD_CNY, 7.50 * FX_USD_CNY,
                               "沿用 Gemini 3.8 Flash 档（近似，2027 标准价）"),
    # Kimi 国内 API 价（K3.2 Flash: 2/0.04/8，K3: 20/2/100，K3.1 Pro: 13/1.3/68，
    # 高速版: 26/1.3/136；2026-12-22 发布的 K3.2 Flash 全上下文统一单价）
    "kimi-k3.2-flash": (2.0, 0.04, 8.0, "Kimi 开放平台国内 API 价（K3.2 Flash）"),
    "kimi-k3": (20.0, 2.0, 100.0, "Kimi 开放平台国内 API 价（K3）"),
    "kimi-k3.1-pro": (13.0, 1.3, 68.0, "Kimi 开放平台国内 API 价"),
    "kimi-k3.1-pro-highspeed": (26.0, 1.3, 136.0, "Kimi 开放平台国内 API 价（高速版）"),
    # Anthropic（2026-12-31 复核；官方 ID 用连字符，保留点号别名防漏匹配）
    # Opus 5.6 / Sonnet 5.6 于 2026-12-21 发布，与上一代同价：$4 / $0.20 / $20、$2 / $0.10 / $10。
    "claude-opus-5-6": (4.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 20.0 * FX_USD_CNY,
                        "Anthropic 价目（Opus 5.6）"),
    "claude-opus-5.6": (4.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 20.0 * FX_USD_CNY,
                        "Anthropic 价目（Opus 5.6，点号别名）"),
    "claude-sonnet-5-6": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY,
                          "Anthropic 价目（Sonnet 5.6）"),
    "claude-sonnet-5.6": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY,
                          "Anthropic 价目（Sonnet 5.6，点号别名）"),
    "claude-sonnet-5": (2.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 10.0 * FX_USD_CNY, "Anthropic 价目"),
    "claude-opus-4.8": (5.0 * FX_USD_CNY, 0.50 * FX_USD_CNY, 25.0 * FX_USD_CNY, "Anthropic 价目"),
    "claude-haiku-5-5": (0.10 * FX_USD_CNY, 0.01 * FX_USD_CNY, 0.50 * FX_USD_CNY,
                         "Anthropic 价目（Haiku 5.5，≤100K 短上下文）"),
    "claude-haiku-5.5": (0.10 * FX_USD_CNY, 0.01 * FX_USD_CNY, 0.50 * FX_USD_CNY,
                         "Anthropic 价目（Haiku 5.5，点号别名）"),
    "claude-sonnet-5-5": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY,
                          "Anthropic 价目（Sonnet 5.5，缓存读 10-07 起减半）"),
    "claude-sonnet-5-5-medium": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY,
                                 "Anthropic 价目（Sonnet 5.5 medium 推理档，同标准价）"),
    "claude-sonnet-5.5": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY,
                          "Anthropic 价目（Sonnet 5.5，点号别名）"),
    "claude-sonnet-5.5-medium": (2.0 * FX_USD_CNY, 0.10 * FX_USD_CNY, 10.0 * FX_USD_CNY,
                                 "Anthropic 价目（Sonnet 5.5 medium，点号别名）"),
    "claude-opus-5-5": (4.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 20.0 * FX_USD_CNY,
                        "Anthropic 价目（Opus 5.5）"),
    "claude-opus-5.5": (4.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 20.0 * FX_USD_CNY,
                        "Anthropic 价目（Opus 5.5，点号别名）"),
    "claude-fable-5-2": (8.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 40.0 * FX_USD_CNY,
                         "Anthropic 价目（Fable 5.2）"),
    "claude-fable-5.2": (8.0 * FX_USD_CNY, 0.20 * FX_USD_CNY, 40.0 * FX_USD_CNY,
                         "Anthropic 价目（Fable 5.2，点号别名）"),
    # Google Gemini（Antigravity / AI Studio / Vertex AI Global 刊例价，2026-12-31 复核）
    # 3.8 Flash：2026-12-31 前引导价 $0.75 / $0.075 / $3.75，2027-01-01 起标准价
    # $1.50 / $0.15 / $7.50。RATES 记标准价，早于切点的调用由 _effective_rate 折半。
    "gemini-3.8-flash": (1.50 * FX_USD_CNY, 0.15 * FX_USD_CNY, 7.50 * FX_USD_CNY,
                         "Google 刊例价（3.8 Flash，2027-01-01 起标准价）"),
    "gemini-3.5-flash-lite": (0.30 * FX_USD_CNY, 0.03 * FX_USD_CNY, 2.50 * FX_USD_CNY,
                              "Google 刊例价（3.5 Flash-Lite）"),
    "gemini-helium": (1.50 * FX_USD_CNY, 0.075 * FX_USD_CNY, 7.50 * FX_USD_CNY,
                      "Google 刊例价（Helium，Global 标准档）"),
    "gemini-4-helium": (1.50 * FX_USD_CNY, 0.075 * FX_USD_CNY, 7.50 * FX_USD_CNY,
                        "Google 刊例价（Gemini 4 Helium 别名）"),
    "gemini-4-hydrogen": (1.50 * FX_USD_CNY, 0.075 * FX_USD_CNY, 7.50 * FX_USD_CNY,
                          "Google 刊例价（4 Hydrogen，Global 标准档）"),
    "gemini-4-neon": (3.00 * FX_USD_CNY, 0.15 * FX_USD_CNY, 15.0 * FX_USD_CNY,
                      "Google 刊例价（4 Neon，2026-11-18 发布）"),
    "gemini-4-carbon": (4.00 * FX_USD_CNY, 0.20 * FX_USD_CNY, 20.0 * FX_USD_CNY,
                        "Google 刊例价（4 Carbon，Global 标准档）"),
    # 这两个后缀是 Antigravity 内部的路由 / 计费变体，没有单独公开价；
    # 按同族标准档近似，price_src 会标 approx，不冒充官方价。
    "gemini-3.8-flash-n": (1.50 * FX_USD_CNY, 0.15 * FX_USD_CNY, 7.50 * FX_USD_CNY,
                           "Antigravity 路由后缀，按 3.8 Flash 标准档近似（2027 标准价）"),
    "gemini-3.8-flash-tiered": (1.50 * FX_USD_CNY, 0.15 * FX_USD_CNY, 7.50 * FX_USD_CNY,
                                "Antigravity 分级计费后缀，按 3.8 Flash 标准档近似（2027 标准价）"),
}
# 未收录模型的中端保守档：只用于排序，不代表任何厂商报价。
FALLBACK = (4.0, 1.0, 12.0, "未收录，按中端档估算")


def canon(name):
    """模型名归一：大小写、空格、下划线不影响匹配；点号保留（gpt-6.1-sol）。"""
    s = (name or "").strip().lower()
    for ch in (" ", "_", "/", ":"):
        s = s.replace(ch, "-")
    while "--" in s:
        s = s.replace("--", "-")
    return s.strip("-")


# DeepSeek 峰谷（2026-12-31 核对 api-docs.deepseek.com 中文定价页）：
# 北京时间周一至周五（不含中国法定节假日）09:00-12:00、14:00-18:00 为高峰，
# 三档价格均为空闲时段基础价的 2 倍；其余时段（含周末与法定节假日全天）为空闲。
DEEPSEEK_PEAK_MULT = 2.0

# 国务院办公厅 2026 / 2027 年部分节假日安排（放假日期，含落在周末的日期）。
# 官方 DeepSeek 规则按「周一至周五（不含法定节假日）」判断，调休上班的周末仍按
# 周末算空闲；未收录年份只按周一至周五判断（届时需补当年安排）。
CN_HOLIDAYS = frozenset((
    # 2026
    "2026-01-01", "2026-01-02", "2026-01-03",
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
    "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
    "2026-04-04", "2026-04-05", "2026-04-06",
    "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    "2026-06-19", "2026-06-20", "2026-06-21",
    "2026-09-25", "2026-09-26", "2026-09-27",
    "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04", "2026-10-05",
    "2026-10-06", "2026-10-07",
    # 2027
    "2027-01-01", "2027-01-02", "2027-01-03",
    "2027-02-05", "2027-02-06", "2027-02-07", "2027-02-08", "2027-02-09",
    "2027-02-10", "2027-02-11", "2027-02-12", "2027-02-13",
    "2027-04-03", "2027-04-04", "2027-04-05",
    "2027-05-01", "2027-05-02", "2027-05-03", "2027-05-04", "2027-05-05",
    "2027-06-09",
    "2027-09-15",
    "2027-10-01", "2027-10-02", "2027-10-03", "2027-10-04", "2027-10-05",
    "2027-10-06", "2027-10-07",
))

# Gemini 3.8 Flash 引导价截止 2026-12-31，2027-01-01 00:00（北京时间）起标准价翻倍。
# RATES 记标准价；调用 ts 早于切点按半价，来源列换成引导价口径。
_GEMINI_38_CUTOVER_MS = 1798732800000   # 2026-12-31T16:00:00Z = 2027-01-01 00:00 +08:00
_GEMINI_38_INTRO = {
    "gemini-3.8-flash": "Google 刊例价（3.8 Flash 引导价，2026-12-31 前）",
    "gemini-3.8-flash-exp-a": "沿用 Gemini 3.8 Flash 档（近似，引导价至 2026-12-31）",
    "gemini-3.8-flash-n": "Antigravity 路由后缀，按 3.8 Flash 引导档近似（至 2026-12-31）",
    "gemini-3.8-flash-tiered": "Antigravity 分级计费后缀，按 3.8 Flash 引导档近似（至 2026-12-31）",
}


def _ts_ms(ts):
    """调用时间戳归一成毫秒；支持秒 / 毫秒 / 微秒，缺失或非法返回 0。"""
    try:
        t = float(ts)
    except (TypeError, ValueError):
        return 0.0
    if t <= 0:
        return 0.0
    while t > 1e14:        # 微秒 / 纳秒
        t /= 1000.0
    if t < 1e11:          # 秒
        t *= 1000.0
    return t


_DEEPSEEK_PEAK_CACHE = {}


def deepseek_is_peak(ts):
    """ts（秒或毫秒时间戳）是否处于 DeepSeek 高峰时段；无时间戳按空闲返回 False。"""
    t = _ts_ms(ts)
    if not t:
        return False
    bk = int(t // 900000)        # 15 分钟桶：峰段边界都在整点，桶内判断一致
    v = _DEEPSEEK_PEAK_CACHE.get(bk)
    if v is not None:
        return v
    try:
        tm = time.gmtime(t / 1000.0 + 28800.0)   # 转北京时间（UTC+8），不依赖本机时区
    except (OverflowError, OSError, ValueError):
        return False
    peak = False
    if tm.tm_wday < 5:
        sec = tm.tm_hour * 3600 + tm.tm_min * 60 + tm.tm_sec
        if (9 * 3600 <= sec < 12 * 3600) or (14 * 3600 <= sec < 18 * 3600):
            dk = "%04d-%02d-%02d" % (tm.tm_year, tm.tm_mon, tm.tm_mday)
            peak = dk not in CN_HOLIDAYS
    if len(_DEEPSEEK_PEAK_CACHE) < 4096:
        _DEEPSEEK_PEAK_CACHE[bk] = peak
    return peak


def _effective_rate(key, r, ts):
    """按调用时间（秒/毫秒时间戳）套用峰谷或生效日期差异；ts 缺失按基础价。"""
    if key is None or ts is None:
        return r
    t = _ts_ms(ts)
    if not t:
        return r
    if key.startswith("deepseek-"):
        if deepseek_is_peak(t):
            m = DEEPSEEK_PEAK_MULT
            return (r[0] * m, r[1] * m, r[2] * m,
                    r[3].replace("空闲时段", "高峰时段"))
        return r
    intro = _GEMINI_38_INTRO.get(key)
    if intro is not None and t < _GEMINI_38_CUTOVER_MS:
        return (r[0] * 0.5, r[1] * 0.5, r[2] * 0.5, intro)
    return r


# 长 key 优先，避免 glm-5.3 抢 glm-5.3-flash。原先每次调用 rates_for 都要
# 现排一次 key——/stats 一次要算 1.7 万次调用，光排序就占几十毫秒。
_KEYS_BY_LEN = sorted(RATES, key=len, reverse=True)
_RATE_CACHE = {}       # 归一后的模型名 -> (基础档位元组, 命中的 RATES key 或 None)
_CANON_CACHE = {}
_RAW_RATE_CACHE = {}   # 原始模型名 -> (档位元组, key) 或 None（单次 dict 命中，热路径免二次查表）
_MISS = object()


def _canon_cached(name):
    k = _CANON_CACHE.get(name)
    if k is None:
        k = canon(name)
        if len(_CANON_CACHE) < 512:
            _CANON_CACHE[name] = k
    return k


def _resolve_fast(model):
    """原始模型名 -> (基础档位, 命中的 RATES key, 是否存在时段/日期价差)；空模型返回 None。"""
    raw_hit = _RAW_RATE_CACHE.get(model, _MISS)
    if raw_hit is not _MISS:
        return raw_hit
    k = _canon_cached(model)
    if not k:
        if len(_RAW_RATE_CACHE) < 512:
            _RAW_RATE_CACHE[model] = None
        return None
    ent = _RATE_CACHE.get(k)
    if ent is None:
        r = RATES.get(k)
        key = k if r else None
        if not r:
            r = FALLBACK
            for kk in _KEYS_BY_LEN:
                if k == kk or k.startswith(kk + "-"):
                    r = RATES[kk]
                    key = kk
                    break
        time_dep = bool(key and (key.startswith("deepseek-") or key in _GEMINI_38_INTRO))
        ent = (r, key, time_dep)
        if len(_RATE_CACHE) < 512:
            _RATE_CACHE[k] = ent
    if len(_RAW_RATE_CACHE) < 512:
        _RAW_RATE_CACHE[model] = ent
    return ent


def _resolve(model):
    """原始模型名 -> (基础档位, 命中的 RATES key)；空模型返回 None。"""
    ent = _resolve_fast(model)
    return (ent[0], ent[1]) if ent else None


def rates_for(model, ts=None):
    """返回 (输入, 缓存命中, 输出, 来源)；未收录返回 FALLBACK。

    ts 为调用时间（秒或毫秒时间戳，可缺省）：用于 DeepSeek 峰谷倍率与
    Gemini 3.8 Flash 引导价 / 标准价切换；缺省按基础价（空闲 / 标准价）。
    """
    ent = _resolve_fast(model)
    if not ent:
        return None
    r, key, time_dep = ent
    if not time_dep or ts is None:
        return r
    return _effective_rate(key, r, ts)


def _norm_tokens(pin, hit, pout):
    if type(pin) is not int:
        pin = int(pin or 0)
    if type(hit) is not int:
        hit = int(hit or 0)
    if type(pout) is not int:
        pout = int(pout or 0)
    if pin < 0:
        pin = 0
    if pout < 0:
        pout = 0
    if hit < 0:
        hit = 0
    elif hit > pin:
        hit = pin
    return pin, hit, pout


def cost_split(model, pin, hit, pout, ts=None):
    """把一次调用的成本拆成三段：(未命中输入, 缓存命中, 输出)，单位元。

    分开算是为了回答「钱花在哪儿」：缓存读便宜但量极大时照样是主要成本，
    只给一个总数会让人误以为「命中率 96%，没什么可优化的」。
    ts 用于 DeepSeek 峰谷与 Gemini 3.8 Flash 生效日期切换，缺省按基础价。
    """
    ent = _resolve_fast(model)
    if not ent:
        return None
    r, key, time_dep = ent
    if time_dep and ts is not None:
        r = _effective_rate(key, r, ts)
    if not (type(pin) is int and type(hit) is int and type(pout) is int
            and pin >= 0 and pout >= 0 and 0 <= hit <= pin):
        pin, hit, pout = _norm_tokens(pin, hit, pout)
    return ((pin - hit) * r[0] * 1e-6, hit * r[1] * 1e-6, pout * r[2] * 1e-6)


def cost_parts_cny(model, pin, hit, pout, ts=None):
    """一次解析同时返回 (未命中输入, 缓存命中, 输出, 总成本)，与 cost_split / cost_cny 逐位一致。"""
    ent = _resolve_fast(model)
    if not ent:
        return None
    r, key, time_dep = ent
    if time_dep and ts is not None:
        r = _effective_rate(key, r, ts)
    if not (type(pin) is int and type(hit) is int and type(pout) is int
            and pin >= 0 and pout >= 0 and 0 <= hit <= pin):
        pin, hit, pout = _norm_tokens(pin, hit, pout)
    a = (pin - hit) * r[0]
    b = hit * r[1]
    c = pout * r[2]
    return (a * 1e-6, b * 1e-6, c * 1e-6, (a + b + c) * 1e-6)


def cost_cny(model, pin, hit, pout, ts=None):
    """一次调用的估算成本（元）。model 为空返回 None，其余一律给数（含 fallback）。

    ts 用于 DeepSeek 峰谷与 Gemini 3.8 Flash 生效日期切换，缺省按基础价。
    """
    ent = _resolve_fast(model)
    if not ent:
        return None
    r, key, time_dep = ent
    if time_dep and ts is not None:
        r = _effective_rate(key, r, ts)
    if not (type(pin) is int and type(hit) is int and type(pout) is int
            and pin >= 0 and pout >= 0 and 0 <= hit <= pin):
        pin, hit, pout = _norm_tokens(pin, hit, pout)
    return ((pin - hit) * r[0] + hit * r[1] + pout * r[2]) * 1e-6


def price_src(model):
    """价格来源：list=官方刊例价 / approx=沿用上一代的近似档 / fallback=未收录。"""
    ent = _resolve_fast(model)
    if not ent:
        return "none"
    r = ent[0]
    if r is FALLBACK:
        return "fallback"
    return "approx" if "近似" in r[3] else "list"


if __name__ == "__main__":
    cases = [
        ("Hy4", 1_000_000, 0, 0, 6.0),
        ("Hy4", 1_000_000, 1_000_000, 0, 0.3),
        ("Hy4 preview", 0, 0, 1_000_000, 18.0),
        ("GLM-5.4", 1_000_000, 500_000, 1_000_000, 8.0 * 0.5 + 2.0 * 0.5 + 28.0),
        ("GLM-5.3", 1_000_000, 0, 0, 8.0),
        ("GLM-5.3-Flash", 1_000_000, 500_000, 1_000_000, 0.8 * 0.5 + 0.23 * 0.5 + 2.8),
        ("gpt-6-luna", 1_000_000, 0, 0, 0.10 * FX_USD_CNY),
        ("gpt-6.1-sol", 1_000_000, 1_000_000, 0, 0.10 * FX_USD_CNY),
        ("gpt-5.6-sol", 1_000_000, 0, 1_000_000, 35.0 * FX_USD_CNY),
        ("DeepSeek-V4.1-Flash", 1_000_000, 0, 0, 1.0),
        ("DeepSeek-V4-Pro", 1_000_000, 1_000_000, 1_000_000, 0.15 + 13.5),
        ("Ling-3.2-flash", 0, 0, 1_000_000, 6.0),
        ("Ling-3.3-flash", 1_000_000, 0, 0, 2.2),
        ("Hy4.1 flash", 1_000_000, 1_000_000, 1_000_000, 0.02 + 2.0),
        ("Kimi-K3.2-Flash", 1_000_000, 0, 1_000_000, 2.0 + 8.0),
        ("GLM-5.3-FlashX", 1_000_000, 0, 0, 2.0),
        ("Claude-Opus-5.6", 1_000_000, 0, 1_000_000, (4.0 + 20.0) * FX_USD_CNY),
        ("Claude-Sonnet-5.6", 1_000_000, 0, 1_000_000, (2.0 + 10.0) * FX_USD_CNY),
        ("Step-5-Preview", 1_000_000, 0, 0, 7.0),
        ("MiniMax-M4", 1_000_000, 1_000_000, 1_000_000, 0.3 + 20.0),
        ("MiniMax-M4-Highspeed", 1_000_000, 0, 0, 10.0),
        ("Qwen4-Max", 1_000_000, 1_000_000, 1_000_000, 0.5 + 30.0),
        ("Unknown-Model-X", 1_000_000, 0, 0, 4.0),
        ("Hy3", 1_000_000, 1_000_000, 1_000_000, 0.25 + 4.0),
        ("GPT-6.3 Astra", 1_000_000, 0, 0, 8.0 * FX_USD_CNY),
        ("GPT-6.2 Astra", 1_000_000, 0, 0, 8.0 * FX_USD_CNY),
        ("GPT-6.2 Sol", 1_000_000, 1_000_000, 0, 0.10 * FX_USD_CNY),
        ("GPT-5.6 Terra", 0, 0, 1_000_000, 12.0 * FX_USD_CNY),
        ("Gemini-Helium", 1_000_000, 1_000_000, 1_000_000, (0.075 + 7.50) * FX_USD_CNY),
        ("Gemini-4-Carbon", 1_000_000, 0, 0, 4.00 * FX_USD_CNY),
        ("Gemini-3.8-Flash", 1_000_000, 0, 0, 1.50 * FX_USD_CNY),
        ("Gemini-3.8-Flash-Exp-A", 1_000_000, 0, 0, 1.50 * FX_USD_CNY),
        ("Gemini-3.5-Flash-Lite", 1_000_000, 0, 0, 0.30 * FX_USD_CNY),
        ("Claude-Opus-5.5", 1_000_000, 1_000_000, 1_000_000, (0.20 + 20.0) * FX_USD_CNY),
        ("Claude-Fable-5-2", 1_000_000, 0, 0, 8.00 * FX_USD_CNY),
        ("Claude-Haiku-5-5", 1_000_000, 0, 0, 0.10 * FX_USD_CNY),
        ("Kimi-K3", 1_000_000, 0, 0, 20.0),
        ("Kimi-K3.1-Pro", 1_000_000, 1_000_000, 1_000_000, 1.3 + 68.0),
        ("codex-auto-review", 1_000_000, 0, 0, 4.0),
    ]
    for model, pin, hit, pout, want in cases:
        got = cost_cny(model, pin, hit, pout)
        ok = abs(got - want) < 1e-6
        print(f"{'PASS' if ok else 'FAIL'}  {model:20s} ¥{got:.4f} 期望 ¥{want:.4f} "
              f"src={price_src(model)}")
        assert ok, model
    assert price_src("glm-5.4") == "list"
    assert price_src("glm-5.3") == "list"
    assert price_src("glm-5.2") == "approx"
    assert price_src("Step-5-Preview") == "list"
    assert price_src("Unknown-Model-X") == "fallback"

    # 生效日期：Gemini 3.8 Flash 2026-12-31 前引导价，2027-01-01 00:00 北京时间起标准价
    pre = 1798682400000    # 2026-12-31 10:00 +08:00
    cut = 1798732800000    # 2027-01-01 00:00 +08:00
    for m in ("Gemini-3.8-Flash", "Gemini-3.8-Flash-Exp-A", "gemini-3.8-flash-n",
              "gemini-3.8-flash-tiered"):
        assert abs(cost_cny(m, 1_000_000, 0, 0, pre) - 0.75 * FX_USD_CNY) < 1e-9
        assert abs(cost_cny(m, 1_000_000, 0, 0, cut) - 1.50 * FX_USD_CNY) < 1e-9
    assert abs(cost_cny("Gemini-3.8-Flash", 1_000_000, 0, 1_000_000, pre)
               - (0.75 + 3.75) * FX_USD_CNY) < 1e-9
    assert abs(cost_cny("Gemini-3.8-Flash", 1_000_000, 1_000_000, 0, pre)
               - 0.075 * FX_USD_CNY) < 1e-9

    # DeepSeek 峰谷：周四 10:00 高峰 ×2；12:00 边界起空闲；元旦/周末空闲；秒与毫秒一致
    assert deepseek_is_peak(pre) is True
    assert deepseek_is_peak(pre / 1000.0) is True
    assert deepseek_is_peak(1798689600000) is False   # 12:00
    assert deepseek_is_peak(1798693200000) is False   # 13:00
    assert deepseek_is_peak(1798711200000) is False   # 18:00
    assert deepseek_is_peak(1798768800000) is False   # 2027-01-01 10:00 元旦
    assert deepseek_is_peak(1799028000000) is True    # 2027-01-04 周一 10:00
    assert deepseek_is_peak(1799460000000) is False   # 2027-01-09 周六 10:00
    assert deepseek_is_peak(1790820000000) is False   # 2026-10-01 周四 国庆
    assert abs(cost_cny("DeepSeek-V4.1-Flash", 1_000_000, 0, 0, pre) - 2.0) < 1e-9
    assert abs(cost_cny("DeepSeek-V4.1-Flash", 1_000_000, 0, 0, 1798689600000) - 1.0) < 1e-9
    assert abs(cost_cny("DeepSeek-V4-Pro", 1_000_000, 1_000_000, 1_000_000, pre)
               - (0.30 + 27.0)) < 1e-9
    _ps = cost_split("deepseek-flash", 1_000_000, 500_000, 1_000_000, pre)
    _os = cost_split("deepseek-flash", 1_000_000, 500_000, 1_000_000, None)
    assert all(abs(a - b) < 1e-9 for a, b in zip(_ps, (1.0, 0.02, 8.0)))
    assert all(abs(a - b) < 1e-9 for a, b in zip(_os, (0.5, 0.01, 4.0)))
    assert rates_for("DeepSeek-V4-Pro", pre)[3].endswith("高峰时段）")
    assert rates_for("DeepSeek-V4-Pro", 1798689600000)[3].endswith("空闲时段）")
    print("pricing 自测全过")
