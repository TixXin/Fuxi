# 反馈自动驾驶（autopilot）设计

> 2026-12-04 起草；同日主人拍板：beta 完全自动（D 阶段）、agy Gemini 写 + Claude 审、单独 macOS 用户隔离、先上线 A+B。目标：群里新出一条反馈（FB-N）后，Mac 本机用 `agy` 自动审查、分析，由 agent 判断要不要处理；
> 要处理就自动修、自动提 PR，攒够了自动发浮屿 beta。是 [feedback-loop.md](feedback-loop.md)（F1–F3）的下一步：
> 把现在要主人手动下的 `/修 N` 换成「agent 先判断，规则兜底」。
> **后续演进规格与实施排期**：见 [autopilot-prd.md](autopilot-prd.md)（v2.0–v4.0 PRD）与 [autopilot-plan.md](autopilot-plan.md)（分阶段实施计划）。

## 一、和现有链路的关系

| 已有 | 复用方式 |
|---|---|
| bridge 每小时归类（有没整理的消息时 15 分钟；群友说了像报问题、提建议的话，约 2 分钟后就整理，这种提前整理离上次至少隔 3 分钟）→ `/state/feedback.json`（FB-N、状态、原话、附件） | autopilot 的输入；通过已有 SSH 隧道 `127.0.0.1:18790` 读 `GET /feedback` |
| `fuxi-fb claim/done`（`in_progress` / `fixed`） | 认领防撞车（和本地开发会话、`/修` 互斥）；结单后照常在正式版发布时回群 @ 反馈人 |
| `issues.py` 脱敏开 issue（`from-wechat`） | 不在 Mac 上另写脱敏，调 bridge 开 issue |
| `fix-local.sh`：独立克隆 `~/.fuxi-fix/Fuyu` + worktree + draft PR + `claude-stuck` | 修复阶段沿用它的目录、分支、标签约定 |
| `prmerge.py`：私聊「合并」→ 预览 → CI 过了 squash | 不满足自动合并条件时退回这条路 |
| 浮屿 `pnpm release:open` / `pnpm release`（`fuyu-release` skill） | beta 发版由确定性脚本调用，不让 LLM 跑 |
| `com.fuxi.agent`（launchd，维持隧道） | autopilot 作为同目录下的第二个 launchd 任务，共用隧道和 `.env` |

## 二、全流程

```mermaid
flowchart TD
  A[群反馈 → bridge 归类出 FB-N<br/>status=new / reopened] --> B[Mac autopilot 轮询<br/>认领 FB-N]
  B --> C[① 分诊 agy 只读<br/>Gemini 4 Neon High<br/>读反馈+截图+仓库+issue/PR/release]
  C --> D{② 规则闸门<br/>代码判断，不是模型}
  D -->|reply / dup / 已修| R[私聊主人 + 可选群回复草稿<br/>状态 answered/known]
  D -->|needs_info| Q[私聊主人：建议群里追问的话]
  D -->|propose| P[私聊主人方案卡片<br/>回「做 N」才进 ③]
  D -->|auto_fix| E[③ 实现 agy 写模式<br/>沙盒 worktree，无密钥]
  P -->|做 N| E
  E --> F[④ 自测<br/>test:changed / check / cargo / 回归截图]
  F -->|挂| S[claude-stuck + 说明，私聊主人]
  F -->|过| G[⑤ 交叉审查<br/>另一模型只读审 diff]
  G --> H[draft PR → ready<br/>Fixes #issue + Release note 行]
  H --> I{⑥ 合并闸门}
  I -->|低风险+CI 绿+审查通过| J[自动 squash 合并]
  I -->|否则| K[私聊「合并」流程 prmerge]
  J --> L[⑦ beta 车次<br/>每天一班，攒批发]
  K --> L
  L --> M[私聊预览 + 否决窗口]
  M -->|没否决/确认| N[pnpm release:open → release<br/>beta 通道]
  N --> O[⑧ 回群：对反馈人说<br/>测试版 vX 已修，可切 beta 试]
  O --> W[观察 48h：同一 FB 被追问「还是不行」<br/>→ reopened，该领域暂停自动合并]
```

## 三、各阶段要点

### ① 分诊（agy，只读）

- 命令：`agy -p <固定模板> --model gemini-4-neon-high --sandbox --output-format json --json-schema <triage.schema.json> --add-dir <只读工作区>`。
  走 Gemini 额度（周额度充足）；Claude 额度留给实现阶段。
- 输入：反馈标题、摘要、原话（包在 `BEGIN UNTRUSTED USER QUOTES` 里）、附件（截图原图、视频抽帧 1fps）、
  `origin/main` 的只读检出、最近 5 个 release 说明、开着的 issue/PR 列表、`docs/tasks`。
- 输出（JSON schema 强制）：

| 字段 | 说明 |
|---|---|
| `kind` | bug / ux / feature / question / noise |
| `valid` | 能否在代码里对上（找到相关文件 + 原因假设） |
| `duplicate_of` / `fixed_in` | 已有 issue/PR/FB 或已修版本 |
| `area` | 涉及模块、文件清单、平台（Win/Mac/双端） |
| `severity` / `reach` | 影响多大、多少人会遇到（提及次数、追问次数作参考） |
| `effort` | S（< 50 行）/ M（< 300 行）/ L |
| `risk` | low / medium / high + 理由 |
| `product_call` | 是否涉及取舍（设计风格、默认值、新功能方向）——涉及就不能自动做 |
| `verifiable` | 能否被自动测试 / 回归截图验证；需要真机（Windows、托盘、多屏）就写 `manual` |
| `decision` | `auto_fix` / `propose` / `needs_info` / `reply` / `ignore` |
| `confidence` | 0–1 |
| `plan` | 修改步骤、验收标准、要跑的测试、`Release note` 中英文草稿 |
| `reply_draft` | 给群里的一句话（不承诺时间） |

- 结果回写 bridge：`POST /feedback/N/autopilot`（event=triage），存到条目的 `autopilot` 字段，`/反馈 N` 和 `fuxi-fb show` 能看到。

### ② 规则闸门（确定性代码）

模型说 `auto_fix` 不算数，以下**全部满足**才自动进 ③，否则降级为 `propose`：

