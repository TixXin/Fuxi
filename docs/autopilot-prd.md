# 浮汐 × 浮屿全自动研发与发版体系产品需求文档（Autopilot PRD）

> **文档状态**：`v2.0–v4.0` 已全部落地并上线（2026-12-04）
> **涉及仓库**：控制面与桥接 `TixXin/Fuxi` · 桌面端主仓 `TixXin/Fuyu`
> **当前生产基线**：`v1.5`（已打通微信群反馈 `FB-N` + GitHub 公开 Issue `GH-N` 统一队列、沙盒隔离实现、`--match-head-commit` 防漂移合并、安装包产物核验与双通道回执）
> **关联文档**：[feedback-autopilot.md](feedback-autopilot.md) · [feedback-loop.md](feedback-loop.md) · [实施计划 autopilot-plan.md](autopilot-plan.md)

---

## 一、产品背景与顶层拍板决策

### 1.1 背景与演进命题

浮屿（Fuyu）作为支持 Windows 与 macOS 的 Tauri 2 桌面灵动岛工具，日常同时接收来自**微信用户交流群**与 **GitHub Issues** 的高频反馈。当前 `v1.5` 已完成从「人工逐条下达 `/修 N`」到「双通道自动领活、提 PR、每日自动发 Beta」的从 0 到 1 闭环。

对标全网成熟自治工程体系（`yetone/magpie` 负反馈收敛、`OpenAI Symphony` 证据包交付、`GitHub gh-aw` Safe Outputs 读写物理分离、Simon Willison *Lethal Trifecta* 防注入模型，以及 Addy Osmani《Your Ambition is your Agent's Bottleneck》10x–100x 产能跃迁框架），当编码成本趋近于零时，**真正的系统瓶颈已从「写代码」全面转移至「自动化验证（Verifying）、低摩擦拍板（Deciding）与快速止损（Killing）」**。

本 PRD 定义浮汐 × 浮屿自动驾驶体系从 `v1.5` 迈向 **`v2.0 零漏检基石版` → `v3.0 视觉证据与高吞吐版` → `v4.0 L4 自愈回滚与自进化软件工厂`** 的完整产品需求规格。

### 1.2 已拍板顶层决策（2026-12-04 确认）

| 决策项 | 拍板结论 | 核心依据 |
|---|---|---|
| **1. 演进节奏与实施优先级** | **立即启动 `v2.0 零漏检基石版` 落地**；跑稳后依次推进 `v3.0` 与 `v4.0`，严守 *Only add zeros as fast as your checks can keep up* | 先根治本地漏检、假测试、`updateBehind` SHA 竞态、Squash 丢 `Release note:` 与 GitHub 新评论失聪，再放大并发吞吐 |
| **2. 经验与能力边界资产位置** | **`LESSONS.md` 与 `IMPOSSIBLE.md` 直接建在 `TixXin/Fuyu` 仓库根目录**（与 `AGENTS.md` 同级） | 让 `fuxiauto` 无网沙盒内的自动驾驶会话与维护者日常交互式开发会话共享同一套防踩坑记忆与待攻克案例池 |
| **3. 坏测试版异常止损权限（Auto-Yank）** | **授权守护进程在满足确定性崩溃阈值时，全自动将 `beta-channel` 的 `latest.json` 切回上一健康版本 + 自动将 `autopilot_mode` 降档为 `pr` + 立即高优私聊/Bark 告警主人** | 晚 21:00 发版后若夜间出现严重闪退，自动切回更新清单指针可在 5 分钟内阻断后续用户踩坑，且不删已发布安装包、不触碰 `stable` 通道 |

---

## 二、现存十大核心痛点（v1.5 代码级体检映射）

