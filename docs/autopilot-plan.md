# 浮汐 × 浮屿全自动研发与发版体系分阶段实施计划（Autopilot Plan）

> **配套需求文档**：[autopilot-prd.md](autopilot-prd.md) · **现行架构说明**：[feedback-autopilot.md](feedback-autopilot.md)
> **制定日期**：2026-12-04（`Phase 1 v2.0`、`Phase 2 v3.0`、`Phase 3 v4.0` 已全部实现并上线）
> **执行原则**：验证基建先于放量（*Only add zeros as fast as your checks can keep up*）；不碰 `kernel/src/` 上游源码；`TixXin/Fuyu` 改动严守「零注释、单文件行数上限、文档死链检查」。

---

## 一、三阶段里程碑与准入晋升门禁

```mermaid
flowchart LR
  P1["Phase 1 · v2.0 零漏检基石版<br/>工期：1～2 天（立即实施）<br/>6 个工作包 WP2.1–WP2.6"] -->|跑稳 3～5 天<br/>首轮 CI 绿灯率 ≥ 90%<br/>0 次合并/发版卡死| P2["Phase 2 · v3.0 视觉证据与高吞吐版<br/>工期：2～3 天<br/>4 个工作包 WP3.1–WP3.4"]
  P2 -->|跑稳 1 周<br/>冲突人工介入降 80%<br/>双源清单核验零误差| P3["Phase 3 · v4.0 L4 自愈与自进化版<br/>工期：2～3 天<br/>4 个工作包 WP4.1–WP4.4"]
```

| 阶段 | 核心交付物 | 涉及仓库与目录 | 晋升下一阶段门禁条件 |
|---|---|---|---|
| **Phase 1（`v2.0`）** | 原图等待与 15m 归类、跨源去重、GitHub 评论唤醒、输入预清洗与作者限流、本地全套 `pnpm check` + 机械 `Red Check`、兼容 `updateBehind.mjs` SHA 刷新、显式 Squash `Release note:`、初始化 `Fuyu/{LESSONS,IMPOSSIBLE}.md` | `Fuxi/bridge/fuxi_bridge/`<br/>`Fuxi/scripts/autopilot/`<br/>`Fuyu/{LESSONS,IMPOSSIBLE}.md` | 连续 5 单以上真实 `FB-N` / `GH-N` 全链路跑通；PR 首轮 CI 通过率 ≥ 90%；晚 21:00 `beta_train` 零漏 `Release note` |
| **Phase 2（`v3.0`）** | UI 改动回归页 Before/After 截图拼图与私聊推送、调用链+`contracts.md` 注入审查、`CONFLICTING` 分支单轮自动 Rebase、双源（GitHub + `fuyu.tix.xin`）清单校验、发版后实时刷新浮汐客服记忆 | `Fuxi/scripts/autopilot/`<br/>`Fuxi/bridge/fuxi_bridge/` | UI 类 PR 自动附对比图且上传 `feedback-assets` 成功；人为构造分支冲突可自动解开合入；发版后群内即刻问答零幻觉 |
| **Phase 3（`v4.0`）** | `Slop Meter` 指标面板 + 模块 7 天冷却熔断、48h 哨兵全自动撤回 `beta-channel`（含 `/撤回beta`）、`critical` 加急 Beta 车次、正式版自动毕业关单、凌晨 03:30 夜审沉淀 `LESSONS.md` + `IMPOSSIBLE.md` 一键重跑、v3 插件池分流 | `Fuxi/bridge/fuxi_bridge/`<br/>`Fuxi/scripts/autopilot/`<br/>`Fuyu/LESSONS.md` & `IMPOSSIBLE.md` | 演练模式下模拟多人报闪退可在 3 分钟内自动回退 `beta-channel/latest.json` 并降档告警；夜审自动提纯文档 PR 通过 `pnpm check` |

---