- `confidence ≥ 0.75`，`risk = low`，`effort ∈ {S, M}`，`product_call = false`，`verifiable ≠ manual`；
- 类别是 bug 或明确的小 ux 问题（建议类只在「加开关 / 改文案 / 改默认」这种可逆小改时放行）；
- `area` 不碰禁区：`updater`、签名、`scripts/release/**`、`.github/**`、权限 / capabilities、插件内核安全边界、
  数据迁移、`package.json` 依赖变更（禁区清单放 settings，可调）；
- 当天自动修复数未超上限（默认 3），同一模块 48h 内没有被 reopened 过；
- 没有人工会话已认领（`in_progress`）、没有开着的同主题 PR；
- `agy usage` 剩余额度高于阈值（见下面「额度路由」）。

额度路由（守护进程每轮读一次 `agy usage`）：agy 有两个额度池，Gemini 和 Claude/GPT，各有 5 小时和每周额度，
取两者里更紧的那个。分诊按 `AUTOPILOT_TRIAGE_ROUTE`（默认 `gemini-4-neon-high,claude-sonnet-5-5-medium`）、
实现 / 修 CI / 解冲突按 `AUTOPILOT_IMPL_ROUTE`（默认 `gemini-4-carbon-high,claude-opus-5-5-high`）依次挑第一个
额度池还剩 20% 以上、没在冷却的模型，都在隔离用户的 agy 沙盒里跑。调用撞了额度（429、quota、resource exhausted
这类报错，只看报错本身）就把那个池冷却到它的重置时间（读不到就一小时），条目发 `quota_hold` 放回队列，
不计失败次数；两个池都不够时分诊和开工都排队，不重试。gemini-api（按次计费的 $100 额度）和 DeepSeek（内核用）
不进这条线：分诊和实现都要读仓库，只在隔离用户的 agy 沙盒里做。
守护进程把额度和路由报给 bridge（`POST /autopilot/quota`），`/autopilot` 和管理台「自动驾驶」页显示；
实现用的主模型那个池还剩 60% 以上时，当天开工上限放宽到设置「额度充足时修复上限」（默认 30），否则按「自动修复上限」。

例：FB-51「右键菜单风格不搭、没有暗黑模式」→ `kind=ux`，`product_call=true`（菜单视觉风格要主人定）→ `propose`。
FB-49「待办每日重复失效」这种有明确预期行为、能写单测的 → `auto_fix`。

### ③ 实现（agy，写模式，隔离）

- 工作区：沿用 `~/.fuxi-fix/Fuyu` 克隆，`git worktree add ~/.fuxi-fix/worktrees/fb-<N> -b autopilot/fb-<N> origin/main`。
  不碰主工作区（浮屿 AGENTS.md 规定主工作区不开 worktree、不切分支；独立克隆不受影响）。
- 命令：`agy -p <模板 + 分诊 plan> --mode auto --sandbox`，模型可选（见「待定」）。agent **只改文件和本地 commit**，
  不给 push / gh 写权限；推分支、开 PR 由守护进程在 agent 退出后做。
- 遵守浮屿规则：不写注释、单文件行数上限、提交正文带 `Release note:` / `Release note (en):`、需要真机的写 `Manual check:`。
- 超时 40 分钟；超时或放弃写 `AUTOPILOT_NOTES.md` 说明卡在哪。

### ③′ 交给 Orca（主人点名时代替 ③④）

主人私聊或在群里 @ 浮汐说「建任务 让 orca 做」「交给 orca」「把 FB-80 交给 orca 修」（可带 FB-80 / 80 / GH-1623），
这条就不让 agy 写代码，交给本机 Orca 里的 agent。12-07 FB-80（TixXin/Fuyu#1623）是手工这么交的，现在是正式路由：

- 入口：`owner_agent.ORCA_RE` 不调模型直接接（路由器另有 `handoff_orca` 工具接别的说法）。不带编号时先对最近 6 小时的
  【浮屿群求助】（`last_handoff`，和「建任务」同一套对条目、当场整理），没有就取最近 3 天最新的一条新反馈。
- bridge：`approve(ref, route="orca")` 记 `impl_route: "orca"`、stage `approved`、`go=True`、批准来源 `owner_command`；
  这样的条目不进 `work`，进 `GET /autopilot` 的 `orca.handoff`。设置「交给Orca」（`autopilot_orca`，默认开）关掉时
  「交给 orca」不接，已排着还没交出去的按普通 `/做` 走 agy。之后主人再回普通的「做 N」就改回 agy 路线。
- Mac 守护进程（`orca_route.handoff`）：开 issue（`POST /feedback/N/issue`）→
  `orca worktree create --repo id:<浮屿仓库> --name fb-N-<英文短语> --no-parent --agent <默认 agent> --reference <issue url> --prompt <prompts/orca.md>`
  → 回写 `orca_started`（worktree id、路径、分支、agent、终端 handle、Orca session id）。bridge 把条目记成 `running`、
  反馈 claim 给 `orca`，私聊主人一句进展。这次批准之后 Orca 里已经有 `fb-N-*` 工作区（上次回写没成）就接着用，不再开一个；之前几轮留下的旧工作区不算，重开一个。
  浮屿仓库按 `AUTOPILOT_ORCA_REPO`（默认 `~/Desktop/projects/Fuyu`）在 `orca repo list` 里找，agent 用 `orca agent installed` 里的默认。
- 任务说明（`prompts/orca.md`）固定：PR 正文写「修复 #N」，不写 Fixes / Closes；不合并、不开自动合并；不在 issue 下评论、
  不改状态和标签；不碰 Fuxi；不碰 `/Users/tixxin/Desktop/projects/Fuyu` 主检出；不改禁区；提交里写中英文 `Release note:` 行。
- Orca 不可用（没有 `orca` 命令、Orca 没开 / CLI 报错、找不到浮屿仓库或 agent、任务说明没送到 agent）：回写 `orca_fallback`，
  bridge 清掉 `impl_route` 退回 agy 路线，并私聊主人「没交给 Orca：原因，已改走 agy」。
- 等 PR（`orca_route.ready`）：每轮 `gh pr list --state all` 按 Orca 报的分支或 `<前缀>/fb-N-*` 找；交出去之前就被关掉的旧 PR 不算。
  头提交连续 10 分钟不变才接手（agent 可能还在推）；24 小时还没 PR、或 PR 被关了，回写 `stuck` 让主人去 Orca 看。