| 编号 | 所属环节 | 现存问题（基于 `Fuxi` × `Fuyu` 真实实现） | 业务影响与风险等级 |
|---|---|---|---|
| **P1** | 微信采集层 | 微信群高清原图/视频按 `1m/5m/30m` 异步升级（`media_pending`），且默认 60 分钟才归类一次；刚归类完若仍是缩略图或 `_vcover.jpg` 封面即被领走分诊，极易漏读关键报错文字 | **高**（视觉类反馈误诊） |
| **P2** | 双源去重层 | 仅按已有 `issue` 编号排重；群友刚报 `FB-N`（未建 Issue）与外部用户同时提同故障 `GH-M` 会双路并跑、开出冲突 PR | **中**（浪费模型配额与分支冲突） |
| **P3** | GitHub 跟进层 | `GH-N` 仅在首次 `not triaged_at` 时触发；打上 `needs-info` 后用户补复现步骤，或打上 `fixed-in-beta` 后用户回复「已解决 / 还是坏的」，均不会自动唤醒复诊、关单或重开 | **高**（GitHub 半程断链） |
| **P4** | 安全与防刷层 | Issue 正文与评论未剥离 `<!-- 隐藏指令 -->` HTML 注释及零宽控制字符；且无单外部账号每日自动开工上限，存在注入与刷单耗尽额度风险 | **高**（安全与配额防线） |
| **P5** | 本地门禁层 | `run_tests()` 仅跑 `pnpm test:changed --since origin/main`，漏跑浮屿 CI 必查的 `pnpm check`（行数上限、零注释规则、颜色/动效、Rust 类型生成、文档死链）与按需 `cargo check` | **极高**（10 秒可抓的低级错误漏到云端跑 20 分钟才挂） |
| **P6** | 测试证伪层 | `Red Check` 仅靠 Prompt 约束，缺少宿主机确定性机械验证（把新增测试单独放到 `origin/main` 上验证必红），无法物理拦截「在旧代码上也绿的假测试」 | **高**（回归防线失真） |
| **P7** | 交叉审查层 | 无工具审查模型仅看纯文本 diff，缺乏 UI 改动前后对比截图、被改函数全仓调用点与 `contracts.md` 契约上下文；且未确定性清洗提交头中的 AI 署名行 | **中**（UI 盲审与钩子摩擦） |
| **P8** | 合并协同层 | 浮屿仓库 `updateBehind.mjs` 在前序 PR 合入后会自动更新排队 PR 分支、推进 `headRefOid`，导致守护进程持旧 `reviewed_sha` 调 `--match-head-commit` 失败；热点文件冲突（`CONFLICTING`）无人自动解 | **极高**（多 PR 并发必现卡死） |
| **P9** | 提交保真层 | 多 commit 分支（如含 `fix(ci):` 第二提交）经 GitHub 默认 `--squash` 合并时，可能丢失或污染 `Release note:` 行，直接导致晚 21:00 `beta_train` 全班停发 | **高**（阻断每日发版列车） |
| **P10** | 发布与进化层 | 缺 `beta-channel` 与国内镜像 `fuyu.tix.xin` 双源清单核验、缺发版后客服记忆实时同步、缺 48h 坏包自动撤回与 `Slop Meter` 降档、缺正式版毕业关单与凌晨 `LESSONS.md` / `IMPOSSIBLE.md` 进化飞轮 | **高**（决定能否稳态跑上 L4 自治） |

---

## 三、用户角色与「风险 × 可验证性」产品分流策略

### 3.1 核心角色与体验目标

1. **微信群反馈用户**：在群内自然发文字/截图/录屏无需填表；测试版修复后在群内收到礼貌 `@` 提示更新通道，追问「还是不行」自动触发重开复核。
2. **GitHub 社区提单者**：提交 Issue 后几分钟内获得精准响应（缺信息礼貌追问并打 `needs-info`，补充后自动续跑；修复随 Beta 发布后收到版本号与下载说明，确认解决自动关单，反馈未好自动重开）。
3. **仓库维护者（主人）**：彻底脱离「盯终端、催进度、审琐碎格式」；90% 常规 Bug 与体验毛刺全自动闭环，仅对约 10% 涉及核心产品品味与高风险变更通过**带视觉证据的私聊卡片**在 30 秒内拍板。

### 3.2 四象限路由与产品品味护栏（*Code is cheap, promises aren't*）

| 风险 \ 可验证性 | 自动可验证（`verifiable = auto`：单测 / 静态检查 / 回归页） | 需视觉或真机观察（`verifiable = visual / manual`） |
|---|---|---|
| **低风险（`risk = low`，不碰禁区）** | **象限 I · 全自动批处理（`auto_fix`）**<br/>明确 Bug、边界条件、国际化漏词、小体验毛刺（Papercuts）：沙盒实现 → 机械 Red Check → 全套门禁 → 交叉审查 → 自动合并 → 每日 21:00 整包 Beta | **象限 II · 视觉证据 + Beta 通道灰度**<br/>局部样式/暗色适配（`v3.0` 自动产出前后对比图供多模态审查与主人 5 秒扫一眼），合入 Beta 观察 48h 群反馈 |
| **中高风险（`risk ∈ {medium, high}` 或跨模块）** | **象限 III · Agent 备齐证据 + 人类审证据**<br/>Agent 完成方案或 Draft PR 并附上调用链、契约核对与测试报告，等待主人确认或静默窗口拍板 | **象限 IV · 强制人工主权（`hold`）**<br/>触及禁区（更新器、签名、权限、插件安全内核、数据迁移）或核心交互心智变更，严禁自动开工与自动合并 |

