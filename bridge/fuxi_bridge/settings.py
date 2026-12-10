"""桥接的行为设置：/state/settings.json，改了自动生效（不用重建容器）。

分工：
  .env            只放部署相关（地址、令牌、端口、目录），改了要重启。
  settings.json   桥接的行为开关，这里登记的每一项。遥控 /设置、对外 API（以后的管理台）都改它。
  内核配置        内核自己管的（模型、表情包开关、搭话时段…）。登记项里标了 kernel 的只是转发给内核，
                  桥接不另存一份。

第一次生成 settings.json 时，从旧的环境变量（FUXI_CARE 等）取初始值，之后环境变量不再起作用。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

_ON = {"1", "true", "on", "yes", "开", "开启", "打开", "是"}
_OFF = {"0", "false", "off", "no", "关", "关闭", "否"}
_EMPTY = {"", "无", "空", "-", "none", "清空"}
_QUIET = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-(([01]\d|2[0-3]):[0-5]\d|24:00)$")


@dataclass(frozen=True)
class Item:
    key: str                 # settings.json 里的键，也是 Bridge 上的属性名
    label: str               # 中文名（遥控指令里用）
    type: str                # bool | int | text | list | choice
    default: object
    desc: str
    choices: dict = field(default_factory=dict)   # choice：值 → 中文
    env: str = ""            # 旧环境变量名：只在第一次生成文件时取初始值
    kernel: tuple = ()       # 非空 = 内核管的配置路径，只转发
    min: int = 0
    max: int = 0
    scale: int = 1           # 内核存小数、这里用整数显示时的倍数（如概率 0.03 显示成 3%）


ITEMS: list[Item] = [
    Item("vision", "看图", "choice", "all", "收到图片时用内核的看图模型看懂内容",
         {"all": "全部", "private": "只看私聊", "off": "关闭"}, env="FUXI_VISION"),
    Item("fetch_original", "等原图时打开会话", "bool", True,
         "要看图、原图却还没下载（只有缩略图）时，在微信里打开那个会话让微信去下原图（只打开，不发任何东西；"
         "Linux 微信只给打开着的会话自动下原图）；同一会话 20 秒内最多开一次"),
    Item("voice", "语音转文字", "choice", "all", "收到语音时用内核的语音识别转成文字（服务商跟随内核 voice 配置）",
         {"all": "全部", "private": "只听私聊", "off": "关闭"}),
    Item("care_on", "主动搭话", "bool", True, "一阵子没人说话时主动找主人聊一句（时段/间隔/上限由内核定）",
         env="FUXI_CARE"),
    Item("master_always_reply", "群里必回主人", "bool", False,
         "主人在群里说话时不用 @ 她也每条必回（绕过冷却与概率）；关掉后和群友同规则，私聊不受影响",
         kernel=("group", "masterAlwaysReply")),
    Item("free_chat_pct", "插话概率", "int", 6, "没人 @ 她时，每条群消息有百分之几的概率接一句（要先在人设里打开「群里主动接话」）",
         kernel=("group", "freeChatChance"), min=0, max=30, scale=100),
    Item("free_chat_cooldown", "插话冷却", "int", 0, "她在群里说完话后多少秒内不主动插话（被 @ 照样回）",
         kernel=("group", "cooldownSec"), min=0, max=7200),
    Item("group_talk_ratio", "群里主动开口额度", "int", 50,
         "没被 @ 时，最近一小时浮汐主动开口的轮次不超过群友发言数的百分之几（至少留 3 轮；多气泡合并算 1 轮，被 @/引用和欢迎新人不占额度，关于浮屿/浮汐的话题不受限）；超了就只回 @、引用和浮屿/浮汐话题，0 = 不限",
         min=0, max=300),
    Item("owner_wait_min", "主人没回就接", "int", 8,
         "用户群里群友报问题（没 @ 谁）时主人正好在群里，浮汐先让开；过了这么多分钟主人还没回这位群友，浮汐就接着答。"
         "主人说「问问 ai」「让浮汐看看」或只 @ 浮汐（可引用那条）时不等，马上答；0 = 主人在就一直不接", min=0, max=120),
    Item("unprompted_guard", "插话要有料", "bool", True,
         "用户群里不是对浮汐说的话：内核自己起意的插话（随机插话、看到「你」字就接）不发；浮汐主动答疑、反馈回执里"
         "「没资料 / 不确定 / 你再说说」和猜测的句子删掉，删完没剩有用的就整条不发。被 @、被引用、接着跟她聊的照常回"),
    Item("repeat_window_s", "不说重复话", "int", 60,
         "群里新回复和浮汐自己这么多秒内说过的话基本一样的（按字的相似度），重复的句子删掉，整条都重复就不发；0 = 不查",
         min=0, max=600),
    Item("slow_ack_s", "慢回复先应一声", "int", 25,
         "群里有人 @ 浮汐问问题、过了这么多秒（从他发消息算）还没出回复时，先 @ 他回一句「收到，在查」；主人 @ 的不应；0 = 不应",
         min=0, max=600),
    Item("group_max_chars", "群聊单条字数", "int", 240, "群里单条回复的最大字数（防止技术解释被半句截断）",
         kernel=("chat", "groupMaxChars"), min=60, max=600),
    Item("stickers", "表情包", "bool", False, "回复后按情绪发表情包（图库用 /存表情 填）",
         kernel=("features", "stickers")),
    Item("owners", "主人", "list", [], "主人的 wxid：主动搭话只找主人，主人能用内核管理指令",
         env="FUXI_OWNER_WXIDS"),
    Item("self_names", "bot名字", "list", [], "群里有人 @ 这些名字也算 @ bot（微信昵称和群昵称会自动加上）",
         env="FUXI_SELF_NAMES"),
    Item("assistant_groups", "产品助手群", "list", [], "这些群里有人 @ bot 提问时，先从浮屿资料里找相关段落给内核参考；"
         "找不到又像是提问，就私聊主人（群名或 chat_id，多个用逗号）"),
    Item("fuyu_qa_pct", "浮屿答疑概率", "int", 100,
         "产品助手群里没人 @ 她、但有人问浮屿用法/版本/已知问题且资料能答上时，主动接话的概率（%）",
         min=0, max=100),
    Item("fuyu_qa_delay", "答疑避让秒数", "int", 8,
         "产品助手群里没人 @ 她、准备主动答疑时先观察多少秒；期间如果群里已有新消息（主人或群友接了话）就自动让贤；0 = 不等",
         min=0, max=30),
    Item("fuyu_feedback_pct", "反馈兜底概率", "int", 100,
         "产品助手群里群友报 bug 或提建议、没人 @ 她且主人没立刻回复时，主动接话并确认记下的概率（%）",
         min=0, max=100),
    Item("fuyu_chat_pct", "浮屿闲聊概率", "int", 100,
         "产品助手群里没人 @ 她、但聊到浮屿/浮汐（非提问）时主动插一句的概率（%，受浮屿插话冷却限制）",
         min=0, max=100),
    Item("fuyu_chat_cooldown", "浮屿插话冷却", "int", 0,
         "产品助手群里主动聊浮屿（非提问）后，至少隔多少秒再插下一句（被 @ 和能答上的提问不受此限，0 = 不冷却）",
         min=0, max=3600),
    Item("source_url", "源码地址", "text", "https://github.com/TixXin/Fuxi",
         "有人问 bot 的源码时直接回这个地址（内核是 AGPL-3.0，要让对话的人拿得到源码）；空 = 不回"),
    Item("knowledge_repo", "资料仓库", "text", "TixXin/Fuyu", "产品助手的资料来源：公开 GitHub 仓库（owner/name），每 6 小时同步一次"),
    Item("feedback_groups", "反馈群", "list", [], "收集这些群里对浮屿的反馈（bug / 建议 / 提问），整理后发摘要和群小结"
         "（群名或 chat_id，多个用逗号；空 = 不收集）"),
    Item("feedback_fetch_video", "反馈视频下载", "bool", True,
         "反馈群有人发视频时，在微信里点开它让微信下载原视频，存给 fuxi-fb（只点开再关掉，不发任何东西）"),
    Item("feedback_read_media", "读懂反馈文件和录屏", "bool", True,
         "反馈群有人发日志 / 文本 / zip 文件或录屏时，读出报错行、抽几帧交模型看，结果补进反馈原话（整理、开 issue、自动驾驶都能看到）"),
    Item("feedback_known_reply", "认出已知问题", "bool", True,
         "群友报的问题和已有反馈是同一个时，当场挂到那条上，接话时告诉他现在的进度（修好发版时一起 @ 他）；"
         "先按字面挑候选，再让模型判断是不是同一个问题"),
    Item("faq_grow", "问答沉淀", "bool", True,
         "每周日 21:00 把这周群里问过、答过的问题交给模型挑，写进浮屿仓库 docs/faq.md 开 PR（不自动合并，私聊你回「合并」）；"
         "要 .env 的 FUXI_GITHUB_QR_TOKEN，没配就只私聊挑出来的问答"),
    Item("group_moderation", "群治理提醒", "bool", True,
         "反馈群里有人疑似发广告（规则挑候选、模型确认）或刷屏时私聊提醒你；浮汐只提醒，不踢人、不在群里说；/群管 看记录"),
    Item("feedback_followup_days", "反馈追问天数", "int", 14,
         "反馈群里有人追问自己这么多天内报过的反馈（「修好了吗」「还是这样」）时，没 @ 也按反馈记录答进度，"
         "并把追问挂到原条目上（已处理过的改成待复核）；0 = 关闭", min=0, max=90),
    Item("autopilot_mode", "自动驾驶", "choice", "triage",
         "Mac 上的 fuxi-autopilot 用 agy 分诊新反馈并私聊你结论；「分诊并自动出 PR」时规则放行的低风险问题直接修、开 PR；"
         "「自动合并」再对这些开 GitHub 自动合并（CI 全过才合）；「自动发 beta」再每天按时发 beta（只发 beta，不发正式版）。"
         "Mac 没装守护进程时什么也不发生",
         {"off": "关闭", "triage": "只分诊", "pr": "分诊并自动出 PR", "merge": "自动出 PR 并自动合并",
          "beta": "自动合并并自动发 beta"}),
    Item("autopilot_beta_time", "自动beta时间", "text", "21:00",
         "自动驾驶模式为「自动合并并自动发 beta」时，每天几点检查要不要发 beta（支持多个时间点如 12:30,21:00）；空 = 不按定时发"),
    Item("autopilot_beta_batch", "攒单自动发beta", "int", 0,
         "自动合并满几条修复且距上一班满 3 小时后不等定时点直接自动发 beta；0 = 只按定时点或加急发", min=0, max=20),
    Item("autopilot_beta_ride_along", "合乘发beta", "bool", False,
         "main 上有你本人通过 mq:land 合入且已写好规范中英文 Release note 的提交时，允许随自动 beta 车次一起发；关 = 拦下等你手发"),
    Item("autopilot_idle_backlog", "闲时主动巡航", "bool", False,
         "队列连续空闲满 2 小时且模型额度充足（>50%）时，自动重拾 1 条此前挂起的技术债尝试提 Draft PR"),
    Item("autopilot_auto_go", "自动开工等待", "int", 60,
         "自动驾驶发给你的「先问你」卡片（和只分诊模式下的「直接修」）送到后，多少秒没回复就按分诊推荐的方案自动开工；"
         "这类出了 PR 也不自动合并。夜里暂存的卡片从早上发出时算起；0 = 关闭，一直等你回", min=0, max=86400),
    Item("autopilot_merge_wait", "自动合并等待", "int", 60,
         "自动驾驶的 PR 要你回「合并」时，通知送到后多少秒没回复就开 GitHub 自动合并（CI 全过才合，不绕过检查）；"
         "回 /别合 编号 可拦下；0 = 关闭，一直等你回", min=0, max=86400),
    Item("autopilot_daily_cap", "自动修复上限", "int", 15, "自动驾驶每天最多开工修几条（你 /做 批准的不占名额）", min=0, max=50),
    Item("autopilot_triage_settle_sec", "新反馈分诊冷却", "int", 300,
         "新群反馈静默多少秒后再送分诊，等群友把细节、链接、截图和视频发齐（0 = 立即分诊，最长不超过 2 倍冷却防饿死）",
         min=0, max=1800),
    Item("autopilot_dm_mode", "自动驾驶私聊", "choice", "auto",
         "自动驾驶的私聊怎么发：每条都私聊 / 攒成一张（只把要你拍板的——先问你、高风险、等合并、修不动的——攒起来，"
         "够 6 件或最早那件等了 30 分钟合成一张发；进展不私聊，记在管理台「自动驾驶」页）/ 多了再攒（近 24 小时私聊"
         "达到「私聊攒卡阈值」才攒）",
         choices={"each": "每条都私聊", "batch": "攒成一张", "auto": "多了再攒"}),
    Item("autopilot_batch_at", "私聊攒卡阈值", "int", 15, "「多了再攒」时，近 24 小时自动驾驶私聊达到这么多条就改成攒成一张",
         min=1, max=500),
    Item("autopilot_cap_ample", "额度充足时修复上限", "int", 30,
         "Mac 上 agy 的主实现模型额度还剩 60% 以上时，每天最多开工修几条（平时按「自动修复上限」；比它小时不生效）",
         min=0, max=100),
    Item("autopilot_gh_author_daily_cap", "单账号日自动修复上限", "int", 1,
         "同一个外部 GitHub 账号每天最多自动开工修几条（超出的改为先问你，防刷单耗尽额度）；0 = 不单独限制", min=0, max=20),
    Item("autopilot_orca", "交给Orca", "bool", True,
         "主人说「交给 orca」时，这条反馈改由 Mac 上 Orca 里的 agent 写代码：自动驾驶开 issue、在 Orca 起工作区交出去，"
         "出了 PR 照常审查、合并、发 beta 回群；关掉后「交给 orca」不再接，只走自动驾驶自己的 agy 路线"),
    Item("autopilot_github_issues", "自动处理仓库issue", "bool", True,
         "把浮屿 GitHub 仓库里别人直接提的新 issue（排除仓库主人自己提的、微信群开的、带 wontfix/invalid/autopilot-skip 标签的）也纳入自动驾驶队列"),
    Item("autopilot_checks_remote", "自动驾驶检查走winrel", "bool", False,
         "开 = Mac 守护进程跑浮屿的 pnpm check / test / 回归时改用 pnpm heavy 转到 winrel（隔离账号 fuxiauto-ci），"
         "连不上就退回本机跑；关 = 都在 Mac 本机跑。要先按 docs/feedback-autopilot.md 配好 winrel 账号和钥匙"),
    Item("autopilot_beta_follow", "beta由别处发", "bool", False,
         "开 = 浮汐不再自己发浮屿 beta（定时、攒单、加急、/发beta 都不发），只盯 origin/main 上新发布的版本："
         "里面带上的自动驾驶修复照样回 issue 并关闭、回群 @ 反馈人。12-07 起 beta 只由 Orca 每小时那条发"),
    Item("autopilot_beta_notify", "测试版回群通知", "bool", True,
         "自动 beta 发布并核对安装包齐备后，自动在反馈群 @ 反馈人通知可切测试通道体验"),
    Item("autopilot_auto_yank", "自动撤回异常beta", "bool", True,
         "自动驾驶发出的测试版在 48 小时内若有多位用户独立反馈严重崩溃/无法启动，经核实后自动把 beta-channel 清单切回上一健康版本并降档为只出 PR"),
    Item("autopilot_urgent_beta", "严重崩溃加急beta", "bool", True,
         "分诊判定高危（severity=high）的严重 bug 修复合入 main 且满 3 小时冷却后，不等晚间定时车次直接触发加急 beta"),
    Item("autopilot_nightly_review_time", "自动驾驶夜审时间", "text", "03:30",
         "每天几点自动复盘过去 24 小时返工/重开与卡死案例，提纯文档 PR 更新浮屿 LESSONS.md 与 IMPOSSIBLE.md；空 = 关闭"),
    Item("autopilot_deny_paths", "自动修复禁区", "list",
         [".github/", "scripts/release/", "src-tauri/capabilities/", "src-tauri/tauri.conf.json", "package.json",
          "pnpm-lock.yaml", "src-tauri/Cargo.toml", "src-tauri/Cargo.lock", "updater", "plugin_kernel/"],
         "自动驾驶分诊涉及、或改动碰到这些路径（前缀或包含）就不自动修，改成先问你"),
    Item("promise_guard", "拦空头承诺", "bool", True,
         "主人私聊或 @ 她时，回复里答应「跑完私发你 / 稍后给你」但这一轮没真的派出任务：删掉承诺，改问要不要派给 Mac 去办"),
    Item("research_on", "联网调研", "bool", True,
         "主人让浮汐「全网调研 XX 出报告」时建调研任务，交给 Mac 上的调研守护进程（fuxi-agent 带起）联网跑，"
         "跑完把摘要和全文私发主人；关 = 不建任务、直说做不了"),
    Item("research_daily_cap", "每日调研上限", "int", 3, "每天最多建几个调研任务（排队时就取消的不算）", min=0, max=20),
    Item("research_engine", "调研引擎", "choice", "claude",
         "Mac 上用什么跑调研：Claude Code（只开 WebSearch/WebFetch，花 Claude 额度）或 gemini-api 的 Deep Research "
         "（花每月 $100 的 API 额度）",
         {"claude": "Claude", "gemini": "Gemini Deep Research"}),
    Item("research_timeout_min", "调研超时分钟", "int", 45, "单个调研任务最多跑多少分钟，超时判失败（不重跑）", min=5, max=180),
    Item("research_cards", "调研报告发卡片", "bool", True,
         "调研跑完先私发卡片图（最多 3 张，仿版本更新分享图），再发一句摘要；关掉或画图、发图失败时照旧分段发文字"),
    Item("group_tip_at", "每周小贴士", "text", "周四 12:30",
         "每周这个时候在反馈群发一条「你可能不知道」的功能小贴士（从浮屿功能文档里挑，优先跟最近提问相关的），如「周四 12:30」；空 = 不发"),
    Item("watch_groups", "只读的同类群", "list", [],
         "浮汐号所在的同类软件用户群：浮汐在这些群里绝不说话、不收反馈，只每周读一遍给主人出需求和抱怨周报"),
    Item("watch_report_at", "同类报告时间", "text", "09:00",
         "「09:00」= 每天这个点私聊主人同类群前 24 小时的日报（漏了按天补发）；「周六 10:00」= 每周发 7 天的周报；空 = 不发"),
    Item("selfcheck_weekly", "每周自检", "bool", True,
         "每周一 10:00 私聊主人上周的自检：群里说话量、@ 有没有回、被纠正几次、私聊发了多少条；/自检 随时看"),
    Item("learn_owner_answers", "记下主人的解答", "bool", True,
         "主人在反馈群里引用或 @ 群友的提问作答时，让模型整理成一问一答记进本地问答（/资料 问答 看、/资料 删 编号 删）"),
    Item("digest_open_only", "摘要只列没处理完的", "bool", True,
         "每天的反馈摘要只逐条列还没修好、没解答的；已处理的只记个数（11-28 让摘要别列已处理的，规则写进了人设，代码拼的摘要没听）"),
    Item("digest_time", "反馈摘要时间", "text", "12:00", "每天几点私聊主人发反馈摘要（过去 24 小时）；空 = 不发"),
    Item("group_summary_time", "群小结时间", "text", "20:00", "每天几点在反馈群发当天的反馈小结（不带人名，没有反馈不发）；空 = 不发"),
    Item("no_defer_guard", "群里不推给开发者", "bool", True,
         "用户群里的回复发出去前去掉「转给煜哥 / 得煜哥看 / 等他那边有结论」这类话，补一句「会自动排进处理」；"
         "账号、合作、商务、投诉照旧可以说转告开发者（12-07 21:30 浮汐还在说「转给煜哥看」）"),
    Item("handoff_dm", "答不上时私聊我", "bool", False,
         "群里有人问的浮屿资料里没有时，另外私聊你一条【浮屿群求助】；关 = 只记进群反馈、2 分钟后整理，问题和建议交给自动驾驶"
         "（12-07 起默认关：不再事事等你）"),
    Item("group_summary_card", "群小结发分享图", "bool", True,
         "群小结画成仿版本更新分享图的卡片发到群里，再配一句话；关掉或画图、发图失败时照旧发文字"),
    Item("outreach", "群营业", "bool", True, "在反馈群里：新人进群欢迎、冷场时每天说一句、修好后 @ 反馈人"),
    Item("idle_hours", "冷场时长", "int", 2, "反馈群多少小时没人说话算冷场（每天最多说一次）", min=1, max=12),
    Item("open_hours", "营业时段", "text", "10:00-21:30", "冷场发言只在这段时间里发，如 10:00-21:30"),
    Item("owner_notify_hours", "主人通知时段", "text", "09:00-24:00",
         "群反馈、转人工、社区 PR、夜间换码等被动私聊提醒只在这段时间发给你（其余时段暂存，到点汇总发；你主动发指令与远程 Agent 不受限）；空 = 24 小时实时发"),
    Item("fix_notify", "修复通知", "choice", "preview", "浮屿发正式版时 @ 当初反馈这些问题的人",
         {"preview": "先预览", "direct": "直接发", "off": "关闭"}),
    Item("issue_notify", "建单回群通知", "bool", True,
         "群反馈建好 GitHub issue 后，自动在群里 @ 当初反馈的人告知已建单和 issue 链接"),
    Item("intake_enabled", "Orca自动整理建单", "bool", True,
         "群反馈连续静默无新增说明后，自动调用 Mac Orca 专属 agy 会话查聊天记录、看截图并建/更新 issue（开启时自动驾驶不对新群反馈抢跑分诊）"),
    Item("intake_settle_min", "建单静默等待(分)", "int", 5,
         "群友发完反馈/补充后至少连续多少分钟没有新增说明，再触发 Orca 自动整理建单", min=1, max=60),
    Item("intake_daily_cap", "每日自动建单上限", "int", 20,
         "每天最多自动唤醒 Orca 整理建单的轮次（0 = 不限）", min=0, max=200),
    Item("fuyu_sync", "浮屿同步", "bool", True, "每 30 分钟同步浮屿仓库的版本、issue、PR 到 /state/fuyu（仓库同「资料仓库」），"
         "用来查进度、反馈查重"),
    Item("fuyu_notify", "浮屿动态", "choice", "release", "同步发现变化时私聊主人（发到文件传输助手）",
         {"release": "只通知发版", "all": "发版+PR合并+issue开关", "off": "关闭"}),
    Item("plugins_repo", "插件市场仓库", "text", "TixXin/fuyu-plugins",
         "浮屿插件市场索引仓库（owner/name），每 10 分钟检查新 PR 与上架合并；空 = 不监控"),
    Item("community_notify", "社区PR播报", "bool", True,
         "外部贡献者在插件市场或主仓库提新 PR 时立刻私聊主人，PR 合并后自动发群上新/致谢（不受营业时段限制，仅避开静默时段与夜间下线；自动排除仓库作者本人和 bot）"),
    Item("community_ignore_users", "PR播报忽略账号", "list", [],
         "这些 GitHub 用户名不触发社区 PR 播报（仓库作者本人和常见 bot 已自动排除）"),
    Item("wechat_qr_group", "换码群", "text", "",
         "每周自动换浮屿仓库里这个微信群的二维码（群名，浮汐要在群里，最好是管理员）：旧码到期后打开群二维码截图，"
         "开 PR 直接合并（不跑 CI）；要 .env 的 FUXI_GITHUB_QR_TOKEN；空 = 不换"),
    Item("wechat_qr_next", "下一个换码群", "text", "",
         "换码群满 190 人时（微信超 200 人不能扫码进群）自动换成这个群：浮屿里的群码和群名跟着换，原来是反馈群 / 产品助手群 / "
         "白名单的新群也一样；浮汐要已经在新群里。空 = 满了只提醒主人"),
    Item("wechat_qr_time", "换码时间", "text", "00:00",
         "每天几点换一次群二维码（微信每次打开都给一张 7 天有效的新码，天天换仓库里的码就一直不过期），如 00:00；"
         "空 = 只在码到最后有效那天才换"),
    Item("agent_token_expires", "代理凭据到期", "text", "", "浮屿仓库 secret CLAUDE_CODE_OAUTH_TOKEN 的到期日（如 2027-11-24），"
         "到期前 14 天每天提醒；空 = 不提醒（开 issue 的 token 到期日自动从 GitHub 读）"),
    Item("announce_to", "发版群", "text", "", "发版公告（POST /announce）默认发到哪个群：群名或 chat_id；空 = 调用方必须指定"),
    Item("announce_confirm", "发版公告预览", "bool", False,
         "开 = 发版公告先发到文件传输助手预览，回 /发布 才进群；关 = 收到就直接发到发版群"),
    Item("reply_scope", "回复范围", "choice", "list",
         "除了白名单里的会话，还回哪些。放宽后陌生人也能和 bot 聊、会多花模型费用，也更容易被微信风控，建议先只开私聊观察；"
         "群里仍按人设的群聊策略（默认被 @ 才回）",
         {"list": "只回名单里的", "private": "名单 + 全部私聊", "groups": "名单 + 全部群", "all": "全部私聊和群"}),
    Item("blocked_chats", "不回的会话", "list", [], "这些会话任何时候都不回、不主动发（群名、备注或 chat_id，多个用逗号），优先于白名单和回复范围"),
    Item("quiet", "静默时段", "text", "", "这段时间不自动回复、不主动搭话，如 00:30-07:30；空 = 不静默",
         env="FUXI_QUIET"),
    Item("rate_chat", "单会话限速", "int", 6, "每个会话每分钟最多发几条", env="FUXI_RATE_CHAT", min=1, max=60),
    Item("rate_global", "全局限速", "int", 20, "所有会话合计每分钟最多发几条", env="FUXI_RATE_GLOBAL", min=1, max=200),
    Item("reply_self", "回复自己", "bool", False, "回复自己发到文件传输助手的消息（调试用）",
         env="FUXI_REPLY_SELF"),
    Item("settle_ms", "合并等待", "int", 1500, "私聊收到消息后再等多少毫秒，把连发的几条合在一起回",
         env="FUXI_SETTLE_MS", min=0, max=30000),
    Item("group_settle_ms", "群聊合并等待", "int", 3500, "群聊收到消息后再等多少毫秒再处理，避免人分几条说完一个问题时被切碎回复",
         min=0, max=30000),
    Item("group_burst_ms", "群聊连发等待", "int", 12000,
         "群里没 @ 浮汐的消息（或只 @ 了半句）：等发言人停这么多毫秒再处理，把分几条说的话合起来回；最多等 45 秒。0 = 跟「群聊合并等待」一样",
         min=0, max=60000),
    Item("human_quiet_s", "让人先用", "int", 8, "有人在网页版微信里动键盘鼠标时先不发，等停手这么多秒再发；0 = 不等",
         min=0, max=120),
    Item("human_max_wait_s", "最多等人", "int", 120, "等人停手最多等多少秒，超过就这条不发（记为没发出去）",
         min=10, max=900),
    Item("stale_sec", "过期秒数", "int", 120, "超过这么多秒的旧消息不再回复（正常轮询）",
         env="FUXI_STALE_SEC", min=10, max=3600),
    Item("boot_catchup_min", "重启补回分钟", "int", 60,
         "重启后回看多少分钟内还没回复的消息（私聊末段、群里被 @ 或浮屿提问/反馈，主人或她已回过的跳过）；0 = 不补回",
         min=0, max=360),
    Item("auto_relogin", "自动重登", "bool", True,
         "微信掉线卡在「重新登录 / 我知道了」弹窗时，自动点击「我知道了」并点「登录」推送手机确认（每 3 分钟最多重试 1 次）"),
    Item("relogin_cycle", "定时重登", "bool", False,
         "每隔「定时重登间隔」小时（随机）在微信里退出登录，等 5 秒再点「进入微信」登回来；"
         "微信设置里「登录方式」不是「自动」或没开「保留聊天记录」时不退出"),
    Item("night_offline", "夜间下线", "text", "",
         "每天这段时间退出微信登录、到点再点「进入微信」登回来，如 02:00-06:00；空 = 不下线。"
         "这段时间收不到也发不了消息，不告警、不自动重登，登回来后会补回没回的消息；要求登录方式是「自动」。"
         "到点 5 分钟还没自己登回来（微信要手机确认或扫码）就自动清空这一项，等微信登上后私聊主人"),
    Item("relogin_every", "定时重登间隔", "text", "3-5", "定时重登隔多少小时，写成「3-5」表示每次在 3～5 小时之间随机；最短 1 小时"),
]
BY_KEY = {i.key: i for i in ITEMS}
BY_LABEL = {i.label.replace(" ", "").lower(): i for i in ITEMS}


def find(name: str) -> Item | None:
    return BY_KEY.get(name) or BY_LABEL.get(name.replace(" ", "").lower())


def parse(item: Item, raw) -> object:
    """把用户输入（字符串或 JSON 值）转成该项的值；不合法抛 ValueError（中文说明）。"""
    t = item.type
    if t == "bool":
        if isinstance(raw, bool):
            return raw
        s = str(raw).strip().lower()
        if s in _ON:
            return True
        if s in _OFF:
            return False
        raise ValueError(f"{item.label} 只能是 开 / 关")
    if t == "int":
        try:
            v = int(str(raw).strip())
        except ValueError:
            raise ValueError(f"{item.label} 要填整数") from None
        if item.max and not item.min <= v <= item.max:
            raise ValueError(f"{item.label} 要在 {item.min}~{item.max} 之间")
        return v
    if t == "choice":
        s = str(raw).strip()
        legacy = {"1": "all", "0": "off"}   # 旧 FUXI_VISION 的写法
        s = legacy.get(s, s)
        for k, zh in item.choices.items():
            if s in (k, zh):
                return k
        raise ValueError(f"{item.label} 只能是：" + " / ".join(item.choices.values()))
    if t == "list":
        if isinstance(raw, list):
            vals = [str(x).strip() for x in raw]
        else:
            s = str(raw).strip()
            vals = [] if s.lower() in _EMPTY else re.split(r"[,，、\s]+", s)
        return [v for v in dict.fromkeys(vals) if v]
    # text
    s = str(raw).strip()
    if s.lower() in _EMPTY:
        return ""
    if item.key == "autopilot_beta_time":
        slots = [x.strip() for x in re.split(r"[,，]+", s) if x.strip()]
        if not slots or any(not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", x) for x in slots):
            raise ValueError(f"{item.label} 格式：21:00 或 12:30,21:00")
        return ",".join(slots)
    if item.key in ("digest_time", "group_summary_time", "autopilot_nightly_review_time") and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", s):
        raise ValueError(f"{item.label} 格式：12:00")
    if item.key == "watch_report_at" and not re.fullmatch(
            r"(?:(?:每天|每日)\s*|(?:周|星期|礼拜)[一二三四五六日天]\s*)?([01]?\d|2[0-3])[:：][0-5]\d", s):
        raise ValueError(f"{item.label} 格式：09:00（每天）或 周六 10:00（每周）")
    if item.key == "agent_token_expires" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        raise ValueError(f"{item.label} 格式：2027-11-24")
    if item.key in ("quiet", "open_hours", "owner_notify_hours", "night_offline") and not _QUIET.match(s):
        raise ValueError(f"{item.label} 格式：09:00-24:00")
    return s


def show(item: Item, v) -> str:
    if item.type == "bool":
        return "开" if v else "关"
    if item.type == "choice":
        return item.choices.get(v, str(v))
    if item.type == "list":
        return "、".join(v) if v else "（空）"
    return str(v) if v != "" else "（空）"


class Settings:
    def __init__(self, path: str, env: dict | None = None):
        self.path = path
        self.values: dict = {}
        self._mtime = 0.0
        self._lock = threading.Lock()
        if os.path.exists(path):
            self.reload()
        else:
            self._seed(env or {})

    def _seed(self, env: dict) -> None:
        """第一次：把还在用的旧环境变量搬进 settings.json。"""
        for it in ITEMS:
            if it.env and env.get(it.env, "").strip() != "":
                try:
                    self.values[it.key] = parse(it, env[it.env])
                except ValueError as e:
                    log.warning("旧环境变量 %s 的值不合法，用默认值：%s", it.env, e)
        self._save()
        if self.values:
            log.info("已从环境变量生成 settings.json：%s", "、".join(BY_KEY[k].label for k in self.values))

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.values, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        self._mtime = os.path.getmtime(self.path)

    def reload(self) -> bool:
        """文件被外部改过就重新读；返回是否有变化。坏文件保持旧值。"""
        try:
            mt = os.path.getmtime(self.path)
        except OSError:
            return False
        if mt == self._mtime:
            return False
        try:
            with open(self.path) as f:
                raw = json.load(f)
        except (OSError, ValueError) as e:
            log.warning("settings.json 读不了，保持原设置：%s", e)
            self._mtime = mt
            return False
        vals = {}
        for k, v in (raw.items() if isinstance(raw, dict) else []):
            it = BY_KEY.get(k)
            if not it or it.kernel:
                continue
            try:
                vals[k] = parse(it, v)
            except ValueError as e:
                log.warning("settings.json 里 %s 不合法，用默认值：%s", k, e)
        self._mtime = mt
        changed = vals != self.values
        self.values = vals
        return changed

    def get(self, key: str):
        it = BY_KEY[key]
        v = self.values.get(key, it.default)
        return list(v) if isinstance(v, list) else v

    def set(self, key: str, raw) -> object:
        it = BY_KEY[key]
        if it.kernel:
            raise ValueError(f"{it.label} 由内核管理")
        v = parse(it, raw)
        with self._lock:
            self.values[key] = v
            self._save()
        return v
