"""浮汐 MCP server：握手、列工具、调工具、出错不崩。不联网。"""

import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fuxi_mcp as fm  # noqa: E402


def fake_api(routes):
    calls = []

    def http(method, path, body):
        calls.append((method, path, body))
        for (m, p), out in routes.items():
            if m == method and path.startswith(p):
                if isinstance(out, Exception):
                    raise out
                return out
        raise RuntimeError(f"浮汐 API 返回 HTTP 404：{path}")
    api = fm.Api(env={"FUXI_API_TOKEN": "t"}, http=http)
    api.calls = calls
    return api


class McpTest(unittest.TestCase):
    def test_handshake_and_list(self):
        api = fake_api({})
        r = fm.handle(api, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(r["result"]["serverInfo"]["name"], "fuxi")
        self.assertIsNone(fm.handle(api, {"jsonrpc": "2.0", "method": "notifications/initialized"}))
        names = [t["name"] for t in fm.handle(api, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
        self.assertIn("feedback_list", names)
        self.assertFalse(any("send" in n or "merge" in n for n in names), "不提供发消息、合并这类对外操作")
        self.assertEqual(fm.handle(api, {"jsonrpc": "2.0", "id": 3, "method": "nope"})["error"]["code"], -32601)

    def test_calls(self):
        api = fake_api({
            ("GET", "/feedback?"): {"brief": "54 条", "items": [{"id": 51, "category_zh": "问题", "status": "known",
                                                              "stage_zh": "已合并", "count": 2, "title": "岛贴不到顶"}]},
            ("GET", "/feedback/51"): {"item": {"id": 51, "title": "岛贴不到顶", "status": "known", "quotes": ["a：x"],
                                               "autopilot": {"stage": "pr", "pr": 1490}, "first_seen": 1.0e9}},
            ("POST", "/feedback/51/claim"): {"item": {"title": "岛贴不到顶"}},
            ("POST", "/feedback/51/release"): {"item": {"status": "known"}},
            ("GET", "/autopilot"): {"mode": "beta", "started_today": 2, "daily_cap": 15, "daily_cap_ample": 30,
                                    "triage": [{"id": 52, "title": "设置打不开"}], "work": []},
        })

        def call(name, args=None):
            r = fm.handle(api, {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                                "params": {"name": name, "arguments": args or {}}})["result"]
            return r["content"][0]["text"], r["isError"]
        text, err = call("feedback_list", {"days": 3, "status": "known"})
        self.assertFalse(err)
        self.assertIn("FB-51 [问题] known/已合并 ×2 岛贴不到顶", text)
        self.assertIn("days=3", api.calls[0][1])
        show = json.loads(call("feedback_show", {"id": "FB-51"})[0])
        self.assertEqual(show["autopilot"], {"stage": "pr", "pr": 1490})
        self.assertEqual(call("feedback_claim", {"id": 51, "force": True})[0], "已认领 FB-51：岛贴不到顶")
        self.assertEqual(api.calls[-1][2]["by"], "claude-code")
        self.assertTrue(api.calls[-1][2]["force"])
        self.assertEqual(call("feedback_release", {"id": 51})[0], "已释放 FB-51：known")
        self.assertIn("今天开工 2/15（额度充足时上限 30）", call("autopilot_queue")[0])
        text, err = call("feedback_show", {"id": "abc"})
        self.assertTrue(err)
        text, err = call("bridge_health")
        self.assertTrue(err, "API 出错变成工具错误，server 不崩")

    def test_stdio_roundtrip(self):
        env = {**os.environ, "FUXI_AGENT_ENV": "/nonexistent", "FUXI_API_TOKEN": "", "FUXI_REMOTE_URL": "http://127.0.0.1:9"}
        lines = [json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}), "not json",
                 json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                             "params": {"name": "bridge_health", "arguments": {}}})]
        p = subprocess.run([sys.executable, fm.__file__], input="\n".join(lines) + "\n", capture_output=True,
                           text=True, env=env, timeout=30)
        outs = [json.loads(x) for x in p.stdout.splitlines()]
        self.assertEqual(outs[0]["result"]["serverInfo"]["name"], "fuxi")
        self.assertEqual(outs[1]["error"]["code"], -32700)
        self.assertIn("FUXI_API_TOKEN", outs[2]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