> **防功能膨胀铁律（浮屿 v3 插件泄洪机制）**：
> - 对 `kind == "feature"`（新功能建议），默认保持极度克制（*The stuff you choose not to build is the product*），绝不允许自动驾驶把个人小众诉求堆进主程序设置页。
> - 若建议合理但非核心主干能力，分诊输出路由标记 `route = "official-plugin"`（`v4.0`），将其导流为浮屿第 3 版插件生态（`plugins/v3/`）候选任务，保护主程序轻量纯粹。

---

## 四、全链路功能需求规格（FR-01 ～ FR-08）

```mermaid
flowchart TB
  subgraph S1["① 双源防毒感知层 (FR-01 / FR-02)"]
    W["微信群反馈 FB-N<br/>动态 15m 归类 + 6m 原图等待"] --> G["预清洗 · 跨源查重 · 评论唤醒<br/>剥离 HTML 注释/零宽字符 + 单作者日限流 1 单"]
    I["GitHub Issue GH-N<br/>10m 增量同步 + 新评论事件检测"] --> G
  end

  subgraph S2["② 分诊、闸门与沙盒证伪层 (FR-03)"]
    G --> T["Gemini 沙盒只读分诊<br/>读 AGENTS.md + LESSONS.md"]
    T --> D{"确定性闸门 gate()<br/>+ Claude 决策 decide.md"}
    D -->|auto_fix / go| M["fuxiauto 无网沙盒实现<br/>机械 Red Check + pnpm check + test:changed + cargo"]
    D -->|needs_info / reply / dup| R["双通道礼貌回复与打标"]
    D -->|hold / 禁区| H["呈报主人拍板"]
  end

  subgraph S3["③ 证据审查与自协调合并列车 (FR-04 / FR-05)"]
    M --> V["证据驱动交叉审查<br/>Diff + 契约/调用链 + UI 前后对比图 (v3)"]
    V --> Q["安全解包与合并守护<br/>剥离 AI 署名 + 显式 Squash Release note<br/>兼容 updateBehind SHA 演进 + 冲突单轮自动 Rebase (v3)"]
  end

  subgraph S4["④ 整包/加急发版、哨兵止损与夜审进化 (FR-06 ～ FR-08)"]
    Q --> B["Beta 发版管道 (常规 21:00 / Critical 加急)<br/>核验安装包 + GitHub beta-channel + 官网 CDN 清单<br/>微信 @ 反馈人 + Issue 留 Open + 刷新浮汐客服记忆"]
    B --> K["48h 质量哨兵 & Slop Meter (v4)<br/>多源崩溃信号 -> 自动回滚 beta-channel 清单 + 降档告警<br/>正式版发布 -> 自动毕业关单"]
    K --> N["凌晨 03:30 夜审飞轮 (v4)<br/>返工/重开 -> PR 更新 Fuyu/LESSONS.md (3次晋升)<br/>卡死案例 -> 归档 Fuyu/IMPOSSIBLE.md 支持一键重跑"]
  end
```

### FR-01：双源高保真感知、跨源去重与评论唤醒（`v2.0`）