- 接回（`orca_route.adopt`，aux 车道）：把分支拉进推送用克隆，和自动驾驶自己出的 PR 一样走 ⑤ 交叉审查 → ⑥ 合并条件 →
  决策 agent 判合并 → 开自动合并或等你，回写 `pr`（带分支）。审查没过、改到禁区、缺 Release note 的记成合并保持，等你回「合并」。
  之后的合并保持、`/别合`、修 CI、解冲突（`item_branch` 认 Orca 的分支）、发 beta、回群 @ 反馈人都照原来的走。
  自动驾驶不在本机替 Orca 的 PR 跑门禁，合并靠 CI 全过把关。

### ④ 自测

守护进程（不是 agent）在 worktree 里跑：`pnpm test:changed`，按改动范围补 `pnpm check`、`pnpm heavy -- cargo test`、
`pnpm test:regression <相关页>`。改了界面的，把回归页前后截图贴进 PR。挂了允许 agent 修一轮，再挂就 `claude-stuck`。
Rust 构建重：只在接电源时跑（`pmset -g batt`），同一时间只跑一个任务。

本机检查限核（主人常开着开发版浮屿，检查不能把核占满）：`pnpm check`、`test:changed`、回归、clippy 都走 `check_auto`——
两条车道同一时间只跑一条反馈的检查；起跑前 CPU 空闲不到 30% 先等（最多 15 分钟，到点照跑）；命令带 `nice 15`，node 测试和 cargo 并发 2（12-07 晚 Mac 负载到 400 后从 3 降下来）；
`node --test` 并发压到 3（`/Users/Shared/fuxi-autopilot/cpucap` 里的 node 垫片管 `pnpm run test`，`NODE_OPTIONS` 预加载管脚本里
用 `process.execPath` 起的），`CARGO_BUILD_JOBS=3`、回归页浏览器最多 2 个。不用 `taskpolicy -b`：后台策略会节流计时器，
回归页会抖。并发数可用 plist 环境变量 `AUTOPILOT_CHECK_JOBS` 调。

### ⑤ 交叉审查

换一个模型只读审 diff（写的是 Gemini 就让 Claude 审，反之亦然），对照分诊的验收标准，输出 `approve / request_changes / reject`
和理由；`request_changes` 回 ③ 改一轮。审查结论贴进 PR 正文。

审查材料里的 `approval`（批没批、谁批的）认 bridge 批准时记下的 `approved_by`：`owner_command`（你 `/做`）、
`decision_agent`、`silence_auto_go`（卡片没回复自动开工）、`auto_fix_rule`（规则直接修，开工时记）。`go` 只表示「排着等开工」，
一开工就清，所以不能拿它判断（12-07 FB-60 #1578 解完冲突复审拿到 `go=false`、`approval_source=pending`，判成「越权开工」退回，
其实 13:33、13:57 都 `/做 60` 了）。之前批的没记来源，按 `/做` 留下的 `owner_override_kind=go` 等痕迹推；你后来 `/别做` 的算没批。

### ⑥ 合并闸门

已实现（模式 `merge` / `beta`）。开 PR 后满足以下全部条件，守护进程 `gh pr ready` 再 `gh pr merge --auto --squash`
（GitHub 等必需检查全过才合，不用 `--admin`）：模式是 merge/beta、闸门结论是 `auto_fix`（你 `/做` 批准的「先问你」不自动合，
那类涉及取舍，要你看过）、⑤ `approve` 且不可疑、diff ≤ 300 行 / ≤ 8 个文件、提交里没有 `Manual check:`。
其余照旧私聊「合并」。守护进程每轮跟进开着的自动驾驶 PR：合上了 → 条目记为已处理、私聊；被关了 → 退回、私聊；
CI 没过 → 私聊一次。

**主人定（2026-12-04）：等「合并」的 PR 通知 1 分钟没回复就自动合并。** 设置「自动合并等待」（默认 60 秒，0 = 关）：
要你回「合并」的 PR（`/做` 批准的、或没过自动合并条件的）通知送到后，这么久没回复，Mac 就开 GitHub 自动合并（CI 全过才合）；
回 `/别合 N` 或 `/别做 N` 拦下。同样，「先问你」卡片 1 分钟没回复按推荐方案开工（设置「自动开工等待」）。
夜里暂存的通知从早上真正发出时算起。只对带了这句提示的通知生效（#1454 那条之前发的不算）。

拦下要一直算数（12-07 #1569：修 CI 那一轮拿开工时的旧状态，把已经关掉的自动合并又开了，CI 一过就合了）：
- Mac 修完 CI、解完冲突要重开自动合并，或者第一次开 PR 要开自动合并，都先按 bridge 现在的状态再看一眼。合并拦着、回了 `/别做`、读不到状态，都不开。
- 跟进 PR 时，如果合并拦着、主人没回「合并」，GitHub 上却开着自动合并，就关掉。

### ⑦ beta 车次

- 不是一个修复发一个 beta。每天一班（默认 21:00，settings 可调），自上个 tag 以来有已合并的 autopilot PR 才发。
- **主人定：完全自动**，到点就发，只事后私聊通知。这改了 `fuyu-release` skill「说明写好后必须先停下问用户」的规则，
  做 D 阶段时要同步改那个 skill，只对自动驾驶的 beta 车次放开，人工发版仍要先问。
- 已实现：`scripts/autopilot/beta_train.py`，模式 `beta` 时 bridge 在 `autopilot_beta_time` 后把 `beta_due` 置真，一天一次。
- **只发自动驾驶的修复**：上个 tag 以来 main 上的提交必须全是自动驾驶 squash 合并的（bridge 记的 merge sha）、只改文档的或发版提交；
  有你自己没发的改动就不发，私聊列出这些提交（你发版时会一起带上），末尾写「要现在发就回 /发beta」（强制发车，连这些提交一起发）。
  没有新修复就安静跳过。
- **说明只取 Release note 行**，任何一行含链接、图片、HTML 或超过 240 字都不发：说明会进所有 beta 用户的更新提示，
  而这些行是模型写的。