## 二、Phase 1：`v2.0 零漏检基石版` 详细实施拆解（第一优先级）

### WP2.1 微信原图就绪等待与动态归类提速（解决 P1）

- **改动文件**：
  - `bridge/fuxi_bridge/feedback.py`
  - `bridge/fuxi_bridge/groupwork.py`
  - `bridge/fuxi_bridge/autopilot.py`
- **具体实现点**：
  1. **动态归类冷却**：在 `feedback.py` 中新增 `ACTIVE_CLASSIFY_EVERY = 900`（15 分钟）。当 `inbox.jsonl` 中存在 `ts > classified_until` 的未整理用户消息时，定时循环采用 15 分钟间隔触发 `classify()`；无新消息时维持 `CLASSIFY_EVERY = 3600`。
  2. **原图/视频等待护栏**：在 `autopilot.py` 新增辅助判断 `_media_still_upgrading(it, now)`：
     - 读取 `self.b.feedback.meta.get("media_pending") or {}`；
     - 若 `it.get("images")` 中任一文件名命中 `media_pending`（即当前仅为模糊缩略图或 `_vcover.jpg` 视频封面），且 `now - float(it.get("first_seen") or now) < 360`（首次出现未满 6 分钟，覆盖 `UPGRADE_AFTER` 的 60s 与 300s 两档升级重试），`_needs_triage()` 返回 `False` 暂缓一轮；
     - 满 6 分钟仍未拿到原图则放行分诊，避免微信端原图过期导致永久饿死。

### WP2.2 跨渠道语义合流、GitHub 新评论自动唤醒、预清洗与单作者限流（解决 P2 / P3 / P4）

- **改动文件**：
  - `bridge/fuxi_bridge/settings.py`
  - `bridge/fuxi_bridge/autopilot.py`
  - `scripts/autopilot/fuxi-autopilot.py`
- **具体实现点**：
  1. **配置注册**：在 `settings.py` 注册 `autopilot_gh_author_daily_cap`（整数，默认 `1`，说明：「单外部 GitHub 账号每日自动开工上限」）。
  2. **跨渠道同故障合流（`FB-N ↔ GH-N`）**：
     - 在 `autopilot.py` 的 `_gh_eligible_items()` 扫描新 `GH-N` 时，复用 `fuyu.tokens()` 计算该 Issue `title + body[:400]` 与近 14 天内 `status in ("new", "known")` 且 `not it.get("issue")` 的 `FB-N` 的重合度；
     - 同时在 `fuxi-autopilot.py` 分诊 `GH-N` 时，若 `triage.duplicate_of` 指向 `FB-K`（如 `"FB-52"`），回写 Bridge 时自动执行双向绑定：`feedback.set_fields(fb_item, issue=gh_num, status="known")`，合并进同一条跟踪流，后续 Beta 发布双端同步通知。
  3. **GitHub Issue 评论更新自动唤醒（防死循环）**：
     - 在 `autopilot.py` 记录 `GH-N` 分诊完成时的 `triaged_comments = raw.get("comments", 0)`、`triaged_updated_at = raw.get("updated_at", "")` 及 `wakeup_count`（上限 `MAX_GH_WAKEUPS = 2`）；
     - **场景 A（`needs-info` 补齐唤醒）**：`_gh_eligible_items()` 允许带 `needs-info` 的开启态 Issue 进入检查；当 `raw["comments"] > ap.get("triaged_comments", 0)` 且 `wakeup_count < 2` 时，置 `needs_wakeup = True` 进入 `triage` 队列；`fuxi-autopilot.py` 拉取最新评论确认最后一条非 bot/非 owner 评论后，移除 `needs-info` 标签并重新分诊（`wakeup_count + 1`）；
     - **场景 B（`fixed-in-beta` 用户反馈闭环）**：对已处于 `stage == "released"` 且 GitHub Issue 仍 `open`（带 `fixed-in-beta`）的条目，记录发布评论后的 `released_comments`；一旦 `raw["comments"] > released_comments`，由守护进程拉取新增评论：
       - 若原提单人明确确认修复（匹配正向确认词或轻量 `decide` 判 `resolved`），自动回复感谢、移除 `fixed-in-beta` 并 `gh issue close`；
       - 若反馈仍未解决或引发新异常，自动移除 `fixed-in-beta`，向 Bridge 发送 `event="reopened"`，重新进入分诊修复闭环。
  4. **不可信输入确定性预清洗**：
     - 在 `fuxi-autopilot.py` 新增 `sanitize_untrusted_text(text: str, limit: int) -> str`，对微信 `quotes` / `detail` 与 GitHub `title` / `body` / `comments` 统一处理：
       - 正则剥离 `<!--[\s\S]*?-->` 隐藏 HTML 注释；
       - 剥离零宽与双向控制符 `[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]`；
       - 将连续 ≥ 200 字符的无空格 Base64/Hex 串替换为 `[已省略长编码片段]`。
  5. **单外部 GitHub 账号日配额限流 + `/别合` 实时撤回自动合并**：
     - `autopilot.py` 新增 `gh_author_started_today(author, now)`：若某外部 `author` 当日已开工数 ≥ `autopilot_gh_author_daily_cap`（默认 1），该作者同日新分诊出的 `auto_fix` 自动改判 `gate = "propose"`（附理由 `该 GitHub 账号今日已自动开工 1 条`），且跳过 `auto_go` 静默自动开工，必须主人回 `/做` 才动；
     - 增强 `hold_merge()`：若主人发 `/别合 N` 时该 PR 已开启 GitHub `auto_merge`，将 `disable_auto_merge=True` 下发至 `watch` 队列，由 Mac 守护进程在下一轮（≤ 2 分钟）自动执行 `gh pr merge --disable-auto` 并回报主人，无需主人去网页手动点按钮。