1. **动态归类提速**：当反馈群收件箱存在未归类新消息时，归类调度间隔从固定 60 分钟动态缩短至 **15 分钟**；无新消息时保持低频静默。
2. **微信原图/视频就绪等待**：分诊入队前检查条目附件是否仍在 `feedback.meta["media_pending"]` 中。若附件处于等待高清原图/视频状态且距条目 `first_seen` 不足 **6 分钟**，暂缓本轮分诊，待原图拉取完成或满 6 分钟超时后再放行。
3. **跨渠道同故障自动合流（`FB-N ↔ GH-N`）**：新 `GH-N` 入队前，与近 14 天未结单且未绑定 Issue 的 `FB-N` 进行分词相似度与轻量比对；确认为同一故障时，自动将 `FB-N.issue` 绑定至 `#N`，仅执行一次代码修复，Beta 发布后同时在微信群与该 GitHub Issue 回执。
4. **GitHub Issue 新评论自动唤醒与防死循环**：
   - 持久化记录 `triaged_comments`、`triaged_updated_at` 与 `wakeup_count`（单 Issue 自动唤醒上限 **2 次**，超限转人工提示，防无限对话循环）；
   - **补信息唤醒**：带 `needs-info` 标签的开启态 Issue 收到非 bot、非仓库主人的新评论时，自动移除 `needs-info` 并重入分诊队列；
   - **测试版验收闭环**：带 `fixed-in-beta` 标签的开启态 Issue 收到原提单人新评论时，自动判定语义——明确表示「已修好/解决了」则礼貌致谢并 `gh issue close`（移除 `fixed-in-beta`）；表示「没修好/引入新问题」则移除 `fixed-in-beta`、标记 `reopened` 重新排入分诊调查队列。

### FR-02：不可信输入防毒网关与外部配额保护（`v2.0`）

1. **确定性文本预清洗**：在生成 `inbox/feedback.json` 喂给任何大模型前，使用确定性规则剥离：
   - HTML 注释 `<!-- ... -->`（防御隐藏 Prompt Injection）；
   - Unicode 零宽字符、双向文本覆盖控制符（Bidi override）及异常控制字符；
   - 超长单行 Base64 / 十六进制混淆块（替换为长度占位说明）。
2. **外部作者日配额限流**：同一外部 GitHub 账号在同一自然日内，最多允许 **1 条** Issue 自动进入写代码阶段（`work`）；同日该账号的其余条目即使满足 `auto_fix` 也自动降级为 `propose` 交主人确认，防止恶意或高频账号耗尽当日额度。
3. **双层物理安全红线保持不变**：`fuxiauto` 独立非 `staff` 用户 + `agy --sandbox` 全程断网运行；主用户绝不在沙盒目录执行 `git`，仅通过 `git bundle` 提取提交并二次校验禁区路径。

### FR-03：本地全套门禁对齐与机械式物理证伪（`v2.0`）

1. **对齐浮屿真实门禁矩阵**：守护进程在沙盒内执行 `run_tests()` 时，必须按改动范围顺序通过：
   - 必跑 `pnpm check`（含 TypeScript 类型、ESLint、单文件行数上限、无注释检查、颜色/动效/CSS 检查、密钥字段、Rust 生成类型、任务与文档链接检查、全量快速单测）；
   - 必跑 `pnpm test:changed --since origin/main`；
   - 当 diff 涉及 `src-tauri/**` 且本机接通交流电源（`on_ac_power()`）时，必跑 `pnpm heavy -- cargo check --tests --manifest-path src-tauri/Cargo.toml`。
2. **确定性机械物理证伪（Mechanical Red Check）**：
   - 当分诊类别 `kind == "bug"` 且提交中不包含 `Manual check:` 豁免说明时，分支必须包含新增或更新的自动化测试（`tests/**`、`packages/*/test/**` 或 Rust 测试模块）；
   - 守护进程自动在沙盒工作区内执行机械证伪：保留新增/修改的测试文件，将其余业务源码临时切回 `origin/main` 运行该批测试——**在未修复代码上测试必须失败（Exit Code ≠ 0，证伪成功）**，随后恢复修复代码再次运行——**必须全部通过（Exit Code = 0）**；
   - 若新增测试在 `origin/main` 上直接绿灯通过（假测试），守护进程判定证伪不成立，将具体原因注入下一轮 `implement_round` 要求重写有效断言；两轮仍未通过则标 `stuck`。

### FR-04：提交合规清洗与视觉证据驱动审查（`v2.0` 基础 + `v3.0` 视觉升级）

1. **提交头确定性净化与校验（`v2.0`）**：
   - 守护进程从 `.bundle` 取回分支后，自动扫描并剥离任何 `Co-Authored-By:` 或 AI 工具署名行（对齐浮屿 `.githooks/commit-msg` 规范）；
   - 确定性校验提交说明中具备合法的中英文 `Release note:` 行（无外链、无 HTML、≤ 240 字），缺失或违规时当场打回修复轮次，绝不带病开 PR。