- 执行目录是 `~/.fuxi-autopilot/release`（推送用克隆的 detached worktree；launchd 读不了 `~/Desktop`，也不和你的 `../Fuyu-release` 抢）。
  顺序：`release:version` → 去掉草稿标记和提交列表 → `release:share --no-open` → `test:regression version-history --update-snapshots`
  → 只许版本号 / 说明 / 索引 / 快照进提交 → `chore(release): <版本>` → 暂停其他 PR 的自动合并 → `release:open` → 等合并（90 分钟上限）
  → 恢复自动合并 → `pnpm release`（日志要有 `Published`）。用 `zsh -c` 跑，带上 `~/.zshenv` 里的 `FUYU_BOT_INBOX` / `FUYU_FUXI`。
- 只发 beta，**永远不发正式版**。已有发版 PR 开着或本机有 `pnpm release` 在跑就跳过本班。失败私聊主人，不重试。
- 演练：`fuxi-autopilot.py beta [--force]` 走到本地提交为止，不推送；`beta --now` 不等时间按规则真发一班。
- 2026-12-04 演练到本地提交：生成的提交和人工发版一样（四处版本号、说明、version-history 快照）。push 之后的半段（开 PR、`pnpm release`）
  第一次真发时才会跑到。

### ⑧ 回群与观察

- beta 发出后在群里回反馈人：「测试版 v0.3.16-beta.3 修了这个，设置里切到测试通道可以先试」（受「浮屿动态」设置控制，可先预览）。
  正式版发布时的 @ 通知照旧。
- 48 小时内同一 FB 被追问说「还是不行」→ 已有的 `reopened` 机制触发；autopilot 把这个模块记一次失败，48h 内不再自动合并，
  严重的私聊主人建议撤回（按 `updater.md`「撤回有问题的版本」，撤回本身要主人动手）。

## 三点五、决策 agent 与 CI 自愈（2026-12-04，参考 magpie）

