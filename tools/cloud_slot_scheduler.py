#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""云端时段调度器 v2 —— 全天候闭环版（2026-11-07 改造）

为什么要 v2
-----------
v1 只在 08:00-11:45 / 13:00-15:48 两段长驻，时段外（12:00·14:01·16:00 两小时汇总、
21:38·22:38 外盘、22:50 晚间）全部裸靠 cron 触发；而 GitHub 对本仓库的 schedule
存在系统性延迟与丢弃（实测 cron 名义时刻与 run 实际启动时刻相差数小时），导致：
  1. push job 的 `case $H:$M` 按"启动时刻"判槽 → 延迟后判错槽或判成 watch；
  2. 上午 08:20/08:30/10:00 与收盘 15:00 常年整段缺失（11-06 实测缺 warn/pre/hourly10/eod）；
  3. 周末 11-07 全天 0 次 schedule，休市日新闻彻底断供。

v2 的三条改造
-------------
1. 判槽不再看"run 启动时刻"，只看"现在北京时间该跑什么 + 今天还欠什么"——
   任何一次 cron 命中（哪怕延迟到 10:00）都能把欠的槽补齐（受补跑宽容窗约束）。
2. 时刻表扩到全天：08:20 … 22:50，含 12:00/14:01/16:00 news2h、21:38/22:38 ext、22:50 evening。
3. 判槽权威唯一：起点用"滚动占段"而非固定三段班次（见下节）。

滚动占段（2026-11-07 二次改造，替代原来的 am/pm/night 三段）
------------------------------------------------------------
原三段班次的毛病：11-06 真实发生的 17:15 与 21:06 两次触发，被 pm 的 16:30 结束
和 night 的 21:15 开始这两条边界挡在门外，收盘复盘与晚间外盘整段丢失。
现在的规则：
  · 启动门槛 = "接下来这个滚动窗口里还有没有待跑槽"，不是"现在在不在班次里"；
  · 有槽就占段，吃满 ROLL_MINUTES=300 分钟，段尾 ROLL_TAIL_MINUTES=45 分钟内
    能接上下一槽就顺延（上限 DAY_END 23:55）；
  · 正常退出清 marker，排队中的同类 run 立刻接手（concurrency 串行 + 不清 marker
    会被 seg_end+600s 宽限白白挡住）；
  · 无槽则秒退且不提交状态，不白占 runner。
副产物：凌晨触发的 run 会一路守到早盘第一个槽，早盘不必再赌一次 cron。

补跑（backfill）
----------------
启动时先扫描"名义时刻已到、且仍在宽容窗内、但 slot_done 里没有"的槽，按时间顺序补跑。
宽容窗按槽分档：auction 只有 2 分钟（竞价数据有时效，宁缺毋滥），warn/pre 60 分钟、
eod 120 分钟、其余 60 分钟。超窗不补——宁可缺口，也不推过时内容。

并发安全
--------
1. 班次 marker（tools/data/sched_active.json）：同一天同一班次已有存活调度时本 run 秒退；
   存活判定按"班次结束时刻 + 10 分钟"计算，不再用固定 3.8 小时（pm 段 4.5 小时会被误判过期）。
2. 重复推送最终由主程序内部 slot_done / eod_status.json 兜住，本脚本不另设内容去重。
3. 每个槽跑完立即 git add tools/data/ + commit + pull --rebase + push，跨 run 状态一致。

自检
----
`python3 cloud_slot_scheduler.py --selftest` 用注入的固定时刻跑判定逻辑，
不联网、不推送，输出每个场景应选槽位与补跑清单，全 PASS 才退出 0。
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import time

BJ = datetime.timezone(datetime.timedelta(hours=8))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, 'tools', 'data')
MARKER = os.path.join(DATA_DIR, 'sched_active.json')
# 本 run 的段名（acquire_segment 成功后写入）；_touch_marker 靠它判断
# 「这份标记还是我的吗」——不是我的就一个字节都不许改。
_CUR_SEG = ''
_CUR_DATE = ''
# 本段的 end（ISO）；远端标记被自己写坏时用它原地重建，不用再猜
_CUR_END = ''
# 本次 run 真正执行过的槽数；workflow 的接力 step 靠它判断"这一棒有没有价值"
_EXEC_N = 0
SLOT_DONE = os.path.join(DATA_DIR, 'slot_done.json')
# 收盘复盘另用一套去重：主程序 eod_push_done() 读的是仓库根 data/eod_status.json
# （结构 {"date": "YYYY-MM-DD", "pushed_at": ...}），不是 tools/data/slot_done.json。
EOD_STATUS = os.path.join(ROOT, 'data', 'eod_status.json')
PY = sys.executable or 'python3'