2. **UI 改动前后对比图证据包（`v3.0`）**：
   - 当 diff 触及 `.tsx` / `.css` 等界面文件时，守护进程自动匹配关联回归页（`tests/regression/*.html`），分别在 `origin/main` 与当前修复分支渲染截取暗色/亮色快照并合成 **Before / After 对比拼图**；
   - 对比图上传至 `TixXin/Fuyu` 的孤儿分支 `feedback-assets`（复用现有无污染机制），嵌入 PR 正文，并随私聊通知推送给主人，实现「看图 5 秒拍板」。
3. **契约与调用链增强审查（`v3.0`）**：
   - 喂给无工具审查模型的上下文除 diff 外，自动附带被修改导出符号的全仓引用位置摘要，以及命中的 `docs/architecture/contracts.md` 契约段落（防误改 `localStorage` 键名、窗口 label 与 Tauri 命令签名）。

### FR-05：自协调合并列车与防冲突引擎（`v2.0` SHA 协同 + `v3.0` 自动 Rebase）

1. **兼容 `updateBehind.mjs` 的智能 SHA 推进核验（`v2.0`）**：
   - 当守护进程准备开启自动合并或巡检 PR 时，若发现 GitHub 上的 `headRefOid` 已偏离审查记录的 `reviewed_sha`：
   - 自动拉取 `origin/main` 与最新 PR 分支比对：若新旧提交之间的差异**严格等价于纯合入 `origin/main` 的上游演进**（即分支相对各自 merge-base 的净变更补丁/代码树未混入任何额外修改，且未触碰禁区），守护进程自动将 `reviewed_sha` 刷新为最新 `headRefOid` 并继续带 `--match-head-commit` 开启合并；若检测到非主干同步的未知代码变更，立即拒绝自动合并并告警主人。
2. **显式注入规范 Squash 提交信息（`v2.0`）**：
   - 调用 `gh pr merge --auto --squash` 时，显式传入 `--subject "<title_en> (#<pr>)"` 与 `--body "<中文改动说明 + Verified/Siblings 记录 + 标准中英文 Release note + 修复 #issue>"`；
   - 确保无论分支经历过几轮 CI 修复或主干同步，最终落入 `origin/main` 的单笔 Squash 提交 100% 携带干净、唯一、合规的 `Release note:` 与 `Release note (en):` 行。
3. **并发热点冲突单轮自动 Rebase（`v3.0`）**：
   - 当巡检发现开启中的自动驾驶 PR 状态变为 `mergeable == "CONFLICTING"`（如多语言词条文件、设置索引并发更新）时，自动派发最多 **1 轮**不占每日名额的沙盒冲突消解任务：基于最新 `origin/main` 迁移改动 → 跑全套本地门禁 → 复审更新 `reviewed_sha` → 安全推送更新分支；仍无法干净消解则转人工处理。

### FR-06：整包/加急 Beta 发版、双源核验与全下游同步（`v3.0` + `v4.0`）

1. **双源发布清单闭环核验（`v3.0`）**：
   - 在现有 GitHub Release 安装包核验基础上，`beta_train.py` 新增通道级一致性校验：确认 GitHub `beta-channel` 的 `latest.json` 与国内官网镜像 `https://fuyu.tix.xin/api/update/beta/latest.json` 均已指向本次新 Beta 版本，且确认稳定通道 `stable/latest.json` 未被误污染（对齐 `after-release.mjs` 的 `channelProblems` 口径）。
2. **客服大脑与知识库实时同构刷新（`v3.0`）**：
   - 自动 Beta 发布并核验通过后，Bridge 立即触发 `fuyu.sync()` 与知识库局部刷新，并将本次 Beta 更新要点及修复的 `FB-N` / `GH-N` 列表作为群聊系统备忘写入浮汐内核，确保群友紧接着询问「刚发的版改了啥」时机器人零延迟准确作答。
3. **严重崩溃加急 Beta 车次（Urgent Fast-Track，`v4.0`）**：
   - 当条目被分诊与决策同时标记为 `severity == "critical"`（启动崩溃、主界面白屏、数据损坏风险）且修复 PR 合入 `main`、同时 `main` 无主人未验提交时，无需苦等晚 21:00，立即触发加急 `beta_train` 发版止血（设最小发车冷却间隔 3 小时防连续轰炸）。