### WP2.3 本地全套门禁对齐与机械式物理证伪（解决 P5 / P6）

- **改动文件**：
  - `scripts/autopilot/fuxi-autopilot.py`
  - `scripts/autopilot/prompts/implement.md`
- **具体实现点**：
  1. **升级 `run_tests(wt: str, logf: str) -> tuple[bool, str]`**：
     - 第一步：执行 `pnpm check`（一次性拦下类型错误、ESLint、单文件超行数、写注释违规、颜色/动效违规、`check:rust-types`、`check:doc-links` 与快速单测）；
     - 第二步：执行 `pnpm test:changed --since origin/main`；
     - 第三步：用 `git diff --name-only origin/main...HEAD` 检查改动文件，若包含 `src-tauri/` 下的文件且 `on_ac_power()` 为真，追加执行 `pnpm heavy --label autopilot-cargo -- cargo check --tests --manifest-path src-tauri/Cargo.toml`；
     - 任一步失败即返回 `(False, 失败步名称 + 尾部日志)`，供第 2 轮 `implement_round` 精准自修。
  2. **新增确定性机械证伪 `verify_red_check(wt: str, t: dict, logf: str) -> tuple[bool, str]`**：
     - 触发条件：`t.get("kind") == "bug"`，且分支提交信息中未声明 `Manual check:`；
     - 检查 `origin/main...HEAD` 的改动文件列表：提取新增或修改的 JS/TS 测试文件（`tests/**/*.test.mjs`、`packages/*/test/**/*.test.mjs`）或 Rust 测试；
     - 若没有任何测试文件变更，直接返回 `(False, "这是 bug 修复且未标注 Manual check，必须补充能复现故障的回归测试")`；
     - 若有新增/修改的 Node 测试文件：
       1. 记录当前修复提交 `fix_sha = git rev-parse HEAD`；
       2. 在 `wt` 内创建临时无名检出：以 `origin/main` 为底，仅 `git checkout <fix_sha> -- <测试文件列表>`（只把新测试放到未修的老代码上）；
       3. 运行 `node --test <测试文件列表>`（限时 120s）：
          - **预期**：`rc != 0`（在未修复的 `origin/main` 上测试必须红灯失败，证明测试真的能抓到这个 Bug！）；
          - **异常**：若 `rc == 0`，说明模型写了一条无论修没修都恒绿的「假测试」！
       4. 无论成败，在 `finally` 中强制执行 `git reset --hard <fix_sha>` + `git clean -fdq` 完整还原工作区；
       5. 若 `rc == 0`，返回 `(False, "机械物理证伪（Red Check）未通过：新增测试在未修改的 origin/main 代码上也全部通过，说明未真正复现原故障，请重写能在旧代码上失败的有效断言")`！

