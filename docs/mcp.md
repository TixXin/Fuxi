# 浮汐 MCP server

`scripts/mcp/fuxi_mcp.py`：让本机的 Claude Code 或别的 MCP 客户端直接查浮汐（只用 Python 标准库，stdio 传输）。
连接方式和 `fuxi-fb` 一样：读 `~/.fuxi-agent/.env` 的 `FUXI_API_TOKEN`，走 `com.fuxi.agent` 维护的 `127.0.0.1:18790` 隧道
（`FUXI_REMOTE_URL` / `FUXI_LOCAL_PORT` 可改）。

| 工具 | 做什么 |
|---|---|
| `feedback_list` | 最近几天的群反馈（编号、类别、状态、修复进度、提到次数、标题），可按状态筛 |
| `feedback_show` | 一条反馈的原话、反馈人环境、附件名、关联 issue / PR、自动驾驶分诊结论 |
| `feedback_claim` / `feedback_done` | 认领、结单（和 `fuxi-fb claim` / `done` 一样，只改反馈库里的状态） |
| `autopilot_queue` | 自动驾驶模式、今天开工数和上限、待分诊 / 待修、健康度 |
| `tasks_list` | 后台任务最近的状态 |
| `bridge_health` | 微信在不在线、熔断 / 暂停、版本、回复耗时 |

不提供发微信消息、改设置、合并 PR 这类对外或不可逆的操作：那些只在微信里由主人确认后做。

注册到 Claude Code（用户级，所有项目可用）：

```bash
claude mcp add --scope user fuxi -- python3 ~/Desktop/projects/Fuxi/scripts/mcp/fuxi_mcp.py
```

测试：`python3 -m unittest discover -s scripts/mcp`（`scripts/test.sh` 里也会跑）。