4. **正式版发布自动毕业闭环（Stable Graduation，`v4.0`）**：
   - 当桥接同步检测到新的正式版 `vX.Y.Z`（非 prerelease）发布时，自动扫描此前 `released_in` 属于该版本周期测试版且未处于 `reopened` 的自动驾驶条目：自动在关联 GitHub Issue 回复正式版发布通知、移除 `fixed-in-beta` 并执行 `gh issue close`，同时将群反馈 `FB-N` 正式标记 `fixed_in = vX.Y.Z`。

### FR-07：48 小时质量哨兵、`Slop Meter` 刹车与秒级自动撤回（`v4.0`）

1. **`Slop Meter` 核心健康面板**：
   - 实时计算滚动 7 天指标：
     - `slop_rate_7d`：已发 Beta 条目在 48h 内发生 `reopened` 或关联修复被 Revert 的比例（健康红线 **< 5%**，目标 **< 3%**）；
     - `ci_first_pass_rate_7d`：自动驾驶 PR 首轮 CI 一次全绿率（目标 **≥ 90%**）；
   - `/autopilot` 状态命令直接展示当前健康度指标。
2. **模块级动态熔断（Module Cooldown）**：
   - 若同一功能模块（如 `updater` 外围界面、`clipboard`、`tray`）在 48 小时内累计出现 **≥ 2 次** `reopened` 或严重返工，该模块自动进入 **7 天冷却名单**：期间涉及该模块的条目只允许生成 Draft PR，禁止自动开启合并。
3. **坏测试版秒级自动撤回（Auto-Yank Kill Switch，已拍板全自动）**：
   - **触发条件（全部满足才触发，杜绝误撤回）**：
     1. 当前最新 Beta 由自动驾驶发布且距发布时间在 **48 小时以内**（重点监控前 **6 小时**黄金窗口）；
     2. 在微信反馈群或 GitHub Issues 中，出现 **≥ 2 位不同用户**独立报告更新该版本后发生严重回归（启动失败、闪退、白屏、核心窗口打不开），且经轻量核验模型确认为本次新版本回归而非个例网络问题；
     3. 存在明确可用的上一版健康 Release `latest.json`（且该版本未被标记异常）。
   - **全自动止损动作（幂等，单版本只执行一次）**：
     1. 守护进程严格按浮屿 `updater.md` 标准流程：下载上一健康版本的 `latest.json`，执行 `gh release upload beta-channel latest.json --clobber` 覆盖测试版通道指针（**严禁删除已发 Release 或安装包，严禁改动正式版 `Latest`**）；
     2. 若本机配好官网发布目录，同步刷新官网 `beta` 清单指针（失败则在告警中附一行手动补偿命令）；
     3. 自动将 `autopilot_mode` 从 `beta` / `merge` 降档为 `pr`（冻结后续自动合并与自动发版）；
     4. 立即通过微信私聊 + Bark 高优推送向主人告警：说明触发依据、已回退至哪个健康版本、涉事 PR 列表，并提供 `/恢复beta` 恢复口令；
   - **人工遥控兜底**：新增主人私聊指令 `/撤回beta [目标健康版本号]`，支持主人随时一键手动触发同一套标准撤回动作。

### FR-08：凌晨 03:30 夜间自进化飞轮（`LESSONS.md` + `IMPOSSIBLE.md`，`v2.0` 建档 + `v4.0` 自动夜审）

1. **`TixXin/Fuyu/LESSONS.md`（负反馈防呆规范库）**：
   - `v2.0` 在浮屿仓库根目录建立初始 `LESSONS.md`（控制在精简高信噪比格式，单文件不超过 150 条核心教训）；
   - `v4.0` 守护进程每日凌晨 **03:30** 运行夜审任务：汇总过去 24 小时发生过 `ci_rounds > 0`、审查 `request_changes / reject`、主人 `/别做` `/别合` 或用户 `reopened` 的案例，提炼 0～2 条可机械执行的防错规则（格式：`[领域] 场景 → 根因 → 规则 (Seen N×, YYYY-MM-DD)`），自动开纯文档小 PR 合入 `Fuyu`；
   - **3 次晋升机制**：当某条教训跨不同任务累计达到 `Seen 3×` 时，夜审卡片主动提醒并起草将其升级为对应子目录 `AGENTS.md` 规则或 `scripts/check-*.mjs` 确定性静态检查脚本。