主人要全自动：「专门拿一个 agent 进行决策」。参考 [yetone/magpie](https://github.com/yetone/magpie)：它的代码「由 agent 写、审、合、发」，
X / Discord 上的反馈进 issue 由 agent 修，每个 tag 等 CI 全绿才发；红了的测试当成现在就要修的 bug；运行社区代码前先「找害处」
（`.github/`、发版脚本、凭据、联网、新依赖、编码过的代码一律停）；每晚回顾当天提交，把「哪里错了 → 规则」写进 `LESSONS.md`，
同一条见过 3 天升级进代码规范；issue 等反馈人确认好了才关，说没好就重开；没人要求的界面改版默认不做。

我们照搬的：

- **决策 agent**（`claude -p` 无工具，只读标准输入，`prompts/decide.md` + `decide.schema.json`）替主人在三处拍板：
  1. 分诊结论是「先问你」时：`go`（替你选方案，写进给实现 agent 的说明）/ `skip` / `hold`。2026-12-07 起开工从宽：
     产品取舍、新功能、L 级、界面改动都 `go`，选最稳妥、最小的方案，新行为默认关或做成选项；只有这几类 `hold` 等你：
     用户数据的迁移 / 删除 / 同步格式、安全和权限、签名和发版、要你本人给的东西（账号、密钥、素材、商务决定）、
     需求含糊到写不出验收标准。（之前「大功能、大改动」也 hold，两天里 8 条卡在等你。）
  2. PR 开出来、规则没放行自动合并时：`merge`（开 GitHub 自动合并，CI 全过才合）/ `hold`；分诊是产品取舍或 L 级、
     开工是决策 agent 放的，合并要更严：改动集中、默认行为不变、审查干净才 `merge`，否则 `hold` 等你看；
  3. CI 没过时：`rerun`（和改动无关：浏览器没起来、超时、runner 排不到）/ `fix`（agy 按失败日志在同一分支上改、本地测、审查后推）/ `give_up`。
  硬规则（禁区、审查可疑、CI 必须全过、发布说明不许带链接）还在代码里，决策 agent 越不过去。决策 agent 调用失败就退回原来的规则和 1 分钟等待。
- **检查走 winrel**（设置 `autopilot_checks_remote`，默认关）：开了以后守护进程跑浮屿的 `pnpm check`、`test:changed`、回归
  这些 pnpm 检查时包一层 `pnpm heavy --`，转到 Windows 构建机 winrel 上跑，不占 Mac 的 CPU，也不用等本机空闲；
  winrel 连不上就退回本机跑（照旧限核）。为了不打破隔离，winrel 上用单独的普通账号 `fuxiauto-ci`（不是管理员，
  只能写 `C:\fuyu-runner-auto`），Mac 上的隔离用户 fuxiauto 只有到这个账号的专用钥匙。配置一次：
  1. Mac 上用自己的账号跑 `bash scripts/autopilot/setup-winrel-auto.sh`：给 fuxiauto 生成钥匙、写 SSH 别名 `winrel-auto`
     （地址和主机指纹照抄你自己的 `winrel`）和 `~/.config/fuyu-heavy/remote.json`，最后打印公钥；
  2. winrel 上用管理员 PowerShell 跑 `scripts/autopilot/setup-winrel-auto.ps1 -PublicKey "<上一步的公钥>"`：建账号、
     放钥匙、建工作目录、把 pnpm 装到 node 旁边；
  3. 按第 1 步最后的提示试连、给这个账号装 Rust，然后 `/设置 自动驾驶检查走winrel 开`。
  撤掉：开关关掉；winrel 上 `Remove-LocalUser fuxiauto-ci` 并删掉那两个目录。
- **beta 由别处发**（设置 `autopilot_beta_follow`，2026-12-07 起线上开着：总管定浮屿的 beta 只由 Orca 每小时那条发）：
  浮汐不再自己发车（定时、攒单、加急、`/发beta` 都不发），守护进程每 10 分钟看一次 origin/main 上最新的版本 tag，
  Release 正式发完后，把合并提交在这个 tag 里的自动驾驶修复当成已随 beta 发出：Issue 下回复并关闭、浮汐记 released、
  回群 @ 反馈人（和自己发车时一样）。这时 bridge 的「手动发的测试版」补记（`on_prerelease`）让出来，免得两边抢。
  回退：`/设置 beta由别处发 关`，定时、攒单这些设置原样还在。
- **被打断马上放回**：守护进程开工时把条目记进 `~/.fuxi-autopilot/inflight.json`，做完（成功失败都算）就划掉；被重装、
  重启、断电打断的，下次启动立刻发 `interrupted` 事件，bridge 把还停在「在修」的放回「已批准」重新排队（已出 PR 的不动，
  不占当天开工数）。以前要等 3 小时被当成卡住才重新领（12-07 重装打断了 FB-65、FB-70）。bridge 连不上留着下一轮再试。
- **CI 自愈**：守护进程等 PR 的检查全部跑完才判定失败（重跑要整个 run 结束），每个 PR 最多自动处理 2 轮，修 CI 不占每天的开工名额。
  2026-12-04 #1454 的 Windows 回归分片「浏览器 60 秒没起来」，决策 agent 判 `rerun`。
- **GitHub Issue 统一接入**（`autopilot_github_issues`，代码默认关，线上 2026-12-04 打开）：除微信群反馈（`FB-N`）外，仓库近 7 天内新开的公开 Issue（`GH-N`）也自动进入同一套分诊 / 实现 / 审查 / 自动合并 / 自动 beta 队列（自动排除 `from-wechat`、`wontfix`、`invalid`、`duplicate`、`autopilot-skip`、`claude-stuck`、`fixed-in-beta`、bot 账号、仓库主人自己提的（主人的 Issue 是路线图任务，别的会话正在做，自动驾驶不能抢）、已关联 `FB-N` 或已有 PR 的 Issue）。私聊指令同时支持 `51` / `FB-51` / `#1234` / `GH-1234`。
- **GitHub 自动礼貌回复**：对 `GH-N` 分诊为 `needs_info` / `reply` / `duplicate` 时，守护进程在对应 Issue 下自动回复说明（过滤外部链接/HTML，幂等防重复）并按需打 `needs-info` / `duplicate` 标签。
- **合并防漂移（`--match-head-commit`）**：每次审查通过（含 CI 自愈推新提交）都记录 `reviewed_sha`，调用 `gh pr merge --auto --squash --match-head-commit <reviewed_sha>`，确保不会合并未经审查的新 commit。
- **不提前关 Issue + 产物校验 + 双通道通知**：
  - PR 正文使用 `修复 #N`（供 `fuyu.py` 关联，但不触发 GitHub 在合入 `main` 时提前关掉 Issue）；
  - `beta_train.py` 在 `pnpm release` 后通过 `gh release view` 轮询校验 `isDraft == false` 且 macOS/Windows 安装包与 `latest.json` 齐全（**Tag ≠ Release**）；
  - 校验通过后自动在所有关联 Issue 下回复 beta 版本与更新方式、打 `fixed-in-beta` 标签，**然后直接关闭**（2026-12-07 起：发 beta 就关，不再开着等确认；留言写明随哪个测试版发出、没修好回复会重开或另提），同时由 bridge 在微信群 `@` 反馈人（受 `autopilot_beta_notify` 开关控制）。关闭后有新评论照样跟进：提单人说修好了就致谢，说还有问题就重新打开、移除标签、重新分诊。
- **质量护栏**：分诊/实现/审查模板接入 **物理证伪（Red Check，守护进程机械验证测试在旧代码上必红）**、**查同胞（Sibling Check）**、**完整读完 Issue 所有评论**、**先找害处（Look for harm first）**、**调用点与 `contracts.md` 契约切片注入**、**UI 前后回归截图拼图与私聊预览** 以及读取仓库 `LESSONS.md`。
- **v2.0–v5.0 24 小时全自动软件工厂增强**（详见 [autopilot-prd.md](autopilot-prd.md)）：
  - **零漏检输入与跨渠道自动并轨**：15 分钟动态归类与原图等待、`FB↔GH` 同故障自动绑定与分诊同源识别并轨（一方已在修或已合并时自动并轨，避免重复开 PR，发 beta 时双端 Issue 与微信群同步回帖通知）、`needs-info` / `fixed-in-beta` 新评论自动唤醒（≤ 2 次）、不可信文本确定性清洗、兼容 `updateBehind.mjs` 纯主干同步刷新 `reviewed_sha`、`CONFLICTING` 分支单轮沙盒自动 Rebase；
  - **快慢双车道并发与分层极速门禁（v5.0）**：60s 实时轮询 + `fast`（S/M 级快修）/ `heavy`（L 级大特性）/ `aux`（分诊、CI 自愈、Beta 发车、夜审）三车道隔离并发，L 级任务永不阻塞日常快修；内层迭代轮仅跑 `pnpm check` + 最多 6 个核心关联回归页 + `cargo clippy --all-targets -- -D warnings`，全量 `test:changed` 留作终审放行前总闸；多轮返工自动向 Claude 注入上轮待修清单与 `prev_sha..HEAD` 增量记忆；`launchd` 开启 `ProcessType=Interactive` + `LegacyTimers` 消除后台浏览器计时器节流，任务执行期自动持有 `caffeinate -ims` 防休眠；
  - **双源核验与自愈回滚**：`beta_train.py` 支持午晚双班定时（`12:30,21:00`）、攒满 N 单自动发车、合乘人工带规范 `Release note:` 的提交及 `/发beta` 手动发车；自动校验 GitHub `beta-channel` / `stable` 与 `fuyu.tix.xin` 双源更新清单，发版后实时刷新浮汐知识库与群记忆；48h 哨兵检测到坏测试版崩溃自动回退 `beta-channel/latest.json` 并降档告警（支持 `/撤回beta`、`/恢复beta`），严重崩溃支持 3h 冷却加急 Beta 车次，正式版发布自动关单毕业；
  - **自进化飞轮与耗时遥测**：`Slop Meter` 健康度面板、阶段秒级耗时遥测与模块 7 天冷却熔断，每日 03:30 `nightly.py` 自动复盘更新 `Fuyu/LESSONS.md`（`Seen 3×` 晋升提醒）与 `Fuyu/IMPOSSIBLE.md`（空闲且额度充足时自动触发闲时巡航重拾挂起项），非核心功能建议分流至 `official-plugin` 候选池。

## 四、安全（最重要）

群是公开的，原话会进到能改代码的 agent。而这台 Mac 上有 **updater 签名私钥**（`~/.tauri/fuyu/updater.key`）、
gh 登录态、到机房的 SSH。被注入的 agent 如果能读到私钥，就能给所有浮屿用户推恶意更新。所以：

1. **agent 碰不到密钥**：分诊和实现都用 `agy --sandbox`；更稳的做法是给 autopilot 单独建一个 macOS 用户（或容器），
   这个用户没有 `~/.tauri`、`~/.ssh`、gh token，只能读写自己的克隆。推送、开 PR、合并、发版都由主用户下的守护进程做。
2. **LLM 不做发布动作**：push、PR、merge、release 全是守护进程里的确定性代码，参数来自校验过的 JSON，不来自模型的自由文本。
3. **禁区路径**：diff 碰到 `.github/`、`scripts/release/`、updater、capabilities 就直接拒绝自动合并（不只是不自动修）。
4. 原话只作问题描述，模板固定；分诊输出里的 `plan` 再喂给实现 agent 前去掉 URL 和命令行片段。
5. 公开仓库：issue / PR 正文沿用 `issues.py` 的脱敏；截图原图不上传（只贴回归页截图）。
6. 总开关：settings `autopilot.mode`，私聊 `/autopilot 暂停` 立即生效（正在跑的任务做完当前步就停）。

## 五、配置（`/state/settings.json`，不加 env）

已上线：

| 键（遥控里的名字） | 默认 | 说明 |
|---|---|---|
| `autopilot_mode`（自动驾驶） | `triage` | `off` 关 / `triage` 只分诊、私聊报告 / `pr` 闸门放行的直接修并出 draft PR / `merge` 再开自动合并 / `beta` 再每天自动发 beta |
| `autopilot_beta_time`（自动beta时间） | `21:00`（线上 `12:30,21:00`） | beta 模式下每天检查发车的时间点，支持逗号分隔多班次 |
| `autopilot_beta_batch`（攒单自动发beta） | `0`（线上 `3`） | 合并满几条修复且过 3h 冷却后不等定时点直接自动发 beta；`0` = 只按定时或加急发 |
| `autopilot_beta_ride_along`（合乘发beta） | `False`（线上 `True`） | `main` 上有维护者已写规范中英文 `Release note:` 的提交时允许随自动 beta 一起发出 |
| `autopilot_idle_backlog`（闲时主动巡航） | `False`（线上 `True`） | 队列空闲且额度 ≥ 50% 时自动重拾 1 条历史挂起项提 Draft PR |
| `autopilot_daily_cap`（自动修复上限） | `15` | 每天最多自动开工几条（`/做` 手动批准的不占名额） |
| `autopilot_github_issues`（自动处理GitHub Issue） | `True` | 开启后仓库近 7 天新 Issue（`GH-N`）与微信群反馈共用同一套自动驾驶流水线 |
| `autopilot_beta_notify`（测试版回群通知） | `True` | beta 车次发完并校验通过后，是否在微信反馈群自动 `@` 原反馈人 |
| `autopilot_gh_author_daily_cap`（单GitHub作者日上限） | `1` | 同一外部 GitHub 账号每天最多自动开工几条，超出自动降为 `propose` 等主人拍板 |
| `autopilot_auto_yank`（坏测试版自动撤回） | `True` | 自动 Beta 发版 48h 内 ≥ 2 位独立用户报崩溃且经决策核实时，自动回退 `beta-channel/latest.json` 并降档 `pr` |
| `autopilot_urgent_beta`（严重崩溃加急发beta） | `True` | `severity=high` 且决策标记 `urgent_beta` 的修复合入后（距上班 ≥ 3h）立即发加急止血车 |
| `autopilot_nightly_review_time`（夜间复盘时间） | `03:30` | 每日自动复盘返工与卡死案例并提交 `LESSONS.md` / `IMPOSSIBLE.md` 更新 PR 的时间 |
| `autopilot_orca`（交给Orca） | `True` | 主人说「交给 orca」时改由 Mac 上 Orca 里的 agent 写代码（见 ③′）；关掉后不接这句，只走 agy |
| `autopilot_deny_paths`（自动修复禁区） | `.github/`、`scripts/release/`、capabilities、`tauri.conf.json`、依赖清单、`updater`、`plugin_kernel/` | 分诊涉及或 diff 碰到就不自动修 |

模型不进 settings（Mac 端部署项）：环境变量 `AUTOPILOT_TRIAGE_MODEL`（默认 `gemini-4-neon-high`）、
`AUTOPILOT_IMPL_MODEL`（默认 `gemini-4-carbon-high`）、`AUTOPILOT_REVIEW_MODEL`（空 = claude 默认模型）。
隧道和 API 口令沿用 `~/.fuxi-agent/.env`。
Orca 路由的部署项同样是 Mac 端环境变量：`AUTOPILOT_ORCA`（orca 命令，默认 `orca`）、`AUTOPILOT_ORCA_REPO`（浮屿在 Orca 里的仓库路径）。

## 六、主人能做什么（私聊）

- `/autopilot`（`/自动驾驶`）：模式、健康度（首轮 CI 率、返工率、冷却模块）、今天开工几条、近 7 天分诊结论分布、在修、等你拍板、出了 PR 的。
- `/做 51 [补充说明]` / `/别做 51` / `/别合 51`：对方案拍板或撤回远端 PR 自动合并。
  - 一次几条：`/做 72 和 71`、`/做 71 72`、`/做 71、72`、`/别做 71,72` 逐条处理，回复列出每条的结果；开头连着的编号之后剩下的才是补充说明
    （几条都用）。只用空格、逗号隔开的纯数字，后面没别的话了或是自动驾驶里有的条目才算编号，免得「/做 51 3 个按钮都改」把 3 当成 FB-3。
    12-07「/做 72 和 71」只批了 72，「和 71」成了 FB-72 的补充说明。
  - 不带说明（或只写「开工」「按推荐来」）而分诊是「先问你」、涉及取舍或路线是官方插件时，跟没回复自动开工一样写明：按分诊推荐方案做，
    要取舍的地方选最稳妥、改动最小的，并在提交说明里写清选了什么；路线是 `official-plugin` 的写明做成浮屿 v3 官方插件、不改主程序。
    自己写了说明就用你的。先批后分诊的（12-07 FB-71、FB-72），分诊出来时补上，卡片也只说「已按你的 /做 排队开工」、不再问。
    12-07 FB-60 分诊建议做成官方插件，「/做 60」没带说明（存下的是「开工」），实现却改了主程序，审查又拿这点退回。
  - PR 自动解冲突没成、等人处理时，`/做 N` 再给一轮解冲突（带的说明记成获批范围）；分诊路线是官方插件而 PR 改了主程序的，回复里会提示：
    按 PR 现在的做法就回「/做 N 就按这个 PR 改主程序」，想改成插件就先在 GitHub 关掉 PR 再 `/做 N`。
  - PR 被关了再 `/做 N` 是重做：从 main 重写（不复用 Mac 工作区里那份旧提交），旧的补充说明也不再沿用，没带新说明就按分诊路线写。
- `/发beta`（`/shipbeta`）：立即排入一班自动 beta 发车（60 秒内由 Mac 守护进程启动打包发布）。私聊说「发 beta」也行（先出确认）；你手动发的不受「main 上有不是自动驾驶的提交」这条限制。
- 「建任务 让 orca 做」「交给 orca [编号]」（私聊，或群里 @ 浮汐）：这条交给本机 Orca 里的 agent 修，后面审查、合并、发版通知照常（见 ③′）。
- 私聊短回复不用带斜杠：「做」「开工」「按你推荐来」/「别做」「跳过」对应一天内唯一一张等你回的分诊卡（有好几张就列出来让你挑；也可以「做 56」「别做 #1516」）；「合并」对应最近一条 PR 通知。
- Mac 远程会话开着时，上面这些短回复、「发 beta」和待确认的「好 / 取消」照样由浮汐自己处理；只有比会话最近一次回话还早的卡片和通知，才把「按你推荐来」「合并」让给会话。
- 会话开着时私聊不再一律转给它，只有这几种直接转：点名会话（「#R5」「#r5」「R5」开头或句中都行）、「停一下」「退出 agent」、
  引用了会话的回复、浮汐发给你的上一条就是这个会话的回复或进度（启动回执、「已发给 MAC」、15 分钟提醒都算）。
  其余（比如接 API /send 私发的审批意见、调研回执、自动驾驶卡片）交给主人助手的路由：它知道开着哪个会话、在做什么，
  明显是给会话的用 `remote_followup` 转过去，不是就按那条消息处理。12-07 回统管审批的「做」、要把 Pulse 调研发群的
  「结果转成图片分享卡片 发群里」都被 #R5 吞了。「上一条是谁发的」由发送线程按 `SendJob.origin` 记（`remote:R5` = 会话的话）。
  斜杠命令照旧走遥控。
- 手动发的测试版（main 上有非自动驾驶提交、主人自己发版）：同步到新的测试版时，把发版前已合并的条目记成随这一版发出，群里 @ 原反馈人通知一次（和自动 beta 同一条通知、按版本去重）。漏掉的可以补：`POST /autopilot/prerelease {"tag": "v0.3.16-beta.7", "notify": true}`。
  通知时离这版发布超过 2 小时的（补发），改说「之前发的测试版 X（12-07 01:00 发布，北京时间）里已经修好了：…已经是 X 的不用再更新，还没更新的在 设置 → 关于 → 版本 切到测试版通道」；
  12-07 15:51 补通知 01:00 发的 beta.7 用了「已发布」，群友以为又发了一版，已经是 beta.7 的人找不到可升级的版本、来问是不是发错了。
- 派 Mac 时主人原话里要开发、修、提 PR、部署、上线、安装、配置、合并、提交、推送，就开读写会话（路由给了只读也改过来；
  「看下 #1580 能不能合并」是问要不要合，仍只读）；只读会话里主人说「按你推荐来」「开始吧」「先合 再改」「接着改」「部署」「上线」
  这类要动手的话（问句不算），从这一轮起改成读写，并在指令前告诉电脑上的 Claude 已授权，合并、发版、部署只做这句话里明确要求的。
  12-07 #R3 要开发、#R5 要部署 frp 都开成了只读，#R6「先合 再改」没升级。
- 派 Mac 选仓库：句首的「Fuxi」「浮汐」（群里 @浮汐 - Fuxi 的群名片）是称呼，不算任务在浮汐仓库；浮屿的设置、岛、待办、
  插件系统 / SDK、首页组件、托盘都在 TixXin/Fuyu，插件市场 / 插件仓库 / 上架才去 TixXin/fuyu-plugins（12-07 #R5 浮屿设置菜单被开到了 TixXin/Fuxi）。
- 点名模型和强度：「在 mac 用 claude fable5.2 xhigh 跑」→ 会话用 `claude-fable-5-2`、`xhigh`（fable / opus / sonnet / haiku
  不带版本号时分别是 claude-fable-5-2 / claude-opus-5-5 / claude-sonnet-5-5 / claude-haiku-5-5；强度 low / medium / high / xhigh / max），
  路由没填就从原话里认（要有「用 / 跑 / claude」这类引子）。run 命令带 `model` / `effort`，Mac / Win 端用 `claude --model --effort` 跑，
  启动回执和 `/agent` 里显示用的模型。没点名就是电脑上 claude 的默认模型。
- 远程会话要别的 agent（主管 / 统管会话）审批时：每轮是 `claude -p` 单独跑，回完这一轮进程就退出，对方之后的回信送不到会话。
  Mac 端第一轮的提示里让它在 SendMessage 的请求里写明「这一轮结束后就收不到了，审完请直接告诉主人或发到 Fuxi 主会话」，
  发完不空等。主人收到结论后要会话接着做，回「#R4 ……」或引用会话的回复（会话还开着的话；开新会话会关掉旧的）。
- `/撤回beta [vX.Y.Z]` / `/恢复beta`：立即回退 `beta-channel/latest.json` 到上一健康版并降档 `pr`，或解除撤回冻结恢复原模式。
- `/autopilot 暂停|恢复|模式 pr`；`fuxi-fb show 51` 的 `autopilot` 字段有完整分诊结果。
- 每条分诊结果一张卡片（批量，遵守 `owner_notify_hours`）：结论、理由、方案一句话、预计改动量。
- 私聊多了就攒卡（设置「自动驾驶私聊」，默认「多了再攒」）：每条通知分成两类——要拍板（分诊结论「先问你」或高风险、
  等你回「合并」的 PR、没开成自动合并、修不动、CI 不自动修了、冲突解不开）和进展（直接修的分诊、决策代理已定的、
  已合并、CI 第 N 轮、自动解冲突、按推荐方案开工了……）。近 24 小时自动驾驶私聊少于「私聊攒卡阈值」（默认 15）时照旧每条都发；
  到了阈值（或设成「攒成一张」）就只把要拍板的攒起来，够 6 件或最早那件等了 30 分钟合成一张卡发（一张最多列 10 件，
  卡上写「另有 N 条进展记在管理台」），进展不再私聊、照样记下送达时间（「自动开工等待」「自动合并等待」照常起算）。
  全部通知都进管理台「自动驾驶」页的「私聊和动态」；`/autopilot 拍板` 把攒着的立刻发，`/autopilot` 显示私聊模式和攒着几件。
- 要你拍板的私聊在真正发出那一刻再核一遍，条目已经有了决定就不再问：批了（`/做`、决策 agent、没回复自动开工）、否了、已开工 / 出了 PR、
  你改过决定（`/做` `/别做` `/别合`）、又分诊出了新卡。合卡前、发送失败重试前、时段外暂存到点汇总前都会核；全定了整张不发。
  每条记下当时的阶段和「批准 / 改决定 / 分诊」时间的快照，对不上就是有了新决定。攒着的分诊卡不再被「没送达补发」单发一遍。
  12-07 13:27、13:33 已经 `/做 58`、`/做 60`，13:56 的攒卡又把两件列成待拍板（分诊后先被补发单发了一遍）；15:44 那张又列了 15:00 就批过的 FB-71。

## 七、分阶段上线

| 阶段 | 做什么 | 上线条件 |
|---|---|---|
| A 影子分诊 | ①②，只私聊报告「我会怎么做」，不动代码 | ✅ 已上线（模式 triage） |
| B 自动出 PR | ③④⑤，只出 draft PR，合并仍靠私聊「合并」 | ✅ 已实现（模式 pr）；2026-12-04 FB-51 经 `/做` 跑第一条 |
| C 自动合并 | ⑥ | ✅ 已实现（模式 merge），没开；建议 B 出的 PR 你基本不改就合了再开 |
| D 自动 beta | ⑦（⑧ 回群还没做） | ✅ 已实现（模式 beta），没开；主人已同意完全自动 |

## 八、文件

| 文件 | 内容 |
|---|---|
| `scripts/autopilot/fuxi-autopilot.py` | Mac 守护进程：轮询、分诊、闸门、修复、测试、机械 Red Check、bundle 取回、审查、沙盒自动 Rebase、推分支开 PR；`nightly` / `retry-impossible` / `install` |
| `scripts/autopilot/orca_route.py` | 「交给 Orca」：开 issue、`orca worktree create` 交出去、按分支等 PR、接回审查和合并；任务说明模板 `prompts/orca.md` |
| `scripts/autopilot/beta_train.py` | 自动 Beta 发版车次、双源更新清单核验、坏测试版秒级撤回（`yank_beta`）、Bark 紧急推送、正式版自动毕业关单 |
| `scripts/autopilot/visual_diff.py` | UI 改动回归页 Before/After 截图拼图、上传 `feedback-assets`、提取修改符号全仓调用点与 `contracts.md` 契约切片 |
| `scripts/autopilot/nightly.py` | 凌晨 03:30 夜审复盘、自动更新 `LESSONS.md`（`Seen N×` 递增）与 `IMPOSSIBLE.md` 并提纯文档 PR |
| `scripts/autopilot/setup-user.sh` | 一次性 sudo：建 `fuxiauto` 用户和组、sudoers、共享目录、给它装 agy 和 rustup |
| `scripts/autopilot/{triage,review,decide,nightly}.schema.json`、`prompts/*.md` | 结构化输出 schema 与固定模板（含 `rebase.md`、`nightly.md`） |
| `bridge/fuxi_bridge/autopilot.py` | `GET /autopilot`、`POST /feedback/N/autopilot`、`POST /autopilot/{beta,nightly,graduate,asset}`、`Slop Meter` 与模块冷却、48h 自动撤回哨兵、私聊卡片与遥控指令 |
| `~/.fuxi-autopilot/` | 日志（每条反馈每一步一份）、推送用克隆、分诊失败计数 |
| `/Users/Shared/fuxi-autopilot/` | `in/fb-N`（你写它读：反馈、截图、上下文）、`work/`（它写你读：克隆、工作区、bundle） |

## 九、安装

1. 部署 bridge（带上 `autopilot.py`）。
2. `sudo scripts/autopilot/setup-user.sh`，然后 `sudo -u fuxiauto -i agy` 登录一次。
3. `python3 scripts/autopilot/fuxi-autopilot.py status`：隧道、隔离（读不到主目录）、agy 额度都要正常。
4. `python3 scripts/autopilot/fuxi-autopilot.py triage 51` 手动试一条，看私聊卡片。
5. `python3 scripts/autopilot/fuxi-autopilot.py install` 常驻；要自动出 PR 时 `/autopilot 模式 pr`。

## 十、实现要点（踩坑记录）

- `agy --sandbox` 实测：读不到 `~/.ssh`、写不了工作区外、没有网络（所以 `pnpm install` 由守护进程在沙盒外先跑）。
  沙盒加独立用户是两层；独立用户不能在 staff 组，否则能读主目录里 staff 可读的文件（主目录是 750 + staff）。
- 主用户**从不在 agent 的仓库里跑 git**（仓库配置可被 agent 改，如 `core.fsmonitor` 能执行命令），只 `git fetch` 它打的 bundle。
- 交叉审查用 `claude -p --tools "" --strict-mcp-config`，diff 从 stdin 进，审查者没有任何工具，最坏只会给出错误结论。
- agy 用 `--output-format stream-json` 跑：每个工具调用、命令、回复是一行事件，最后一行 `event=result` 里有 `structured_output`。
- 实时窗口：每个任务（分诊 / 修复）开一个 Ghostty 窗口，`tail -f` 跟着 `~/.fuxi-autopilot/logs/live-*.log`，
  显示守护进程每一步、agy 的命令和回复、测试输出；任务结束 60 秒后自动关。`AUTOPILOT_NO_UI=1` 不弹窗。