### WP2.4 `updateBehind.mjs` 智能 SHA 协同与强制规范 Squash 提交信息（解决 P7 部分 / P8 / P9）

- **改动文件**：
  - `scripts/autopilot/fuxi-autopilot.py`
  - `bridge/fuxi_bridge/autopilot.py`
- **具体实现点**：
  1. **Bundle 提交净化与 `Release note` 前置门禁（`normalize_and_check_commits`）**：
     - `fetch_bundle()` 拉回分支至 `PUSH_CLONE` 后，检查 `origin/main..branch` 的提交日志：
       - 若含 `Co-Authored-By:` 或 `Generated with [Claude Code]`，在 `PUSH_CLONE` 的临时分支上用 `git filter-branch` / `git commit-tree` 确定性剥离该 trailer（避免触发钩子或污染主干）；
       - 提取并校验 `Release note:` 与 `Release note (en):`（调用与 `beta_train.py` 完全一致的 `NOTE_RE` + `UNSAFE_NOTE` + 240 字上限规则；若分支上缺失，回退使用 `triage` 经校验后的草稿注入规范 Squash 正文，若含外链/HTML 则直接拦截修复）。
  2. **显式构造 Squash 提交标题与正文（`build_squash_message`）**：
     - 生成标准英文 Squash 标题：`<title_en> (#<pr>)`；
     - 生成标准 Squash 正文：
       ```text
       <中文修改摘要与根因>

       Verified: <测试与机械证伪结果>
       Siblings checked: <同胞排查结论>

       Release note: <干净中文更新说明>
       Release note (en): <干净英文更新说明>
       修复 #<issue>
       ```
     - 在 `enable_auto_merge()` 中执行：
       `gh pr merge <pr> -R <repo> --auto --squash --subject <subj> --body-file <squash_body_file> --match-head-commit <head_sha>`。
     - **收益**：彻底切断「多 commit 被 GitHub 默认拼接冲掉或重复 `Release note:` 导致晚 21:00 `beta_train` 罢工」的隐患！
  3. **兼容 `updateBehind.mjs` 的安全 SHA 刷新（`verify_clean_main_sync`）**：
     - 在 `enable_auto_merge()` 与 `watch_prs()` 中，先通过 `gh pr view <pr> --json headRefOid,mergeStateStatus,autoMergeRequest` 读取远端当前 `remote_sha = headRefOid`；
     - 当 `remote_sha != reviewed_sha` 时：
       1. `git fetch origin main <branch>` 到 `PUSH_CLONE`；
       2. 验证 `reviewed_sha` 是 `remote_sha` 的祖先，且 `reviewed_sha..remote_sha` 之间的所有提交均为合入 `origin/main` 祖先的 Merge Commit（即 `git rev-list --no-merges reviewed_sha..remote_sha` 为空！这意味着没有任何人往分支上追加过非合并代码提交，再核对 merge commit 的树与 `git merge-tree` 一致）；
       3. 验证通过后，打印日志 `检测到 updateBehind 纯主干同步（<old> → <new>），净改动未变，刷新 reviewed_sha`，回写 Bridge 更新 `reviewed_sha = remote_sha`，并用新 SHA 重新挂载 `--match-head-commit`（若此前 autoMerge 因 SHA 变化失效则自动重挂）！
       4. 若 `rev-list --no-merges` 非空（出现了未知的新代码提交），立即报警并禁止自动合并。

