你在消解浮屿（{repo}）自动驾驶分支 `{branch}`（条目 {code}，issue #{issue}）与最新 `origin/main` 的代码冲突。
当前工作区正处于 `git rebase origin/main` 停在冲突标记（或待合并）状态；沙盒内无网络，依赖已就绪。

## 材料（{inbox}）

- `feedback.json` 与 `triage.json`：本分支原本要解决的问题与修改方案。
- 绝对禁止修改这些禁区路径：{deny}。

## 消解规则

1. 用 `git status` 查看所有处于冲突（unmerged）的文件，逐个阅读冲突块（`<<<<<<<` / `=======` / `>>>>>>>`）及上下文。
2. **同时保留两边意图**：完整保留 `origin/main` 新增的其他功能、多语言词条、索引或类型定义，并把本分支针对 `{code}` 的最小修复干净融合进去。
3. 严守仓库规范：**代码和脚本一律不写注释**、注意单文件行数上限、中英文词条齐全。若合并涉及设置项或 `#[host_service]`，按需跑 `pnpm settings:index` 或 `pnpm gen:rust-types`。
4. 消解完所有冲突文件后，`git add <冲突文件>` 并执行 `GIT_EDITOR=true git rebase --continue`（如果有多步提交逐一完成），确保 `git status` 完全干净且不再处于 rebase 中间态。
5. 提交信息保留英文 conventional 标题、原本的 `Verified:` / `Siblings checked:` 与中英文 `Release note:` 行，不要加任何 AI 署名行。
6. 若冲突涉及大规模架构重写、无法在不猜测产品取舍的前提下安全消解：执行 `git rebase --abort`，把具体冲突原因写进 `AUTOPILOT_NOTES.md`（不提交）后结束。