# ---------------------------------------------------------------- 全天时刻表
# (时, 分, 槽位, 准时窗口分钟, 补跑宽容分钟) —— 全部北京时间
# 准时窗口：该槽在此区间内被选中的"正点"范围
# 补跑宽容：迟到超过该分钟数不再补跑（避免把盘前内容推到盘中）
FIXED_SLOTS = [
    (9, 12, 'warn', 8, 45),      # 消息面点火预判（v80-E2：08:20 -> 09:12，竞价前最后一枪，
                                   #   09:25 竞价卡接着做验证；08:20 时点离竞价太远，点火无法验证）
    (7, 50, 'ext', 80, 10),       # 外盘窗口·早盘（2026-11-28 修：窗口只有 20 分钟根本轮不到——
                                   #   凌晨段多在 07:2x 让位、下一段 08:4x 才起跑，pick_slot 又先选 lag 更小的
                                   #   pre，ext 连续三天只在 09:31 留「漏推」痕。窗口放到 07:50-09:00，pre 跑完
                                   #   （约 08:58）本段下一轮就轮到 ext，卡仍在 09:12 warn 之前落地）
    (8, 30, 'pre', 20, 60),        # 盘前速递
    (9, 25, 'auction', 3, 2),      # 竞价观察：严格 09:25-09:27，超窗绝不补
    # 2026-12-23 用户指令：删除主线档位（09:45 stage）与盘中风险体检（10:35/13:35 risk）两个槽，整槽摘掉。
    (9, 32, 'w2s', 5, 8),        # 弱转强捕获：创业板平开/低开走高。09:32 起跑（lag=0 先于 09:35 open），
                                   #   窗口到 09:37、最晚补到 09:40；再晚买点已失效
    (9, 35, 'open', 5, 10),       # 开盘验证·30分钟定调（过点不补：10 分钟后已没意义）
    (10, 0, 'hourly', 20, 60),     # 盘中解读
    (10, 20, 'pulse', 15, 60),      # 盘中全景四览（涨跌全景/板块轮动/技术池/暗线）
    (10, 30, 'newsfire', 20, 60),  # 新闻发酵
    (10, 45, 'flow', 6, 0),
    (11, 0, 'hourly', 20, 60),
    (11, 30, 'noon', 20, 60),      # 午间作战
    (11, 40, 'news', 20, 60),      # 午间事件简报
    (13, 10, 'pmopen', 5, 12),    # 午后接力·钱往哪去（13:00 hourly 刚推完，隔 10 分钟再出这条；
                                   #   过点不补，别撞 13:30 newsfire）
    (13, 0, 'hourly', 20, 60),
    (13, 30, 'newsfire', 20, 60),
    (13, 50, 'pulse', 10, 60),      # 盘中全景四览（午后档）
    (14, 0, 'hourly', 20, 60),
    (14, 30, 'preclose', 5, 10),  # 尾盘定调·今晚留不留（2026-12-14 重设计，过点不补，15:00 后再推是废卡）
    (14, 50, 'tail3', 20, 60),     # 尾盘三只·技术派小白版（2026-11-30 用户改：14:50-14:58 窗口，8个月高点带+低位横盘+缠论）
    (15, 0, 'eod', 45, 120),       # 收盘复盘（窗口长，允许补跑）
    (15, 10, 'news', 20, 60),      # 尾盘事件简报
    (15, 20, 'cycle', 20, 60),     # 多周期视角研判
    (16, 25, 'darkline', 20, 60),
    (17, 0, 'atrack', 20, 60),      # 竞价账本·15个交易日跟踪（2026-11-29 新增，替代周日因子体检；窗口 17:00-17:20）  # 暗线情报与爆发点预警（收盘后挖次日可跟踪的暗线）
    # 2026-12-11 用户指令：删除信号账本推送。整槽摘掉，不再自动出卡/推送。
    # (17, 20, 'sigbook', 20, 60),   # 信号账本·模块成色（2026-12-03 新增）：所有卡点的票统一结算，
    #                                #   T+5 按收盘/止损出场算，17:00 账本跑完接着出这张，回答哪张卡在赚钱
    (15, 40, 'pool', 20, 60),      # 双池选股（周期池/五日线池，2026-11-22 用户新增）
    (20, 5, 'notice', 20, 90),     # 20:05 全市场公告利好晚报（2026-11-16 用户新增：晚间复盘当天
                                   #   盘后到次日披露的全市场公告，只挑对个股有实质利好的）
    (20, 0, 'stwatch', 15, 30),    # 20:00 ST 风险预警（2026-12-14 用户指令：20:30 -> 20:00，踩雷规避要赶在
                                   #   睡前看完）。只扫今晚公告里的退市风险警示/其他风险警示/净资产为负/非标审计/
                                   #   资金占用/立案调查，命中才推；notice(20:05) 窗口到 20:25，即使 ST 占用到 20:10
                                   #   晚报仍有 15 分钟余量，两个槽不会互相饿死
    # 2026-12-15 用户指令：ST 风险预警每天只推一次（20:00），盘前 08:52 补扫槽整槽摘除。
    # 原先 08:52 槽 + 主程序未把 stwatch 纳入 slot_done 去重，推送后不写键，下一棒 backfill 又当漏槽补跑，
    # 一天被推多次。现在去重键由主程序在推送成功后写入（与 auction/pre 等同口径），盘前补扫不再保留。
    # 产业专题·盘中实时监控（2026-12-16 由晚 21:15 复盘档改为盘中三档）：当日最强新题材分层解读。
    # 10:25 紧跟 pulse10:20；13:25 避开 newsfire13:30；14:25 避开 preclose14:30。窗口 15 分钟，最晚补跑 40 分钟。
    (10, 25, 'themetopic', 15, 40), (13, 25, 'themetopic', 15, 40), (14, 25, 'themetopic', 15, 40),
    (21, 5, 'orgsurvey', 12, 30),  # 机构调研精选（2026-12-28 用户拍板）：交易日盘后纪要较全后出，
                                   #   上限5只深度+TOP8热度榜，无新增深度也发榜；slot_done 当日一次、
                                   #   art_code 跨日去重。正点窗 21:05-21:17，迟到补跑到 21:35，
                                   #   主动让开 21:38 外盘；主程序仅交易日跑，周末由调度器周末分支隔离。
    (21, 38, 'ext', 10, 40),       # 外盘窗口（原先裸靠 cron）
    (22, 38, 'ext', 10, 40),
    (22, 50, 'evening', 20, 60),   # 晚间消息汇总（原先裸靠 cron）
    # 指数四度空间·半小时档（2026-12-03 用户新增）：交易时段每半小时一次，看指数钱堆在哪、
    # 谁在涨、领涨那只凭什么涨。
    # 时点定 :38 / :08 而不是 :45 / :15：pick_slot 里 watch（15 分钟一扫）占 :00/:15/:30/:45，
    # 正点槽放在 :15/:45 会把那次异动扫描吞掉（v1 漏 10:15/13:15 就是这个原因）。
    # :38 紧跟 break(:37) 起跑、watch(:30) 已过；:08 紧跟 break(:07)，撞到 hourly/pmopen/
    # newsfire 宽窗口时它们 lag 更大，会自然顺延（这些槽宽容 60 分钟，不会漏）。
    # 窗口 6 分钟、最晚补 8 分钟：再晚下一档就到了，旧轮廓没意义；每档只跑 30 秒级，不占段。
    (9, 38, 'idx30', 6, 8), (10, 8, 'idx30', 6, 8), (10, 38, 'idx30', 6, 8), (11, 8, 'idx30', 6, 8),
    (11, 38, 'idx30', 6, 8), (13, 8, 'idx30', 6, 8), (13, 38, 'idx30', 6, 8), (14, 8, 'idx30', 6, 8),
    (14, 38, 'idx30', 6, 8),
    # 盘中突发实时（2026-11-30 用户新增）：每15分钟一扫新突发/政策，仅新事件才推；
    # 偏移 :07/:22/:37/:52 避开 watch 的 :00/:15/:30/:45；late=0 过点不补（突发过时即废）。
    (9, 37, 'break', 6, 0), (9, 52, 'break', 6, 0),
    (10, 7, 'break', 6, 0), (10, 22, 'break', 6, 0), (10, 37, 'break', 6, 0), (10, 52, 'break', 6, 0),
    (11, 7, 'break', 6, 0), (11, 22, 'break', 6, 0),
    (13, 7, 'break', 6, 0), (13, 22, 'break', 6, 0), (13, 37, 'break', 6, 0), (13, 52, 'break', 6, 0),
    (14, 7, 'break', 6, 0), (14, 22, 'break', 6, 0), (14, 37, 'break', 6, 0), (14, 52, 'break', 6, 0),
    # 盘中买点·实时（2026-12-03 新增）：昨日涨停、今日回踩 1%~3% 黄金坑的票，扫到就推、无新买点静默。
    # 时点 :42 紧跟 break(:37) 起跑、避开 watch(:45) 与 hourly/pmopen/newsfire 的整点/:30 宽窗口；
    # 三档 10:42（上午分时约 72 根，滚动四度空间可出图）/13:42/14:42（避开 14:50 tail3）。
    # 每档只扫一次、窗口 6 分钟、最晚补 15 分钟；过点不补（盘中买点时效短）。
    (10, 42, 'buypoint', 6, 15), (13, 42, 'buypoint', 6, 15), (14, 42, 'buypoint', 6, 15),
    # 指标共振买入·实时（2026-12-19 新增）：KDJ(13,3,3)+MACD(8,21,5) 双指标共振，纯规则不调模型。
    # :43 紧跟 buypoint(:42) 错峰 1 分钟串行，避开 watch(:45) 与 break(:37/:52)；三档 10:43/13:43/14:43。
    (10, 43, 'indbuy', 6, 15), (13, 43, 'indbuy', 6, 15), (14, 43, 'indbuy', 6, 15),
    # 在炒什么（2026-12-31 用户新增）：盘中每 10 分钟自动扫描「在炒什么」主题结构，
    # 由主程序按结构指纹判异动——主题/涨停数/龙头/上卡个股没变化就静默不推，变了才推
    #（自动扫描·异动才推，不无脑刷屏；当天第一扫出全景基线）。
    # 时点 :02/:12/:22/:32/:42/:52；与 break(:22/:52) 同刻时 break 先跑、hot 下一 tick 顺延 1 分钟，
    # 与 buypoint/indbuy(:42/:43) 同刻时 hot 顺延到 :44（窗口 5 分钟盖得住）；late=0 过点不补（在炒状态过时即废）。
    (9, 32, 'hot', 5, 0), (9, 42, 'hot', 5, 0), (9, 52, 'hot', 5, 0),
    (10, 2, 'hot', 5, 0), (10, 12, 'hot', 5, 0), (10, 22, 'hot', 5, 0),
    (10, 32, 'hot', 5, 0), (10, 42, 'hot', 5, 0), (10, 52, 'hot', 5, 0),
    (11, 2, 'hot', 5, 0), (11, 12, 'hot', 5, 0), (11, 22, 'hot', 5, 0),
    (13, 2, 'hot', 5, 0), (13, 12, 'hot', 5, 0), (13, 22, 'hot', 5, 0),
    (13, 32, 'hot', 5, 0), (13, 42, 'hot', 5, 0), (13, 52, 'hot', 5, 0),
    (14, 2, 'hot', 5, 0), (14, 12, 'hot', 5, 0), (14, 22, 'hot', 5, 0),
    (14, 32, 'hot', 5, 0), (14, 42, 'hot', 5, 0), (14, 52, 'hot', 5, 0),
]

# 班次：(起, 止, 名称) 分钟制
SESSIONS = [
    (8 * 60 + 0, 11 * 60 + 45, 'am'),
    (12 * 60 + 0, 16 * 60 + 30, 'pm'),
    (21 * 60 + 15, 23 * 60 + 10, 'night'),
]

WATCH_WINDOWS = ((9 * 60 + 15, 11 * 60 + 30), (13 * 60, 15 * 60 + 5))  # 午休不扫
WATCH_STEP = 15             # 每 15 分钟一次异动扫描

SLOT_TIMEOUT = 900          # 全局兜底：单槽 15 分钟（主程序行情请求自带超时）

# 每槽预算（2026-11-09 新增）：(LLM 总预算秒, 单模型超时秒, 子进程硬超时秒)
# 依据：ModelScope 首轮全超时约 45s × 5 个备选 = 225s/次，串 3~4 个 purpose 就是 10~15 分钟。
# 时限卡的槽（auction/pre/tail/eod）必须把 LLM 预算压到「一轮就够」，慢就降级成代码结论。
# 2026-11-09 v11：单模型超时 45s -> 60s。
# 实测 ModelScope 免费队列上，health 这种短请求 27s 能回，但卡面要的长正文（暗线深挖）
# 45s 内生成不完 -> 一律 tag=timeout -> 卡面退回代码数据行，用户判定为「规则化」。
# 2026-11-09 v12：用户指令「不要限制时间」。
# 45~75s 的单模型超时会把长正文生成一刀砍断 -> 全 tag=timeout -> 卡面退回代码行（「规则化」）。
# 除竞价（业务窗口只有 2 分钟）和 watch（15 分钟一扫）外，全部放开到 30~40 分钟。
SLOT_BUDGET = {
    'auction': (150, 40, 240),     # 09:25 起跑，2 分钟内必须出卡，业务硬窗口
    'pre':     (1800, 300, 2400),  # 08:30 起跑
    'warn':    (1800, 300, 2400),  # 08:20 起跑
    'watch':   (600, 120, 750),    # 15 分钟一扫，给 12 分钟封顶
    'break':   (600, 120, 750),    # 盘中突发实时，15 分钟一扫
    'idx30':   (600, 120, 750),    # 指数四度空间，纯规则+腾讯接口，每半小时一档
    'buypoint': (600, 120, 750),   # 盘中买点，纯规则+腾讯接口，每档扫昨日首板回踩，不调模型
    'indbuy':   (600, 120, 750),   # 指标共振买入，纯规则+日K/行情接口，KDJ+MACD 双共振，不调模型
    'hot':      (600, 120, 750),   # 在炒什么，纯规则+板块榜/涨停池/快讯，10 分钟一扫，不调模型
    'w2s':      (300, 120, 420),   # 09:33 起跑，纯规则不调模型，7 分钟内必须落地
    'open':     (1200, 300, 1500),  # 09:35 起跑，10:00 hourly 之前落地
    'pmopen':   (900, 300, 1200),   # 13:10 起跑，13:30 newsfire 之前落地
    'preclose': (900, 300, 1200),   # 14:30 起跑，14:50 前后必须落地（过夜决策不能拖
    'hourly':  (1800, 300, 2400),
    'tail':    (900, 300, 1200),   # 14:55 起跑，15:05 前落地
    'tail3':   (480, 180, 660),    # 14:50 起跑，14:58 前必须落地（三只小白版，纯规则+公告，不等模型）
    'eod':     (2400, 300, 3000),  # 收盘复盘数据量大，放到 40 分钟
    'noon':    (1800, 300, 2400),
    'news':    (1800, 300, 2400),
    'news2h':  (1800, 300, 2400),
    'newsfire': (1800, 300, 2400),
    'follow':  (1800, 300, 2400),
    'cycle':   (1800, 300, 2400),
    'pulse':   (1800, 300, 2400),
    'pool':    (900, 300, 1200),   # 全市场日K并发，纯代码算选股，不需要 LLM
    'atrack':  (900, 180, 1200),   # 竞价账本：全量日K逐笔结算 + 一句模型结论
    'flow':    (600, 120, 750),    # 资金异动雷达：两路新浪板块资金流，纯规则
    'stwatch': (300, 60, 420),     # ST 风险预警：纯公告标题匹配，不调模型，7 分钟必须落地
    'orgsurvey': (300, 60, 420),   # 机构调研精选：纯规则抓调研列表/公告/正文，不调 LLM；内部 200s 抓取死线，7 分钟硬上限
    'themetopic': (1800, 300, 2400),  # 产业专题：LLM 七类关系分层，参考暗线/晚报档位，允许一轮深挖
    # 'sigbook': (900, 180, 1200),   # 信号账本：2026-12-11 用户指令删除推送，超时项一并摘除
    'ext':     (1200, 300, 1500),
    'evening': (1800, 300, 2400),
}
DEFAULT_BUDGET = (1800, 300, 2400)