### WP2.5 初始化 `TixXin/Fuyu` 根目录 `LESSONS.md` 与 `IMPOSSIBLE.md`（已拍板落位）

- **改动仓库与文件**：
  - `TixXin/Fuyu/LESSONS.md`
  - `TixXin/Fuyu/IMPOSSIBLE.md`
- **具体实现点**：
  1. **`LESSONS.md` 初始结构**：
     - 说明文件用途（供人工会话与浮汐自动驾驶代理开工前必读）、单条格式 `[模块] 现象 → 根因 → 强制检查动作 (Seen N×, 日期)` 以及「累计 `Seen 3×` 升级进 `AGENTS.md` 或 `pnpm check` 脚本」的晋升规则；
     - 写入首批已验证实战教训（如：修 Bug 测试必须在未修 `main` 上先红后绿；改前端样式必须同时核对亮色与暗色主题 CSS 变量及窄窗溢出；提交说明严禁遗漏中英文 `Release note:` 且不带外链与 AI 署名）。
  2. **`IMPOSSIBLE.md` 初始结构**：
     - 定义结构化表格/条目模板（编号、来源 Issue、现象摘要、失败阶段、当时模型、卡点复盘、重跑验收命令），当前为空列表待自动归档。
  3. **合规验证**：在 `Fuyu` 仓库运行 `pnpm check:doc-links` 与 `pnpm check:tasks`，按浮屿标准 PR 流程合入 `main`。

### WP2.6 `v2.0` 自动化单测矩阵与上线顺序

- **新增与更新单测**：
  - `bridge/tests/test_feedback.py`：覆盖有新消息时 15 分钟动态归类冷却、无新消息时 60 分钟保持静默；
  - `bridge/tests/test_autopilot.py`：覆盖 `media_pending` 6 分钟等待与超时放行、`FB↔GH` 同故障自动绑定、`needs-info` / `fixed-in-beta` 新评论自动唤醒与 `wakeup_count` 上限、外部作者单日 1 单配额降级、`/别合` 触发远端关闭 `auto_merge`；
  - `bridge/tests/test_autopilot_daemon.py`（新增纯单元测试，mock 子进程）：覆盖 `sanitize_untrusted_text`（剥离 HTML 注释与零宽字符）、`verify_red_check`（真测试放行 vs 恒绿假测试拦截）、`verify_clean_main_sync`（纯 `updateBehind` merge commit 放行 vs 混入未知代码提交拦截）、`build_squash_message` 格式校验。
- **部署上线顺序**：
  1. 跑通 `Fuxi` 全量 `scripts/test.sh` 与 `scripts/check-secrets.sh`；
  2. 合入 `TixXin/Fuyu` 的 `LESSONS.md` + `IMPOSSIBLE.md` 初始文档 PR；
  3. 执行 `scripts/deploy.sh` 部署 `fuxi-bridge` 至机房；
  4. 本机执行 `python3 scripts/autopilot/fuxi-autopilot.py install` 刷新 `com.fuxi.autopilot` 守护进程，并用 `dryfix` 演练验证一单。

---

## 三、Phase 2：`v3.0 视觉证据、防冲突与下游全同步版` 实施计划

> **启动前提**：`v2.0` 上线运行 3～5 天，首轮 CI 全绿率稳定 ≥ 90%。

### WP3.1 UI 改动回归页 Before/After 自动对比图与私聊预览（解决 P7 视觉半段）