2. **`TixXin/Fuyu/IMPOSSIBLE.md`（能力边界重跑池）**：
   - `v2.0` 在浮屿仓库根目录建立初始 `IMPOSSIBLE.md`；
   - `v4.0` 所有因 `stuck` 或 `ci_gave_up` 未能自动解决的真实条目，自动脱敏沉淀进 `IMPOSSIBLE.md`（记录条目代号、关联 Issue、问题摘要、当时使用的模型版本、卡住的具体门禁/原因）；
   - 提供 CLI 命令 `fuxi-autopilot.py retry-impossible [--limit N]`：每当切换新一代模型（如新版 Gemini / Claude）或升级验证工具链时，一键在无网沙盒内批量重跑验收，实测通过后自动出 PR 并从 `IMPOSSIBLE.md` 移出。

---

## 五、交互指令与配置项规格

### 5.1 主人微信私聊遥控指令扩展

| 指令 | 所属版本 | 作用说明 |
|---|---|---|
| `/autopilot`（或 `/自动驾驶`） | 已有 + 持续增强 | 查看当前模式、今日配额、排队与 PR 状态；`v4.0` 新增展示 `Slop Meter`（7 日重开率、CI 首轮通过率、冷却模块） |
| `/做 <目标> [说明]` / `/别做 <目标>` | 已有 | 兼容 `51` / `FB-51` / `#1234` / `GH-1234` 批准开工或跳过 |
| `/别合 <目标>` | 已有 | 拦截等待静默合并的 PR，若已开 GitHub auto-merge（`v2.0` 增强）则通知 Mac 立即执行 `--disable-auto` |
| `/撤回beta [vX.Y.Z-beta.N]` | `v4.0` 新增 | 手动一键将 `beta-channel` 清单切回指定（或默认上一版）健康版本，并暂停自动发版 |
| `/恢复beta` | `v4.0` 新增 | 解除因异常自动撤回触发的降档冻结，恢复至 `beta` 模式 |

### 5.2 桥接配置项（`/state/settings.json`）规划

在现有 `autopilot_mode`、`autopilot_beta_time`、`autopilot_daily_cap`、`autopilot_github_issues`、`autopilot_beta_notify`、`autopilot_auto_go`、`autopilot_merge_wait`、`autopilot_deny_paths` 基础上，按阶段按需引入最小化开关：

| 配置键 | 引入阶段 | 默认值 | 说明 |
|---|---|---|---|
| `autopilot_gh_author_daily_cap` | `v2.0` | `1` | 单个外部 GitHub 账号每天最多自动进入修复（`work`）的条目数 |
| `autopilot_auto_yank` | `v4.0` | `True` | 检测到新 Beta 多人严重崩溃信号时，是否全自动回滚 `beta-channel` 清单并降档 |
| `autopilot_urgent_beta` | `v4.0` | `True` | `critical` 级别崩溃修复合入 `main` 后是否允许触发加急 Beta 车次 |
| `autopilot_nightly_review_time` | `v4.0` | `"03:30"` | 每日凌晨夜审复盘沉淀 `LESSONS.md` / `IMPOSSIBLE.md` 的触发时间（空串关闭） |

---

## 六、非功能性指标与各版本验收标准（DoD）

| 指标维度 | 当前 `v1.5` | `v2.0` 验收线 | `v3.0` 验收线 | `v4.0` 终极态目标 |
|---|---|---|---|---|
| **自动驾驶 PR 首轮 CI 全绿率** | ~65%（易撞 `pnpm check`） | **≥ 90%** | **≥ 92%** | **≥ 95%** |
| **Bug 修复测试物理证伪覆盖率** | 仅靠 Prompt 软约束 | **100% 机械验红→绿**（除显式 `Manual check`） | 100% + UI 快照比对 | 100% |
| **因 `updateBehind` 或漏 `Release note` 卡死率** | 多 PR 并发易发 | **0 次** | **0 次**（含简单冲突自解） | **0 次** |
| **主人审一张 UI 变更卡片平均耗时** | 需点开 GitHub 看代码 | < 2 分钟 | **< 30 秒**（私聊直接看前后对比图） | **< 15 秒** |
| **7 日重开 / 回滚率（Slop Meter）** | 未统计 | 可观测追踪 | **< 5%** | **稳定 < 3%** |
| **坏 Beta 线上止损时间（MTTR-Yank）** | 人工发现并手敲命令（数小时） | 人工遥控 | 双源清单发布即验 | **< 5 分钟全自动切回健康清单** |