def slot_budget(slot: str) -> tuple[int, int, int]:
    """取该槽的 (LLM 总预算, 单模型超时, 子进程硬超时)。"""
    return SLOT_BUDGET.get(slot, DEFAULT_BUDGET)
SEG_ALIVE_GRACE = 600
# 2026-11-09：段心跳。调度器每落地一个槽就刷新 hb；hb 超过这个秒数没动就判死段。
# 45 分钟 = 最长槽间隔（16:00 -> 次日 08:20 之外，最长的盘中空档约 30 分钟）的两倍余量。
SEG_HB_STALE = 2700       # 正常退出会清 marker，这里只是兜住"被 timeout 杀掉"的情况
ROLL_MINUTES = 300          # 滚动占段时长：一次触发覆盖 5 小时。实测 350+延伸会到 470 分钟，远超 job timeout 380 → 被平台杀 → 接力 step 跳过（11-10 空窗 50 分钟的根因）
ROLL_TAIL_MINUTES = 45      # 段尾 45 分钟内若还能接上下一槽，就把终点延到那槽窗口末端
DAY_END = (23, 55)          # 今日收工时刻（之后不再占段）
EARLY_GUARD = (9, 30)       # 凌晨/深夜命中一律守到早盘竞价（09:25）跑完，不让早盘整段靠下一次运气


LOG_PATH = os.path.join(DATA_DIR, 'sched_log.txt')
LOG_KEEP = 400              # 只保留最近 400 行（约一周的一天内多段运行轨迹），避免仓库状态文件膨胀
LOG_TO_FILE = '--selftest' not in sys.argv   # 自检不落盘，避免污染仓库状态


_LOG_BUF: list[str] = []
_LOG_INITED = False


def log(msg: str) -> None:
    """同时打 stdout 和落盘 tools/data/sched_log.txt。

    落盘目的：云端 job 日志匿名 API 取不到（403/404），把判定过程写进仓库，
    用 git fetch 就能读到云端真实执行轨迹（每次状态持久化会一并提交）。
    实现要点：以内存 _LOG_BUF 为唯一真源，每次整体覆写文件。
    主程序内部的 `git pull --rebase --autostash` 会动工作区，读文件再追加
    会丢行；整体覆写才能保证云端日志不残缺（11-07 实测只落下首行的教训）。
    """
    global _LOG_INITED
    stamp = datetime.datetime.now(BJ).strftime('%m-%d %H:%M:%S')
    print(f'[SCHED] {msg}', flush=True)
    if not LOG_TO_FILE:
        return
    # 2026-11-09 改追加写：原「内存缓冲整体覆写」在多 run 并发时互相抹行，
    # auction / warn 这类关键执行痕迹在仓库里查不到。追加单行不会互删。
    try:
        with open(LOG_PATH, 'a', encoding='utf-8') as fh:
            fh.write(f'{stamp} {msg}\n')
        _LOG_INITED = True
        _trim_log()
    except Exception:  # noqa: BLE001  日志落盘失败绝不能影响调度
        pass


def bj_now() -> datetime.datetime:
    return datetime.datetime.now(BJ)


def minutes_of(now: datetime.datetime) -> int:
    return now.hour * 60 + now.minute


def git(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ['git'] + list(args), cwd=ROOT, capture_output=True,
            # v13：原 120s。状态推送失败会重试多轮，120s 一轮能把整个时刻表卡死
            # （实测 13:56:53 接管后零日志 10 分钟，14:00 hourly 整槽消失）。
            text=True, timeout=25,
        )
    except Exception as exc:  # noqa: BLE001
        log(f'git {" ".join(args)} 异常: {exc}')
        return subprocess.CompletedProcess(args, 1, '', str(exc))


def pull_latest() -> None:
    """拉远端最新；失败（rebase 冲突 / autostash pop 失败 / 网络）立刻自愈。

    不自愈的后果：工作区留在 rebase in-progress，之后每次 pull 都 120s 超时，
    _read_json 读到冲突标记后一律返回 {}，心跳再也刷不上，段静默失活。
    """
    r = git('pull', '--rebase', '--autostash')
    if r.returncode == 0:
        return
    out = ((r.stdout or '') + (r.stderr or '')).strip()
    log(f'pull 失败，自愈：{out[:120]}')
    # v14：原序列解不开 "unmerged files"（14:09:49 实测就死在这里，后面所有槽都不跑）。
    # 补 merge --abort 与 reset --hard origin/main 两级；tools/data 的状态丢了下一 tick 会重写。
    for _cmd in (('rebase', '--abort'), ('merge', '--abort'), ('rebase', '--quit'),
                 ('checkout', '--', 'tools/data'),
                 ('reset', '--hard', 'origin/main')):
        try:
            git(*_cmd)
        except Exception:  # noqa: BLE001
            pass


def _trim_log() -> None:
    """日志超长时只保留最近 LOG_KEEP 行；读全量再写回，失败就算了。"""
    try:
        if os.path.getsize(LOG_PATH) <= 160000:
            return
        with open(LOG_PATH, encoding='utf-8') as fh:
            lines = fh.readlines()
        if len(lines) <= LOG_KEEP:
            return
        with open(LOG_PATH, 'w', encoding='utf-8') as fh:
            fh.writelines(lines[-LOG_KEEP:])
    except Exception:  # noqa: BLE001
        pass


def _flush_log() -> None:
    """把缓冲里剩下的行补写进文件（追加模式下缓冲基本为空，仅作兜底）。"""
    try:
        if LOG_TO_FILE and _LOG_BUF:
            with open(LOG_PATH, 'a', encoding='utf-8') as fh:
                fh.writelines(_LOG_BUF)
            _LOG_BUF.clear()
    except Exception:  # noqa: BLE001  日志落盘失败绝不能影响调度
        pass