- **改动文件**：`scripts/autopilot/fuxi-autopilot.py`、`bridge/fuxi_bridge/issues.py`、`bridge/fuxi_bridge/autopilot.py`
- **实施要点**：
  - 当 diff 涉及 `src/**/*.tsx` 或 `src/**/*.css` 时，解析 `pnpm test:changed --dry-run` 命中的回归页名；
  - 在沙盒内分别对 `origin/main` 与修复分支跑 `pnpm test:regression <page>` 导出 PNG 截图，用 Python（Pillow / OpenCV 或 Canvas 脚本）左右拼接生成带标题栏的 `before-after.png`；
  - 经 Bridge `issues.py` 的 `ASSETS_BRANCH`（`feedback-assets` 孤儿分支）上传获取永久图片 URL，贴入 PR `## 视觉对比` 小节，并通过 Bridge `SendJob(image=...)` 连同 PR 卡片直接发到主人微信私聊。

### WP3.2 契约切片、调用点摘要与多模态交叉审查（解决 P7 深度半段）

- **改动文件**：`scripts/autopilot/fuxi-autopilot.py`、`scripts/autopilot/prompts/review.md`
- **实施要点**：
  - 在 `diff_facts()` 中解析被修改的导出函数/组件/Rust command 名称，在 `PUSH_CLONE` 只读执行 `git grep` 提取全仓调用点列表（限前 40 处）；
  - 若 diff 触及 `localStorage`、`invoke(`、窗口 label 或 `tauri.conf.json` 周边，自动截取 `Fuyu/docs/architecture/contracts.md` 相关章节一并拼入审查上下文；
  - 若存在 WP3.1 生成的 `before-after.png`，一并传给审查模型检查暗色对比度、文字截断与布局错位。

### WP3.3 `CONFLICTING` 分支单轮自动 Rebase 引擎（解决 P8 冲突半段）

- **改动文件**：`scripts/autopilot/fuxi-autopilot.py`、`bridge/fuxi_bridge/autopilot.py`、`scripts/autopilot/prompts/rebase.md`（新增）
- **实施要点**：
  - `watch_prs()` 额外查询 `mergeable` 字段；当 `mergeable == "CONFLICTING"` 且 `ap.get("rebase_rounds", 0) < 1` 时，回写 `event="conflict_detected"` 排入不占每日配额的续修队列；
  - 守护进程在 `fuxiauto` 沙盒内检出最新 `origin/main`，将原 PR 分支的净变更应用上去，若有冲突交给 `agy` 按原分诊目标消解冲突 → 跑全套 `run_tests` + `verify_red_check` → 交叉审查通过后更新 `reviewed_sha` 并 `--force-with-lease` 更新原 PR 分支；1 轮解不开则标 `merge_hold` 私聊主人。

### WP3.4 双源更新清单核验与浮汐客服记忆同构刷新（解决 P10 前半段）

- **改动文件**：`scripts/autopilot/beta_train.py`、`bridge/fuxi_bridge/autopilot.py`
- **实施要点**：
  - `beta_train.py` 新增 `verify_update_channels(m, version, logf)`：
    1. 用 `gh release download beta-channel --pattern latest.json` 读取 GitHub 测试版清单，确认 `version` 一致；
    2. 用 `gh release download --pattern latest.json` 读取稳定版清单，确认稳定版**未**指向本次 `-beta` 版本；
    3. 直连请求 `https://fuyu.tix.xin/api/update/beta/latest.json`（最多轮询 90 秒），核对国内官网 CDN 清单已同步到位（若仅官网超时未同步，在给主人的发布通知中附带醒目提示与手动 `releases:import` 命令）；
  - Bridge 在收到 `POST /autopilot/beta {event: "released"}` 时，立即异步调用 `fuyu.sync()`、`knowledge.sync()`，并通过 `memo.bot_sent` 向所有产品助手群与反馈群的内核历史写入本次 Beta 版本号与修复要点摘要。

---

## 四、Phase 3：`v4.0 L4 自愈回滚与自进化软件工厂` 实施计划

> **启动前提**：`v3.0` 稳态运行满 1 周，双源发版与证据审查稳定。

### WP4.1 `Slop Meter` 健康度引擎与模块 7 天冷却熔断

- **改动文件**：`bridge/fuxi_bridge/autopilot.py`
- **实施要点**：
  - 新增 `health_metrics(now)` 计算滚动 7 天：
    - `ci_first_pass_rate_7d`（无 `ci_rounds` 一次过 CI 的 PR 占比）；
    - `slop_rate_7d`（发布后 48h 内 `reopened` 或 PR 被 revert/closed 的占比）；
    - `module_cooldowns`（按分诊 `files` 顶层模块如 `src/features/<mod>`、`src-tauri/src/<mod>` 统计，48h 内 ≥ 2 次 `reopened` 则冻结该模块自动合并 7 天）；
  - 将 `module_cooldowns` 接入 `gate()` 与 `merge_blockers()`，并在 `/autopilot` 状态输出中展示健康度仪表行。

### WP4.2 48h 质量哨兵与坏测试版秒级自动撤回（Auto-Yank Kill Switch）

- **改动文件**：`bridge/fuxi_bridge/autopilot.py`、`bridge/fuxi_bridge/control.py`、`scripts/autopilot/beta_train.py`
- **实施要点**：
  1. **确定性撤回执行器 `beta_train.yank_beta(m, bad_tag, good_tag, reason, logf)`**：
     - 核对 `good_tag` 的 GitHub Release 存在且非 Draft、具备合法 `latest.json`；
     - 下载 `good_tag` 的 `latest.json` 至临时目录，执行 `gh release upload beta-channel <good_latest.json> -R <repo> --clobber`；
     - 回读 `beta-channel/latest.json` 校验版本号已回退至 `good_tag`（绝不删除 `bad_tag` Release 安装包，绝不修改稳定版 `Latest`）。
  2. **哨兵自动触发链路（受 `autopilot_auto_yank` 控制，默认开）**：
     - `beta_last` 记录每次自动 Beta 的 `tag`、`prev_tag`（上一健康版）与 `released_at`；
     - 在 `released_at` 后 48h 内，当新归类的 `FB-N` 或新 `GH-N` 命中崩溃/无法启动高频特征且关联不同报告人 ≥ 2 人时，触发守护进程 `decide("yank", ...)` 核实是否由 `bad_tag` 引入；
     - 核实为真且该 `bad_tag` 尚未撤回过：立即执行 `yank_beta()` → Bridge 将 `autopilot_mode` 降为 `pr`（保存原模式至 `pre_yank_mode`）→ 微信私聊 + Bark 紧急告警主人。
  3. **人工遥控指令**：在 `control.py` 接入 `/撤回beta [good_tag]`（排入 `GET /autopilot` 的 `yank_due` 队列由 Mac 立即执行）与 `/恢复beta`。

### WP4.3 严重崩溃加急 Beta 车次与正式版自动毕业关单

- **改动文件**：`bridge/fuxi_bridge/autopilot.py`、`bridge/fuxi_bridge/groupwork.py`、`scripts/autopilot/beta_train.py`
- **实施要点**：
  - **Urgent Fast-Track**：当 `triage.severity == "high"` 且决策 `urgent_beta == True` 的修复 PR 合入 `main`、距离上一班 Beta ≥ 3 小时且 `autopilot_urgent_beta` 开启时，`beta_due()` 立即返回 `True` 发加急止血车；
  - **Stable Graduation**：在 `groupwork.py` 监听 `fuyu` 同步出的 `new_release` 事件（`prerelease == False`）时，找出所有 `stage == "released"`、对应修复提交已包含在该正式版且未 `reopened` 的条目：由 Mac 守护进程在对应 `GH-N` / 关联 Issue 下留言正式版号、移除 `fixed-in-beta` 并 `gh issue close`，同时更新 `FB-N` 的 `fixed_in`。