def _touch_marker() -> None:
    """刷新段标记心跳——只在本段还持有该标记时才改。

    2026-11-09 事故修复：原来不看归属，run 本地读到的是自己启动时留下的旧 seg，
    一路把接管者的 seg 覆盖回自己，两个段互相踩、双双退出，整段时间表空转
    （11:30 noon / 11:40 news 就是这样丢的）。现在先拿远端最新标记，
    只要 seg 不是本段就原样不动。
    """
    try:
        if not _CUR_SEG:
            return
        # 2026-11-17：这里原来先 pull_latest()。刚写入的段标记远端还没有，
        # pull --rebase --autostash 一旦撞上远端的空标记，autostash pop 会失败、
        # 工作区被退回 HEAD 版本，紧随其后的 persist_state 就判成「无可提交改动」，
        # 段权永远推不上远端；4 分钟后的段标记复查再把本地读成「空」而让位退出
        # （11-16 18:10 preempted → 18:10-23:23 无调度 → 20:05 notice 整段漏推）。
        # 现在只看本地标记的归属：是自己就续写心跳，是别人的段就一律不动。
        m = _read_json(MARKER)
        _seg_now = (m.get('seg') or '')
        if _seg_now and (_seg_now != _CUR_SEG or (m.get('date') or '') != _CUR_DATE):
            return
        marker = {
            'date': _CUR_DATE,
            'seg': _CUR_SEG,
            'started': m.get('started') or bj_now().isoformat(timespec='seconds'),
            'seg_end': m.get('seg_end') or _CUR_END,
            'hb': bj_now().isoformat(timespec='seconds'),
        }
        with open(MARKER, 'w', encoding='utf-8') as fh:
            json.dump(marker, fh, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


HEARTBEAT_GAP = 900        # 空转期心跳间隔（秒）；必须小于 SEG_HB_STALE


def heartbeat() -> None:
    """空转期独立刷一次段心跳：只在本段仍持有标记时才写，写后提交推送。

    2026-11-09 事故：心跳原来只跟着 persist_state 走，11:43 跑完 news 到 12:00
    之间没有槽，45 分钟不刷心跳，段被判死、12:00 news2h 整槽消失。
    """
    if not _CUR_SEG:
        return
    try:
        # 2026-11-17：与 _touch_marker 同因。原来先 pull_latest()，一旦远端的段标记
        # 是空的（自己上一次写回丢了），pull 会把本地的段标记一起冲掉，这里就判成
        # 「段标记已不是本段」直接跳过心跳 → 45 分钟后被判死段接管，整段时间表空转。
        # 改成只看本地归属：空标记视为自己的写回丢了，直接续写并推送（顺手把远端修好）。
        m = _read_json(MARKER)
        _seg_now = (m.get('seg') or '')
        if _seg_now and (_seg_now != _CUR_SEG or (m.get('date') or '') != _CUR_DATE):
            log(f'心跳跳过：段标记已不是本段（{_seg_now}）')
            return
        _hb = bj_now().isoformat(timespec='seconds')
        if _seg_now and (m.get('hb') or '')[:16] == _hb[:16]:
            return
        marker = {
            'date': _CUR_DATE,
            'seg': _CUR_SEG,
            'started': m.get('started') or _hb,
            'seg_end': m.get('seg_end') or _CUR_END,
            'hb': _hb,
        }
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(MARKER, 'w', encoding='utf-8') as fh:
            json.dump(marker, fh, ensure_ascii=False)
        git('add', 'tools/data/sched_active.json')
        if git('diff', '--cached', '--quiet').returncode == 0:
            return
        git('config', 'user.email', 'v6-bot@users.noreply.github.com')
        git('config', 'user.name', 'v6-bot')
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        if git('commit', '-m', f'chore: 心跳 {stamp}').returncode != 0:
            return
        r = git('push', 'origin', 'HEAD:main')
        out = ((r.stdout or '') + (r.stderr or '')).strip()
        if r.returncode == 0 and 'Everything up-to-date' not in out:
            log(f'心跳已刷新至 {_hb}')
        else:
            log(f'心跳推送失败：{out[:120]}')
    except Exception as _e:  # noqa: BLE001
        log(f'心跳异常：{_e}')


def persist_state(tag: str) -> None:
    """把工具写出的状态文件提交回仓库，保证跨 run 去重一致。

    提交前必须先用内存日志重写文件：主程序的 `git pull --rebase --autostash`
    撞上远端并发的 sched_log 改动时，autostash pop 会失败并把工作区文件退回
    HEAD 版本（改动留在 stash），此时 add + diff 判定为"无改动"直接返回，
    「退出原因」「今日缺口」这类关键判定行就永远进不了仓库。
    """
    _flush_log()
    _touch_marker()
    git('add', 'tools/data/')
    diff = git('diff', '--cached', '--quiet')
    if diff.returncode == 0:
        log(f'持久化({tag})：无可提交改动')
        return
    # CI runner 的 git 身份常常是空的，此时 commit 会直接失败；而 commit 失败后
    # 再 push 只会得到 "Everything up-to-date"（returncode 仍是 0），于是被误判成
    # 推送成功——这是「日志写已推送、远端一个字节没变」的真正原因。三处都要收紧。
    git('config', 'user.email', 'v6-bot@users.noreply.github.com')
    git('config', 'user.name', 'v6-bot')
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    c = git('commit', '-m', f'chore: 状态持久化({tag}) {stamp}')
    if c.returncode != 0:
        log(f'持久化({tag})：提交失败 {((c.stderr or c.stdout or "").strip())[:140]}')
        return
    # v15：v13 砍成 1 轮后，撞上「远端已被别人先推」就直接放弃，
    # slot_done 丢键 -> 下一个 run 补跑 -> 重复推送（14:42 实测 ! [rejected] fetch first）。
    # 改成 2 轮：第一轮失败先 pull --rebase 再推。最坏 75 秒，仍不会卡死时刻表。
    for attempt in (1, 2):
        r = git('push', 'origin', 'HEAD:main')
        out = ((r.stdout or '') + (r.stderr or '')).strip()
        if r.returncode == 0 and 'Everything up-to-date' not in out:
            log(f'持久化({tag})：已推送')
            return
        log(f'状态推送失败（第{attempt}次）：{out[:160]}')
        git('pull', '--rebase', '--autostash', 'origin', 'main')


# ---------------------------------------------------------------- 状态判定
def _read_json(path: str) -> dict:
    try:
        with open(path, encoding='utf-8') as fh:
            obj = json.load(fh)
        return obj if isinstance(obj, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def slot_done_key(hour: int, minute: int, slot: str) -> str | None:
    """与主程序 cloud_daily_review.py 完全一致的窗口键（写错就会重复推或漏推）。"""
    today = bj_now().strftime('%Y-%m-%d')
    if slot == 'hourly':
        return 'hourly|%s|%02d' % (today, hour)
    if slot == 'news':
        tag = {(11, 40): '1140', (15, 10): '1510', (15, 35): '1535'}.get((hour, minute))
        return 'news|%s|%s' % (today, tag) if tag else None
    if slot == 'follow':
        tag = {(10, 35): '1035', (13, 35): '1335'}.get((hour, minute))
        return 'follow|%s|%s' % (today, tag) if tag else None
    if slot == 'pulse':
        tag = {(10, 20): '1020', (13, 50): '1350'}.get((hour, minute))
        return 'pulse|%s|%s' % (today, tag) if tag else None
    if slot == 'ext':
        tag = {(21, 38): '2135', (22, 38): '2235', (7, 50): '0750'}.get((hour, minute))
        return 'ext|%s|%s' % (today, tag) if tag else None
    if slot == 'break':
        return 'break|%s|%02d%02d' % (today, hour, minute)
    if slot == 'idx30':
        # 半小时档按计划时刻分档（主程序 _slot_key 用 V6_SLOT_AT，格式必须一致）
        return 'idx30|%s|%02d%02d' % (today, hour, minute)
    if slot == 'hot':
        # 在炒什么 10 分钟一档，按计划时刻分档（主程序 _slot_key 的 hot 分支一致）
        return 'hot|%s|%02d%02d' % (today, hour, minute)
    if slot == 'buypoint':
        # 盘中买点一天 3 档，按计划时刻分档（与主程序 _slot_key 的 buypoint 分支一致）
        return 'buypoint|%s|%02d%02d' % (today, hour, minute)
    if slot == 'indbuy':
        # 指标共振买入一天 3 档，按计划时刻分档（与主程序 _slot_key 的 indbuy 分支一致）
        return 'indbuy|%s|%02d%02d' % (today, hour, minute)
    if slot == 'themetopic':
        # 产业专题盘中三档（10:25/13:25/14:25），按计划时刻分档（与主程序 _slot_key 一致）
        return 'themetopic|%s|%02d%02d' % (today, hour, minute)
    if slot == 'news2h':
        tag = {(12, 0): '1200', (14, 1): '1400', (16, 0): '1600'}.get((hour, minute))
        return 'news2h|%s|%s' % (today, tag) if tag else None
    return '%s|%s' % (slot, today)


def is_done(hour: int, minute: int, slot: str, done: dict | None = None) -> bool:
    """该槽今天是否已完成。eod 用独立 eod_status.json（主程序就是这么判的）。"""
    if slot == 'eod':
        st = _read_json(EOD_STATUS)
        return st.get('date') == bj_now().strftime('%Y-%m-%d')
    key = slot_done_key(hour, minute, slot)
    if key is None:
        return False
    if done is None:
        done = _read_json(SLOT_DONE)
    return bool(done.get(key))


# ---------------------------------------------------------------- 选槽
def pick_slot(now: datetime.datetime, executed: set) -> str | None:
    """此刻该跑哪个"正点"槽；不在任何时刻点返回 None。

    多个窗口重叠时取"离时刻点最近"的，避免宽窗口（如 eod 45 分钟）抢先吞掉后续槽。
    """
    day = now.strftime('%Y-%m-%d')
    minutes = minutes_of(now)

    best: tuple[int, str, str] | None = None
    for hour, minute, slot, window, _late in FIXED_SLOTS:
        start = hour * 60 + minute
        if start <= minutes <= start + window:
            token = f'{day}|{slot}|{hour:02d}{minute:02d}'
            if token in executed:
                continue
            lag = minutes - start
            if best is None or lag < best[0]:
                best = (lag, slot, token)

    # 异动扫描点（:00/:15/:30/:45）与正点槽重叠时的优先级：
    #   1) 恰在正点槽起点（lag==0，如 13:00 hourly / 15:00 eod）→ 先跑正点槽；
    #   2) 否则先跑 watch——否则 hourly 的 20 分钟窗口会把 :15 那次扫描整段吞掉
    #      （这正是 v1 每天漏 10:15/11:15/13:15/14:15 四次扫描的原因）。
    in_watch = any(a <= minutes <= b for a, b in WATCH_WINDOWS)
    watch_due = in_watch and now.minute % WATCH_STEP == 0
    watch_taken = f'{day}|watch|{minutes}' in executed

    if watch_due and not watch_taken and (best is None or best[0] > 0):
        executed.add(f'{day}|watch|{minutes}')
        return 'watch'
    if best is not None:
        executed.add(best[2])
        return best[1]
    return None


def plan_of(slot: str, now: datetime.datetime) -> tuple[int | None, int | None]:
    """按当前时刻反查该槽的「计划时刻」。同一 slot 有多档（news2h 12:00/14:01/16:00、
    hourly 多次）时，取当前落在其窗口内且离起点最近的那条。查不到返回 (None, None)。"""
    minutes = minutes_of(now)
    best = None
    for hour, minute, s, window, _late in FIXED_SLOTS:
        if s != slot:
            continue
        start = hour * 60 + minute
        if start <= minutes <= start + window:
            lag = minutes - start
            if best is None or lag < best[0]:
                best = (lag, hour, minute)
    if best is None:
        return None, None
    return best[1], best[2]


def pending_within(now: datetime.datetime, end: datetime.datetime, executed: set, done: dict | None = None) -> bool:
    """(now, end] 内是否还有待跑的槽位（含补跑宽容窗与异动扫描点）。

    用途：滚动占段不能空转。本段尾部若已没有任何待跑槽（例如 15:40 之后既无
    正点槽、尾盘扫描也收工），就提前把调度权让出来，省一个 runner 的时间，
    也让后一个触发的 run 能立刻接手。
    """
    m0, m1 = minutes_of(now), minutes_of(end)
    day = now.strftime('%Y-%m-%d')
    if done is None:
        done = _read_json(SLOT_DONE)

    for hour, minute, slot, window, late in FIXED_SLOTS:
        start = hour * 60 + minute
        if start > m1:
            continue
        if start + max(window, late) < m0:
            continue
        token = f'{day}|{slot}|{hour:02d}{minute:02d}'
        if token in executed:
            continue
        if is_done(hour, minute, slot, done):
            continue
        return True

    for a, b in WATCH_WINDOWS:
        lo, hi = max(a, m0), min(b, m1)
        if lo > hi:
            continue
        t = ((lo + WATCH_STEP - 1) // WATCH_STEP) * WATCH_STEP
        if t <= lo:
            t += WATCH_STEP
        while t <= hi:
            if f'{day}|watch|{t}' not in executed:
                return True
            t += WATCH_STEP
    return False


def report_new_misses(executed: set, missed: set, done: dict | None = None) -> None:
    """跑的过程中就把「已过宽容窗还没推」的槽记下来。

    旧版只在进程退出时统计一次，上午漏了 hourly 要等到下午收盘退出才看得见；
    用户问「到底按时没按时」，要能在当场留下痕迹。
    """
    now = bj_now()
    m = minutes_of(now)
    day = now.strftime('%Y-%m-%d')
    if done is None:
        done = _read_json(SLOT_DONE)
    for hour, minute, slot, _window, late in FIXED_SLOTS:
        start = hour * 60 + minute
        if start + late >= m:
            continue                      # 仍在宽容窗内，不算漏
        token = f'{day}|{slot}|{hour:02d}{minute:02d}'
        if token in missed or token in executed:
            continue
        missed.add(token)
        if is_done(hour, minute, slot, done):
            continue
        log('漏推留痕：%02d:%02d %s 已过宽容窗 %d 分钟仍未推送' % (hour, minute, slot, late))


def backfill_pending(now: datetime.datetime, executed: set, done: dict | None = None) -> list[tuple[int, int, str]]:
    """启动补跑：名义时刻已到、仍在宽容窗内、但今天还没推的槽，按时间顺序返回。"""
    minutes = minutes_of(now)
    day = now.strftime('%Y-%m-%d')
    todo: list[tuple[int, int, int, str]] = []
    for hour, minute, slot, _window, late in FIXED_SLOTS:
        start = hour * 60 + minute
        if not (start <= minutes <= start + late):
            continue
        token = f'{day}|{slot}|{hour:02d}{minute:02d}'
        if token in executed:
            continue
        if is_done(hour, minute, slot, done):
            continue
        todo.append((start, hour, minute, slot))
    todo.sort()
    out: list[tuple[int, int, str]] = []
    for start, hour, minute, slot in todo:
        executed.add(f'{day}|{slot}|{hour:02d}{minute:02d}')
        out.append((hour, minute, slot))
        log(f'补跑待执行：{hour:02d}:{minute:02d} {slot}（已迟到 {minutes - start} 分钟）')
    return out


# ---------------------------------------------------------------- 执行
def run_slot(slot: str, hour: int | None = None, minute: int | None = None) -> None:
    t0 = time.time()
    log(f'>>> 执行槽位 {slot} @ {bj_now():%H:%M:%S}')
    llm_budget, ms_timeout, proc_cap = slot_budget(slot)
    env = dict(os.environ)
    env['LLM_TOTAL_BUDGET'] = str(llm_budget)
    env['MS_TIMEOUT'] = str(ms_timeout)
    env['V6_SLOT'] = slot
    # v10：把计划槽时刻交给主程序，去重键必须按计划槽写（否则迟到补跑写成实际时刻，
    # 下一段查不到就再补跑一次——12:18 与 12:27 同一 12:00 news2h 推两张卡的根因）
    if hour is not None and minute is not None:
        env['V6_SLOT_AT'] = '%02d%02d' % (hour, minute)
        log(f'>>> 计划槽时刻 {env["V6_SLOT_AT"]}（去重键按此生成，防补跑重复推）')
    log(f'>>> 预算：LLM {llm_budget}s / 单模型 {ms_timeout}s / 子进程上限 {proc_cap}s')
    try:
        proc = subprocess.run(
            [PY, '-u', 'tools/cloud_daily_review.py', '--time', slot],
            cwd=ROOT, capture_output=True, text=True, timeout=proc_cap, env=env,
        )
        tail = (proc.stdout or '').strip().splitlines()[-40:]
        for line in tail:
            print(f'    | {line}', flush=True)
        # 关键行落盘：云端 job 日志取不到，这几行是"到底推没推"的唯一云端证据
        key_hits = [ln.strip() for ln in tail
                    if any(k in ln for k in ('SLOT', 'PUSH', 'Traceback', 'Error', 'exception',
                                              '异常', '失败', '跳过', '已推送', 'FAIL'))]
        for ln in key_hits[-6:]:
            log(f'    {slot}| {ln[:170]}')
        if proc.returncode != 0:
            log(f'槽位 {slot} 返回码 {proc.returncode}')
            for line in (proc.stderr or '').strip().splitlines()[-15:]:
                print(f'    ! {line}', flush=True)
    except subprocess.TimeoutExpired as exc:
        log(f'槽位 {slot} 撞到子进程硬上限 {proc_cap}s，跳过（下个槽不会被它拖住）')
        # 2026-12-24：原分支丢弃 exc.stdout，被杀前卡在哪一步完全无迹可查（09:25 竞价 240s 超时实证）。
        # 把子进程已输出的尾部关键行/末几行写进 sched_log，下次超时可直接定位卡点。
        try:
            _raw = exc.stdout or ''
            if isinstance(_raw, bytes):
                _out = _raw.decode('utf-8', 'ignore')
            else:
                _out = str(_raw)
            _tl = [x.strip() for x in _out.strip().splitlines() if x.strip()]
            _kh = [x for x in _tl if any(k in x for k in ('[auction]', 'SLOT', 'PUSH', 'push', 'Traceback', 'Error', '异常', '失败'))]
            for ln in (_kh[-6:] or _tl[-6:]):
                log(f'    {slot}| [超时前] {ln[:170]}')
            if not _tl:
                log(f'    {slot}| [超时前] 子进程无任何 stdout 输出（疑似启动/import 阶段即阻塞）')
        except Exception as _le:
            log(f'    {slot}| 超时stdout解析失败: {_le}')
    except Exception as exc:  # noqa: BLE001
        log(f'槽位 {slot} 异常: {exc}')
    try:
        persist_state(slot)
    except Exception as exc:  # noqa: BLE001
        log(f'状态落盘失败（{slot}）: {exc}')
    global _EXEC_N
    _EXEC_N += 1
    log(f'<<< 完成槽位 {slot}，用时 {time.time() - t0:.1f}s')


# ---------------------------------------------------------------- 并发占段
def acquire_segment(bj: datetime.datetime, seg: str, seg_end: datetime.datetime) -> bool:
    """占用当天该班次的调度权；已有存活调度时返回 False。

    存活判定：now < 该班次记录的 seg_end + 10 分钟。这样 pm 段（4.5 小时）不会被
    固定 3.8 小时阈值误判成"过期"从而被第二个 run 接管造成并发双推。
    """
    day = bj.strftime('%Y-%m-%d')
    pull_latest()

    marker = _read_json(MARKER)
    mday = marker.get('date')
    raw_end = marker.get('seg_end') or ''
    try:
        end_ts = datetime.datetime.fromisoformat(raw_end).timestamp()
    except Exception:  # noqa: BLE001
        end_ts = 0
    # 2026-11-09 修：原来还要求 marker['seg'] == 本次 seg，但段名是按启动时刻起的
    # （roll-0841 / roll-1002），两个 run 永远对不上，等于「谁都能占段」，
    # 结果 08:41 与 10:02 两个调度同时驱动时刻表 → 同槽重复推送。
    # 现在只看「同一天 + 段还没过期」。
    hb_raw = marker.get('hb') or ''
    try:
        hb_ts = datetime.datetime.fromisoformat(hb_raw).timestamp()
    except Exception:  # noqa: BLE001
        hb_ts = 0
    in_window = bool(mday == day and end_ts and time.time() < end_ts + SEG_ALIVE_GRACE)
    dead = bool(in_window and hb_ts and (time.time() - hb_ts) > SEG_HB_STALE)
    if in_window and not dead:
        log(f'{day} 已有调度在运行（{marker.get("seg")} 止于 {raw_end}，心跳 {hb_raw or "无"}），本 run 退出以免并发双推')
        return False
    if dead:
        log(f'{day} 段 {marker.get("seg")} 心跳停在 {hb_raw}（超过 {SEG_HB_STALE // 60} 分钟），判定死段，接管')
    if mday == day and raw_end:
        log(f'发现 {day} 段的过期标记（{marker.get("seg")} 止于 {raw_end}），接管')

    marker = {
        'date': day,
        'seg': seg,
        'started': bj.isoformat(timespec='seconds'),
        'seg_end': seg_end.isoformat(timespec='seconds'),
        'hb': bj.isoformat(timespec='seconds'),
    }
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(MARKER, 'w', encoding='utf-8') as fh:
        json.dump(marker, fh, ensure_ascii=False)
    global _CUR_SEG, _CUR_DATE, _CUR_END
    _CUR_SEG, _CUR_DATE = seg, day
    _CUR_END = seg_end.isoformat(timespec='seconds')
    persist_state('sched-active')
    log(f'已占用 {day} {seg} 段调度权（至 {seg_end:%H:%M}）')
    return True


def _resign_segment(seg: str, seg_end: datetime.datetime) -> None:
    """远端段标记是空的时候，重新宣示本段调度权。

    2026-11-17：原先「远端 seg 为空」被当成「被别的 run 接管」直接让位退出。
    实际最常见的成因是**自己**的写回丢了（autostash 冲突 / push 失败），
    远端留下的就是空标记；把它读成「别人抢走了」等于自己去撞自己的影子，
    一撞就让位、一让位就断链（11-16 18:10 preempted 就是这么来的）。
    """
    try:
        day = bj_now().strftime('%Y-%m-%d')
        hb = bj_now().isoformat(timespec='seconds')
        marker = {'date': day, 'seg': seg, 'started': hb,
                  'seg_end': seg_end.isoformat(timespec='seconds'), 'hb': hb}
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(MARKER, 'w', encoding='utf-8') as fh:
            json.dump(marker, fh, ensure_ascii=False)
        global _CUR_SEG, _CUR_DATE, _CUR_END
        _CUR_SEG, _CUR_DATE, _CUR_END = seg, day, marker['seg_end']
        persist_state('sched-active')
    except Exception as exc:  # noqa: BLE001
        log(f'重新宣示段权失败（不退出，继续跑）：{exc}')


def rolling_end(bj: datetime.datetime) -> datetime.datetime:
    """滚动段终点：先吃满 ROLL_MINUTES；若段尾紧邻下一个槽（≤ROLL_TAIL_MINUTES），
    把终点延到那个槽的窗口末端。

    为什么需要这个延伸：17:45 触发的 run 死板算 5 小时会正好停在 22:45，
    把 22:50 的晚间消息汇总截在段外——它只能等下一个人恰好触发，等于白等。

    2026-11-16 补：凌晨段同权延伸。11-16 实测平台在北京 03:29 给了唯一一次命中，
    base 停在 08:29，08:30 盘前速递正好被截在段外 1 分钟，于是判定「窗口内无槽」
    直接 idle 秒退；退出时 UTC 19 点又被接力条件挡住，当天早盘整段丢失。
    所以凌晨不再裸切 300 分钟，同样吃段尾延伸（仍受 ROLL_MINUTES+20 硬上限与早盘 guard 约束）。
    """
    day_end = bj.replace(hour=DAY_END[0], minute=DAY_END[1], second=0, microsecond=0)
    # 凌晨/深夜命中：base 守到早盘 guard（受 ROLL_MINUTES 约束），guard 之外不许越过。
    # 这是"平台一天只给 1-7 次命中、且多半落在深夜"下唯一能把早盘 8:30/9:12/9:25 兜住的办法。
    # 2026-11-16：22 点后也按跨夜处理 —— 原来 23:35 起跑会被 DAY_END 23:55 截成 20 分钟，
    # 之后每棒都只能算到 23:55，跨夜推进直接断掉。
    early = bj.hour < 8 or bj.hour >= 22
    ceil = day_end
    if early:
        guard_day = bj if bj.hour < 8 else (bj + datetime.timedelta(days=1))
        ceil = guard_day.replace(hour=EARLY_GUARD[0], minute=EARLY_GUARD[1], second=0, microsecond=0)
    end = min(bj + datetime.timedelta(minutes=ROLL_MINUTES), ceil)
    if end >= ceil:
        return end
    m_end = minutes_of(end)
    best: int | None = None
    # 注意：FIXED_SLOTS 不是按时刻排序的（10:35 follow 排在 14:01 之后），
    # 这里不能 break，只能 continue —— break 会让后面的近邻槽被整段漏掉。
    for hour, minute, _slot, window, _late in FIXED_SLOTS:
        start = hour * 60 + minute
        if start <= m_end:
            continue
        if start - m_end > ROLL_TAIL_MINUTES:
            continue
        cand = start + window
        best = cand if best is None else max(best, cand)
    # v80-E15 硬上限：延伸（延到下个槽窗口末端）绝不允许把段落拉到 job timeout 之外，
    # 否则平台会在段落跑到一半时强杀，连「预约下一棒」的 step 都执行不到。
    _hard = bj + datetime.timedelta(minutes=ROLL_MINUTES + 20)
    if best is not None and best <= DAY_END[0] * 60 + DAY_END[1]:
        _cand = bj.replace(hour=best // 60, minute=best % 60, second=0, microsecond=0)
        if _cand > ceil:
            _cand = ceil          # 凌晨不许越过早盘 guard
        return min(_cand, _hard)
    return min(end, _hard)


def release_segment() -> None:
    """正常退出时清空 marker，让下一个触发的 run 立刻可接管。

    不清的话要靠 seg_end + SEG_ALIVE_GRACE 才释放，下一次触发会被白白挡住
    （15:00 那条 eod 就是这么丢的）。清空动作由 finish() 一并提交。
    """
    try:
        with open(MARKER, 'w', encoding='utf-8') as fh:
            json.dump({}, fh)
        # 2026-11-17：必须同时把本段归属清掉。_touch_marker 现在会在「标记为空」
        # 时把本段重新写回去（防自己的写回丢失导致自杀），如果这里不清归属，
        # 紧接着 finish() → persist_state → _touch_marker 会把刚清空的标记又写成
        # 本段，等于没释放，下一棒要等 seg_end+10 分钟才敢接管。
        global _CUR_SEG, _CUR_DATE, _CUR_END
        _CUR_SEG, _CUR_DATE, _CUR_END = '', '', ''
    except Exception as exc:  # noqa: BLE001
        log(f'释放调度权失败: {exc}')


def current_session(bj: datetime.datetime) -> tuple[str, datetime.datetime] | None:
    """参考用班次划分（am / pm / night）。

    2026-11-07 起 main 不再用它当启动门槛——旧版正是被 pm 的 16:30 与 night 的
    21:15 这两条边界，把 11-06 真实发生的 17:15、21:06 两次触发挡在门外。
    现在启动只认"滚动窗口里还有没有待跑槽"。本函数保留供自检与人工排障对照。
    """
    """当前落在哪个班次；返回 (段名, 段结束时刻)。"""
    m = minutes_of(bj)
    for start, end, name in SESSIONS:
        if start <= m <= end:
            end_dt = bj.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
            return name, end_dt
    return None


# ---------------------------------------------------------------- 自检
def _selftest() -> int:
    """注入固定时刻验证选槽与补跑，不联网不推送。"""
    fails = 0

    def expect(desc: str, got, want) -> None:
        nonlocal fails
        ok = got == want
        if not ok:
            fails += 1
        print(f'[{"PASS" if ok else "FAIL"}] {desc}: got={got} want={want}')

    def at(hh: int, mm: int, day: int = 9) -> datetime.datetime:
        return datetime.datetime(2026, 11, day, hh, mm, tzinfo=BJ)

    # 正点选槽（executed 为空）
    for hh, mm, want in ((9, 12, 'warn'), (8, 30, 'pre'), (9, 26, 'auction'),
                         (10, 0, 'hourly'), (10, 20, 'pulse'), (10, 31, 'newsfire'),
                         (11, 40, 'news'), (12, 0, 'news'), (14, 1, 'hourly'), (13, 50, 'pulse'),
                         (14, 50, 'tail3'), (15, 2, 'eod'), (15, 20, 'cycle'),
                         (16, 0, 'pool'), (16, 25, 'darkline'),
                         (10, 25, 'themetopic'), (13, 25, 'themetopic'), (14, 25, 'themetopic'),
                         (21, 38, 'ext'), (22, 38, 'ext'),
                         (22, 50, 'evening')):
        expect(f'{hh:02d}:{mm:02d} 选槽', pick_slot(at(hh, mm), set()), want)

    # 异动扫描点
    expect('09:15 选槽', pick_slot(at(9, 15), set()), 'watch')
    expect('13:15 选槽', pick_slot(at(13, 15), set()), 'watch')
    expect('14:15 选槽', pick_slot(at(14, 15), set()), 'watch')
    expect('13:00 整点让位 hourly', pick_slot(at(13, 0), set()), 'hourly')
    expect('15:00 整点让位 eod', pick_slot(at(15, 0), set()), 'eod')
    expect('12:21 不选槽（正点窗口空档）', pick_slot(at(12, 21), set()), None)
    expect('10:07 选突发 break', pick_slot(at(10, 7), set()), 'break')
    expect('13:22 选突发 break', pick_slot(at(13, 22), set()), 'break')
    expect('10:15 仍为 watch 不被 break 抢', pick_slot(at(10, 15), set()), 'watch')
    expect('14:03 反查 hourly 计划时刻', plan_of('hourly', at(14, 3)), (14, 0))
    expect('15:56 news 窗口已过不选 news（落在 pool 15:40-16:00 窗口）', pick_slot(at(15, 56), set()), 'pool')
    expect('16:22 所有窗口都已过 -> 不选槽', pick_slot(at(16, 22), set()), None)

    # 同一 run 内记忆防重
    s = set()
    expect('14:00 首次', pick_slot(at(14, 0), s), 'hourly')
    expect('14:01 hourly 已记忆不再选', pick_slot(at(14, 1), s), None)

    # 补跑宽容窗（warn 09:12+45=09:57 还没过窗，09:30 时 pre 与 warn 都要补）
    expect('09:30 补跑清单', [x[2] for x in backfill_pending(at(9, 30), set(), done={})],
           ['pre', 'warn'])
    expect('10:05 补跑清单', [x[2] for x in backfill_pending(at(10, 5), set(), done={})], ['hourly'])
    _today = datetime.datetime.now(BJ).strftime('%Y-%m-%d')
    expect('10:05 已完成不补',
           [x[2] for x in backfill_pending(at(10, 5), set(), done={f'hourly|{_today}|10': True})], [])
    # 2026-12-23 用户指令删除 risk/stage；2026-12-31 新增 hot 后 10:36 落到最近 tick（hot 10:32 窗口内），
    # hot 跑完同一分钟接着落 newsfire（原意不变：risk 不复存在、newsfire 仍能出）
    _s4 = set()
    expect('10:36 不再选 risk（最近 tick 为 hot）', pick_slot(at(10, 36), _s4), 'hot')
    expect('10:37 轮到 break 正点', pick_slot(at(10, 37), _s4), 'break')
    expect('10:38 轮到 idx30 半小时档', pick_slot(at(10, 38), _s4), 'idx30')
    expect('10:39 前排已跑则落 newsfire', pick_slot(at(10, 39), _s4), 'newsfire')
    expect('09:45 不再选 stage（正点窗口为空，让位 watch 扫描）', pick_slot(at(9, 45), set()), 'watch')
    expect('21:50 补跑清单', [x[2] for x in backfill_pending(at(21, 50), set(), done={})], ['ext'])

    # 班次判定
    expect('08:05 班次', (current_session(at(8, 5)) or ('', None))[0], 'am')
    expect('11:45 班次', (current_session(at(11, 45)) or ('', None))[0], 'am')
    expect('12:00 班次', (current_session(at(12, 0)) or ('', None))[0], 'pm')
    expect('16:30 班次', (current_session(at(16, 30)) or ('', None))[0], 'pm')
    expect('21:15 班次', (current_session(at(21, 15)) or ('', None))[0], 'night')
    expect('19:00 无班次', current_session(at(19, 0)), None)

    # 滚动占段：段尾无槽时提前让位（否则一个 run 白占 5 小时 runner）
    expect('09:59 段内仍有待跑槽', pending_within(at(9, 59), at(14, 59), set(), done={}), True)
    expect('17:20 段内仍有 atrack 宽容窗', pending_within(at(17, 20), at(19, 0), set(), done={}), True)
    expect('17:40 段内仍有 atrack 宽容窗', pending_within(at(17, 40), at(19, 0), set(), done={}), True)
    _seed_day = datetime.datetime.now(BJ).strftime('%Y-%m-%d')   # slot_done_key 取的是"今天"，注入日期不参与
    expect('23:05 evening 与 ext 都已推过则无槽', pending_within(at(23, 5), at(23, 10), set(),
             done={f'evening|{_seed_day}': True, f'ext|{_seed_day}|2235': True}), False)

    # 滚动段终点（300 分钟 + 段尾 45 分钟延伸，杜绝"恰好把下一槽截在段外"）
    expect('10:00 启动终点（300 分钟+硬上限320，停在 15:20）', rolling_end(at(10, 0)).strftime('%H:%M'), '15:20')
    expect('13:30 启动终点（300 分钟+硬上限320，停在 18:30）', rolling_end(at(13, 30)).strftime('%H:%M'), '18:30')
    expect('17:45 启动终点（硬上限 320 -> 23:05）', rolling_end(at(17, 45)).strftime('%H:%M'), '23:05')
    # 凌晨命中必须守到早盘，不许秒退（11-06 早盘整段丢失的根因）
    expect('04:47 凌晨命中守到早盘 09:30', rolling_end(at(4, 47)).strftime('%H:%M'), '09:30')
    expect('03:00 凌晨命中受 300+延伸/硬上限 -> 08:20', rolling_end(at(3, 0)).strftime('%H:%M'), '08:20')
    # 11-16 实测断档点：03:29 起跑 base 停 08:29，把 08:30 盘前速递截在段外 1 分钟 -> 秒退
    expect('03:29 凌晨命中延伸覆盖 08:30 盘前速递', rolling_end(at(3, 29)).strftime('%H:%M'), '08:49')
    expect('00:27 命中受上限约束 -> 05:27', rolling_end(at(0, 27)).strftime('%H:%M'), '05:27')

    # 窗口键必须与主程序一致（错一个就重复推或漏推）；用当天日期动态断言
    _t = datetime.datetime.now(BJ).strftime('%Y-%m-%d')
    expect('hourly 键', slot_done_key(10, 0, 'hourly'), f'hourly|{_t}|10')
    expect('news 11:40 键', slot_done_key(11, 40, 'news'), f'news|{_t}|1140')
    expect('ext 21:38 键', slot_done_key(21, 38, 'ext'), f'ext|{_t}|2135')
    expect('pulse 10:20 键', slot_done_key(10, 20, 'pulse'), f'pulse|{_t}|1020')
    expect('pulse 13:50 键', slot_done_key(13, 50, 'pulse'), f'pulse|{_t}|1350')
    expect('idx30 09:38 键', slot_done_key(9, 38, 'idx30'), f'idx30|{_t}|0938')
    expect('idx30 14:38 键', slot_done_key(14, 38, 'idx30'), f'idx30|{_t}|1438')
    expect('buypoint 10:42 键', slot_done_key(10, 42, 'buypoint'), f'buypoint|{_t}|1042')
    expect('buypoint 13:42 键', slot_done_key(13, 42, 'buypoint'), f'buypoint|{_t}|1342')
    expect('buypoint 14:42 键', slot_done_key(14, 42, 'buypoint'), f'buypoint|{_t}|1442')
    expect('indbuy 10:43 键', slot_done_key(10, 43, 'indbuy'), f'indbuy|{_t}|1043')
    expect('indbuy 13:43 键', slot_done_key(13, 43, 'indbuy'), f'indbuy|{_t}|1343')
    expect('indbuy 14:43 键', slot_done_key(14, 43, 'indbuy'), f'indbuy|{_t}|1443')
    # 09:38 / 14:38 必须选中 idx30（:38 紧跟 break:37，不与 watch 的 :45 抢）
    for _hh, _mm in ((9, 38), (14, 38)):
        _pick = pick_slot(datetime.datetime(2026, 12, 3, _hh, _mm, tzinfo=BJ), set())
        expect(f'{_hh:02d}:{_mm:02d} 选中 idx30', _pick, 'idx30')
    # 10:42 / 13:42 / 14:42 必须选中 buypoint（:42 紧跟 break:37，不与 watch 的 :45 抢）
    for _hh, _mm in ((10, 42), (13, 42), (14, 42)):
        _pick = pick_slot(datetime.datetime(2026, 12, 3, _hh, _mm, tzinfo=BJ), set())
        expect(f'{_hh:02d}:{_mm:02d} 选中 buypoint', _pick, 'buypoint')
    # 10:43 / 13:43 / 14:43 必须选中 indbuy（:43 紧跟 buypoint:42 错峰）
    for _hh, _mm in ((10, 43), (13, 43), (14, 43)):
        _pick = pick_slot(datetime.datetime(2026, 12, 3, _hh, _mm, tzinfo=BJ), set())
        expect(f'{_hh:02d}:{_mm:02d} 选中 indbuy', _pick, 'indbuy')
    # 在炒什么（hot）10 分钟档：与 break/buypoint/indbuy 同刻时错峰顺延，不互相吞掉
    expect('10:02 选中 hot', pick_slot(at(10, 2), set()), 'hot')
    expect('13:32 选中 hot', pick_slot(at(13, 32), set()), 'hot')
    _s2 = set()
    expect('10:22 break 先于 hot', pick_slot(at(10, 22), _s2), 'break')
    expect('10:23 hot 顺延补上', pick_slot(at(10, 23), _s2), 'hot')
    _s3 = set()
    expect('10:42 先 buypoint', pick_slot(at(10, 42), _s3), 'buypoint')
    expect('10:43 再 indbuy', pick_slot(at(10, 43), _s3), 'indbuy')
    expect('10:44 hot 顺延补上', pick_slot(at(10, 44), _s3), 'hot')
    expect('hot 10:22 键', slot_done_key(10, 22, 'hot'), f'hot|{_t}|1022')

    print(f'\n[SELFTEST] 失败 {fails} 项')
    return 0 if fails == 0 else 1


# ---------------------------------------------------------------- 主流程
def report_gaps() -> None:
    """退出前把"今天名义时刻已过宽容窗、但仍没推"的槽列出来，让缺口可追溯。"""
    try:
        now = bj_now()
        minutes = minutes_of(now)
        done = _read_json(SLOT_DONE)
        if now.weekday() >= 5:
            log('休市日：按各槽 holiday_slot 走，不统计工作日缺口')
            return
        gaps = []
        for hour, minute, slot, _window, late in FIXED_SLOTS:
            start = hour * 60 + minute
            if start + late >= minutes:
                continue          # 还没过窗，不叫缺口
            if is_done(hour, minute, slot, done):
                continue
            gaps.append(f'{hour:02d}:{minute:02d}{slot}')
        if gaps:
            log('今日已过窗未推 %d 个槽：%s' % (len(gaps), '、'.join(gaps)))
        else:
            # 2026-11-10：原来写「今日应推槽位全部已落地，无缺口」，极易被读成"今天全推完了"，
            # 实际只表示"已经过窗的那些槽都推了"，未到点的槽一个没提。09:30 段尾打印这句，
            # 当时的排查就被它误导，以为全天已完成。改成把"还没到点的槽"一并列出来。
            _left = [f'{h:02d}:{m:02d}{s}' for h, m, s, _w, _lt in FIXED_SLOTS
                     if h * 60 + m > minutes]
            log('已过窗槽位全部已落地（无漏推）；还没到点的 %d 个：%s'
                % (len(_left), '、'.join(_left[:8]) if _left else '无'))
    except Exception as exc:  # noqa: BLE001
        log(f'缺口统计失败: {exc}')


def _write_exit_info(tag: str) -> None:
    """把退出原因 + 本次落地槽数落成文件，供 workflow 的接力 step 判定。

    云端 job 日志拿不到（匿名下载 403），只能靠仓库内文件传递这一棒的价值：
    「跑满 600 秒」不该是唯一接力理由 —— 一棒只跑 279 秒但已经推了一张卡，
    断在这里照样会让后面几个小时全空（11-16 20:05 notice 就是这么丢的）。
    """
    try:
        with open(os.path.join(DATA_DIR, 'sched_exit.txt'), 'w', encoding='utf-8') as fh:
            fh.write('%s|executed=%d|%s\n' % (tag, _EXEC_N,
                                              bj_now().isoformat(timespec='seconds')))
    except Exception:  # noqa: BLE001  这条写不出来不该影响退出
        pass


def finish(tag: str) -> int:
    """退出前把日志与状态写回仓库，保证云端每次都留下可追溯痕迹。

    任何退出都先算一遍"今天哪些槽已过窗却没推"写进日志——用户问的就是"到底按时推没推"，
    这条不留痕就等于没法查。持久化仍只覆盖有意义的退出：weekend-end / roll-end / idle
    （idle 是"接下来窗口里没槽"，一天最多几次，不会把历史刷脏）；weekend-busy 让位不写。
    """
    log(f'退出原因：{tag}')
    _write_exit_info(tag)
    report_gaps()
    if tag == 'preempted':
        # 让位者的本地 marker 可能是过期的旧段：再推一次就会把接管者覆盖掉。
        # 让位只写本地日志，不碰仓库状态。
        _flush_log()
        return 0
    if tag in ('weekend-end', 'roll-end', 'idle'):
        try:
            persist_state(tag)
        except Exception as exc:  # noqa: BLE001
            log(f'退出持久化失败: {exc}')
    return 0


def main() -> int:
    if '--selftest' in sys.argv:
        return _selftest()

    bj = bj_now()
    log(f'启动调度器 v6，当前北京时间 {bj:%Y-%m-%d %H:%M:%S} 星期{"一二三四五六日"[bj.weekday()]}')

    # ---- 周末/休市日：滚动守候，逐窗出卡后等下一窗 ----
    # 2026-11-14：原来推完一窗立刻 return finish('weekend-end')，run 只有几秒到几分钟，
    # 达不到 workflow 里"跑满 600 秒才预约下一棒"的接力门槛 → 休市日接力链必断，
    # 只能等 GitHub cron；而本仓库 schedule 被平台系统性节流（注释实测名义 96 次只真触发 3 次）。
    # 当天 08:00-12:15 整段零启动、08 点与 10 点两窗直接漏推，就是这个断链的后果。
    # 改法：一次 run 守到当天最后一个休市窗口之后（最长 300 分钟，与工作日滚动段一致），
    # 每到偶数小时窗口就出一次卡；run 活得够久 → 接力恢复正常 → 全天不再赌 cron。
    if bj.weekday() >= 5:
        # 2026-11-29 用户指令：休市日不再每 2 小时推，改成 21:00 一天一次
        #   周六 21:00 = 当天全部消息面；周日 21:00 = 周六+周日两天合并成一张。
        day_key = bj.strftime('%Y-%m-%d')
        seg = f'weekend-{day_key}-2100'
        target = bj.replace(hour=21, minute=0, second=0, microsecond=0)
        # 2026-12-06 修复「周末全天汇总没推」：原来「距 21:00 超过 5 小时就秒退」，
        # 秒退的 run 跑不够 600 秒且零槽落地 → 被 workflow 的「空转不接力」挡回 → 16:00 之后
        # 没有任何一棒活着，21:00 只能赌 cron；当天 cron 只命中 00:24 与 14:57 两次，直接漏推。
        # 改法：白天（08:00 起）启动的棒一律守满 min(21:00, +5h)，守不满就把棒交出去
        # （DRIVE_SEC 远超 600，接力必触发），链条一棒接一棒守到 21:00；凌晨不常驻，交给白天第一棒。
        if bj >= target:
            if (bj - target).total_seconds() > 3 * 3600:
                log('已跨到次日（21:00 后超过 3 小时），本日休市汇总不再补推')
                return finish('weekend-end')
            end = bj + datetime.timedelta(minutes=20)
        else:
            end = min(target, bj + datetime.timedelta(minutes=300))
            if end < target:
                if bj.hour < 8:
                    log(f'距 21:00 尚有 {int((target - bj).total_seconds() // 60)} 分钟，'
                        '凌晨不常驻，交给白天第一棒')
                    return finish('weekend-end')
                log(f'距 21:00 尚有 {int((target - bj).total_seconds() // 60)} 分钟，'
                    f'本棒守到 {end:%H:%M} 后交棒，靠接力接到 21:00')
        if not acquire_segment(bj, seg, end):
            log(f'周末 {seg} 段已有存活调度器，本 run 让位退出')
            return finish('weekend-busy')
        log(f'休市日单档：守到 {end:%H:%M}，21:00 出「周末重要消息面·汇总」一次')
        last_chk = bj_now()
        last_hb = bj_now()
        fired = False
        while True:
            now = bj_now()
            if now >= target and not fired:
                run_slot('watch')   # 休市日闸门 → holiday_slot（按日期去重，21:00 前不推）
                fired = True
            if fired or now >= end:
                break
            if (now - last_chk).total_seconds() >= 240:
                last_chk = now
                try:
                    pull_latest()
                    m_now = _read_json(MARKER)
                    _seg_now = (m_now.get('seg') or '')
                    if _seg_now and _seg_now != seg:
                        log(f'段标记已切到 {_seg_now}，本 run 让位退出')
                        return finish('preempted')
                    if not _seg_now:
                        _resign_segment(seg, end)
                except Exception as _e:  # noqa: BLE001
                    log(f'段标记复查异常（不影响继续）：{_e}')
                if (bj_now() - last_hb).total_seconds() >= HEARTBEAT_GAP:
                    last_hb = bj_now()
                    heartbeat()
            time.sleep(15)
        release_segment()
        log(f'休市日单档完成（{bj_now():%H:%M}），退出')
        return finish('weekend-end')

    # ---- 工作日：滚动占段 ----
    # 不再绑定"固定三段班次"。GitHub 对本仓库的 schedule 实测延迟 2-15 小时
    # （11-06 八次 run 只有 09:59 那次落在上午班次内，17:15 与 21:06 被旧 pm/night
    # 边界挡在门外，收盘复盘整段丢失），所以改成：
    #   启动门槛 = "接下来这个滚动窗口里还有待跑槽"，而不是"现在正好在班次里"；
    #   一旦启动就吃满随后 300 分钟（段尾 45 分钟内能接上下一槽再顺延）。
    # 副产物：凌晨触发的 run 会一路守到早盘第一个槽（省得早盘再赌一次 cron）。
    executed: set = set()
    missed: set = set()
    end = rolling_end(bj)
    if not pending_within(bj, end, executed):
        # 2026-11-16：深夜/凌晨"窗口内暂无槽"不是该退出，而是该把这一棒空守满交给接力棒推进。
        # 旧逻辑在这里秒退，而秒退的 run 又被 relay 的「跑不够 10 分钟不接力」挡回，
        # 于是 22:50 之后到 08:30 的 9.5 小时空档完全靠 cron 运气 —— 11-16 早盘整段丢失。
        if bj.hour >= 22 or bj.hour < 8:
            log(f'深夜/凌晨窗口内暂无槽，空守到 {end:%H:%M} 后交棒（不秒退）')
        else:
            log(f'接下来 {(end - bj).total_seconds() / 60:.0f} 分钟内已无待跑槽位，本 run 直接退出')
            return finish('idle')

    seg_name = f'roll-{bj:%H%M}'
    if not acquire_segment(bj, seg_name, end):
        log(f'滚动段 {seg_name} 已被存活调度器占用，本 run 让位退出（防并发双推）')
        return finish('roll-busy')

    # 启动补跑：先把本次触发之前漏掉的槽补上（受宽容窗约束，过窗不补）
    # v15：补跑前再拉一次去重表——上一个 run 的状态推送若刚好被拒（fetch first），
    # 本地 slot_done 是旧表，照着补跑就是重复推送。
    pull_latest()
    for _h, _m, slot in backfill_pending(bj_now(), executed):
        run_slot(slot, _h, _m)

    log(f'滚动段 {seg_name} 调度至 {end:%H:%M}，共可覆盖约 {(end - bj_now()).total_seconds() / 60:.0f} 分钟')
    last_chk = bj_now()
    last_hb = bj_now()
    while bj_now() < end:
        now = bj_now()
        # 2026-11-09：每 4 分钟复查一次段标记。如果段已被别的 run 接管（本段被判死），
        # 立刻让位，绝不能让两个 run 同时按时刻表推同一槽（重复推送）。
        if (now - last_chk).total_seconds() >= 240:
            last_chk = now
            try:
                pull_latest()
                m_now = _read_json(MARKER)
                _seg_now = (m_now.get('seg') or '')
                if _seg_now and _seg_now != seg_name:
                    log(f'段标记已切到 {_seg_now}，本 run 让位退出')
                    return finish('preempted')
                if not _seg_now:
                    log('远端段标记为空（自己的写回丢了，不是被接管），重新宣示本段权后继续')
                    _resign_segment(seg_name, end)
            except Exception as _e:  # noqa: BLE001
                log(f'段标记复查异常（不影响继续）：{_e}')
            # 空转期心跳：段里长时间没有槽要跑时也要证明自己活着（v9）
            if (now - last_hb).total_seconds() >= HEARTBEAT_GAP:
                last_hb = now
                heartbeat()
        slot = pick_slot(now, executed)
        if slot:
            _ph, _pm = plan_of(slot, now)
            run_slot(slot, _ph, _pm)
            continue
        if not pending_within(now, end, executed):
            if now.hour >= 22 or now.hour < 8:
                # 深夜/凌晨空守：本段就是用来把接力棒推到早盘的，不许提前让位
                report_new_misses(executed, missed)
                time.sleep(15)
                continue
            log('本段剩余时间内已无待跑槽位，提前让位退出')
            break
        report_new_misses(executed, missed)
        time.sleep(15)

    release_segment()
    log(f'滚动段调度结束（{bj_now():%H:%M}），退出')
    return finish('roll-end')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as _crash:  # noqa: BLE001
        # 2026-11-17：异常崩掉时也要留下退出信息文件，否则 workflow 的接力 step
        # 读不到 tools/data/sched_exit.txt，会把一次崩溃当成「零槽落地」跳过接力，
        # 后面几个小时无人接手 —— 与 11-16 那条断链是同一个后果。
        log(f'调度器异常退出：{_crash}')
        _write_exit_info('crash')
        _flush_log()
        sys.exit(1)