### WP4.4 凌晨 03:30 夜审自进化飞轮（`LESSONS.md` + `IMPOSSIBLE.md`）与 v3 插件池分流

- **改动文件**：`scripts/autopilot/fuxi-autopilot.py`、`scripts/autopilot/nightly.py`（新增）、`scripts/autopilot/prompts/nightly.md`（新增）、`scripts/autopilot/triage.schema.json`
- **实施要点**：
  1. **夜审 `nightly.py`**：
     - Bridge 在每日 `autopilot_nightly_review_time`（默认 `03:30`）置 `nightly_due = True`；
     - 守护进程汇总过去 24h 有返工（`ci_rounds > 0`、审查打回、主人否决、`reopened`）的案例与日志，以及新增的 `stuck` / `ci_gave_up` 条目；
     - 对返工案例调用无工具模型提炼 0～2 条增量规则更新 `Fuyu/LESSONS.md`（若命中已有规则则递增 `Seen N×`，达到 `Seen 3×` 在私聊日报中提醒晋升为 `pnpm check` 静态检查或 `AGENTS.md` 条款）；
     - 对卡死案例脱敏追加至 `Fuyu/IMPOSSIBLE.md`；
     - 在独立分支跑过 `pnpm check:doc-links` 后自动提交纯文档 PR 并开启自动合并。
  2. **新模型一键重跑器**：
     - `fuxi-autopilot.py retry-impossible [--limit 3]` 解析 `Fuyu/IMPOSSIBLE.md` 中未解决条目，按当前最新 `IMPL_MODEL` 在沙盒内逐一重跑 `dryfix` 或正式出 PR，把模型迭代红利直接转化为历史硬骨头清零率。
  3. **v3 插件分流路由**：
     - 在 `triage.schema.json` 增加可选枚举 `route: "core" | "official-plugin" | "none"`；对合理但不宜进主程序的 `feature` 建议标 `official-plugin`，汇总进私聊周报或插件候选池，不污染主程序代码。

---

## 五、核心风险登记簿与回滚预案

| 风险场景 | 预防护栏 | 应急回滚方式 |
|---|---|---|
| **GitHub 评论唤醒引发无限对话死循环** | 单 Issue 严格限制 `wakeup_count ≤ 2`，且忽略所有 `[bot]` 与仓库主人自身评论 | 超出 2 次自动停止唤醒并私聊提醒人工介入 |
| **机械 Red Check 因快照/环境偶发抖动误杀真修复** | Red Check 仅针对本次新增/修改的纯单测文件执行，超时独立控制，且 `finally` 强制 `git reset --hard` 保证工作区干净 | 若确需真机验证，实现 Agent 按规范写明 `Manual check:` 自动转人工合并审视 |
| **`updateBehind` 同步检查误判非主干代码** | 严苛校验 `git rev-list --no-merges reviewed_sha..remote_sha` 必须为空，且 merge tree 完全吻合上游 `origin/main` 合并结果 | 只要存在任何非 merge 提交或树差异，立即拒绝刷新 `reviewed_sha` 并报警 |
| **夜间误触发 Auto-Yank 撤回正常测试版** | 必须同时满足「自动驾驶刚发版 ≤ 48h + ≥ 2 位独立用户报崩溃 + 模型核实版本强相关」，单版本幂等只撤一次，且绝不删包、不动 `stable` | 主人收到告警后若确认为误报，私聊发 `/恢复beta` 或重新上传该版 `latest.json` 10 秒即可恢复 |
| **机房 Bridge 与本机 Mac 守护进程升级顺序不一致** | 新增 API 字段均做向后兼容缺省值处理（旧守护进程忽略新字段，新守护进程对缺省字段平滑降级） | 先部署 `bridge`（`scripts/deploy.sh`），再在本机执行 `fuxi-autopilot.py install`；异常时 `scripts/deploy.sh rollback` 秒级回退 |
