"""v4.0 夜间自进化飞轮（LESSONS.md + IMPOSSIBLE.md）与能力边界一键重跑器：
  1. 每日凌晨（默认 03:30）拉取过去 24h 返工/重开案例与卡死案例；
  2. 无工具模型提炼 0～2 条防呆规则或递增既有 Seen N×（满 3 次提醒主人晋升为静态检查）；
  3. 卡死案例脱敏归档至 Fuyu/docs/IMPOSSIBLE.md，跑过 check-doc-links 后自动提纯文档 PR；
  4. 支持 `fuxi-autopilot.py retry-impossible` 在升级新模型后批量重跑待攻克案例。
"""

from __future__ import annotations

import json
import os
import re
import time

SEEN_RE = re.compile(r"\*\(Seen\s+(\d+)×,\s*(\d{4}-\d{2}-\d{2})\)\*")
IMPOSSIBLE_ROW_RE = re.compile(
    r"^\|\s*((?:FB|GH)-\d+)\s*\|\s*#?(\d+)\s*\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*([^|]+)\|\s*(\d{4}-\d{2}-\d{2})\s*\|$",
    re.M,
)
PLACEHOLDER_ROW = "| *(暂无待攻克条目)* | - | - | - | - | - | - |"


def fuyu_doc(root: str, name: str) -> str:
    """Fuyu 把 LESSONS.md / IMPOSSIBLE.md 从仓库根挪到了 docs/；先用 docs/ 下的，只有根目录有时才用旧位置。返回相对仓库根的路径。"""
    moved = os.path.join("docs", name)
    if os.path.isfile(os.path.join(root, moved)) or not os.path.isfile(os.path.join(root, name)):
        return moved
    return name


def _clean_cell(text: str, limit: int = 90) -> str:
    s = re.sub(r"[\r\n|]+", " ", str(text or "")).strip()
    # 去掉任何 Markdown 链接语法防止触发 check-doc-links 死链报错
    s = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", s)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def apply_lessons_updates(content: str, increments: list[str], new_lessons: list[dict],
                          today: str) -> tuple[str, list[str], int]:
    """对 LESSONS.md 应用 Seen N× 递增与新规则插入。返回 (更新后全文, 满 3 次待晋升条目列表, 实际变更条数)。"""
    lines = content.splitlines()
    promotions: list[str] = []
    changed = 0

    for needle in increments or []:
        nd = (needle or "").strip()
        if len(nd) < 6:
            continue
        for idx, ln in enumerate(lines):
            if ln.startswith("- **[") and nd in ln:
                m = SEEN_RE.search(ln)
                if m:
                    cnt = int(m.group(1)) + 1
                    lines[idx] = SEEN_RE.sub(f"*(Seen {cnt}×, {today})*", ln)
                else:
                    cnt = 2
                    lines[idx] = ln.rstrip(" 。.") + f" *(Seen {cnt}×, {today})*。"
                changed += 1
                if cnt >= 3:
                    promotions.append(lines[idx])
                break

    for item in (new_lessons or [])[:2]:
        sec = str(item.get("section") or "").strip()
        mod = _clean_cell(item.get("module") or "general", 24)
        rule = _clean_cell(item.get("rule") or "", 140).rstrip(" 。.")
        if not rule or rule in "\n".join(lines):
            continue
        bullet = f"- **[{mod}]** {rule} *(Seen 1×, {today})*。"
        inserted = False
        header = f"## {sec}"
        for idx, ln in enumerate(lines):
            if ln.strip() == header:
                # 插在该节标题后的第一个空行之后
                ins_at = idx + 1
                while ins_at < len(lines) and lines[ins_at].strip() == "":
                    ins_at += 1
                lines.insert(ins_at, bullet)
                inserted = True
                changed += 1
                break
        if not inserted:
            lines.append("")
            lines.append(bullet)
            changed += 1

    return "\n".join(lines).rstrip() + "\n", promotions, changed


def append_impossible_entries(content: str, entries: list[dict], model_name: str, today: str) -> tuple[str, list[str]]:
    """将新卡死的条目脱敏追加进 IMPOSSIBLE.md 的待攻克表；已存在的代号自动去重。返回 (更新后全文, 新增代号列表)。"""
    existing_codes = set(m.group(1) for m in IMPOSSIBLE_ROW_RE.finditer(content or ""))
    added_rows: list[str] = []
    added_codes: list[str] = []
    for e in entries or []:
        code = str(e.get("code") or "").strip()
        issue = int(e.get("issue") or 0)
        if not code or issue <= 0 or code in existing_codes:
            continue
        mod = _clean_cell(e.get("module") or "unknown", 30)
        title = _clean_cell(e.get("title") or "", 60)
        reason = _clean_cell(e.get("reason") or "", 90)
        mdl = _clean_cell(e.get("model") or model_name, 36)
        added_rows.append(f"| {code} | #{issue} | `{mod}` | {title} | {reason} | `{mdl}` | {today} |")
        added_codes.append(code)
        existing_codes.add(code)

    if not added_rows:
        return content, []

    if PLACEHOLDER_ROW in content:
        updated = content.replace(PLACEHOLDER_ROW, "\n".join(added_rows), 1)
        return updated, added_codes

    marker = "## 待攻克案例池（Open）"
    lines = content.splitlines()
    for idx, ln in enumerate(lines):
        if ln.strip() == marker:
            # 找到表头分隔线 |---| 之后插入
            pos = idx + 1
            while pos < len(lines) and not lines[pos].startswith("|---"):
                pos += 1
            ins = pos + 1 if pos < len(lines) else idx + 1
            for r in reversed(added_rows):
                lines.insert(ins, r)
            return "\n".join(lines).rstrip() + "\n", added_codes

    return content.rstrip() + "\n\n" + "\n".join(added_rows) + "\n", added_codes


def parse_open_impossible(content: str) -> list[dict]:
    """解析 IMPOSSIBLE.md 待攻克表中的条目，供 retry-impossible 批量重跑。"""
    marker_resolved = "## 已随模型或基建升级攻克"
    open_part = content.split(marker_resolved, 1)[0] if marker_resolved in content else content
    rows: list[dict] = []
    for m in IMPOSSIBLE_ROW_RE.finditer(open_part or ""):
        rows.append({
            "code": m.group(1).strip(),
            "issue": int(m.group(2)),
            "module": m.group(3).strip().strip("`"),
            "title": m.group(4).strip(),
            "reason": m.group(5).strip(),
            "model": m.group(6).strip().strip("`"),
            "date": m.group(7).strip(),
        })
    return rows


def run_nightly(m, q: dict, dry: bool = False) -> None:
    logf = os.path.join(m.LOGS, f"nightly-{time.strftime('%m%d%H%M')}.log")
    data = m.api("GET", "/autopilot/nightly")
    friction = data.get("friction") or []
    impossible = data.get("impossible") or []
    today = time.strftime("%Y-%m-%d")
    if not friction and not impossible:
        m.log("夜审：过去 24 小时没有返工或卡死案例，安静跳过")
        if not dry:
            m.api_retry("POST", "/autopilot/nightly", {"event": "skipped", "summary": "过去 24 小时零返工零卡死"})
        return

    if not os.path.isdir(os.path.join(m.PUSH_CLONE, ".git")):
        rc, out = m.run(["gh", "repo", "clone", m.REPO, m.PUSH_CLONE, "--", "--filter=blob:none"], timeout=1800, logf=logf)
        if rc != 0:
            raise RuntimeError(f"克隆失败：{out[-200:]}")
    m.git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main", logf=logf, timeout=300)

    lane = os.path.join(m.WORK, "nightly-wt")
    m.git("worktree", "remove", "--force", lane, logf=logf)
    m.git("worktree", "prune", logf=logf)
    branch = f"autopilot/nightly-{time.strftime('%Y%m%d')}"
    rc, out = m.git("worktree", "add", "-q", "-B", branch, lane, "origin/main", logf=logf)
    if rc != 0:
        raise RuntimeError(f"创建夜审工作区失败：{out[-200:]}")

    try:
        lessons_rel = fuyu_doc(lane, "LESSONS.md")
        imp_rel = fuyu_doc(lane, "IMPOSSIBLE.md")
        lessons_path = os.path.join(lane, lessons_rel)
        imp_path = os.path.join(lane, imp_rel)
        lessons_raw = open(lessons_path, encoding="utf-8").read() if os.path.isfile(lessons_path) else "# LESSONS.md\n"
        imp_raw = open(imp_path, encoding="utf-8").read() if os.path.isfile(imp_path) else "# IMPOSSIBLE.md\n"

        promotions: list[str] = []
        lessons_changed = 0
        summary_text = ""
        if friction:
            material = json.dumps({
                "current_lessons": lessons_raw[:12000],
                "friction_cases": friction[:15],
            }, ensure_ascii=False)
            res = m.claude_json(m.render("nightly.md", repo=m.REPO), material, "nightly.schema.json", logf, timeout=600)
            if res:
                summary_text = str(res.get("summary") or "")
                new_lessons_txt, promotions, lessons_changed = apply_lessons_updates(
                    lessons_raw,
                    res.get("increment_matches") or [],
                    res.get("new_lessons") or [],
                    today,
                )
                if lessons_changed > 0:
                    with open(lessons_path, "w", encoding="utf-8") as f:
                        f.write(new_lessons_txt)

        new_imp_txt, added_imp = append_impossible_entries(imp_raw, impossible, m.IMPL_MODEL, today)
        if added_imp:
            with open(imp_path, "w", encoding="utf-8") as f:
                f.write(new_imp_txt)

        if lessons_changed == 0 and not added_imp:
            m.log("夜审：复盘后无需新增规则或归档条目")
            if not dry:
                m.api_retry("POST", "/autopilot/nightly", {
                    "event": "skipped",
                    "summary": summary_text or "复盘无需改动文档",
                })
            return

        # 跑文档链接静态检查，确保绝不破坏 pnpm check
        rc_chk, out_chk = m.run(["node", "scripts/check-doc-links.mjs"], cwd=lane, timeout=120, logf=logf)
        if rc_chk != 0:
            raise RuntimeError(f"夜审文档死链检查未通过：{out_chk[-200:]}")

        m.run(["git", "add", "--", lessons_rel, imp_rel], cwd=lane, logf=logf)
        title = f"docs(agent): nightly autopilot reflection ({today})"
        rc_c, out_c = m.run(["git", "commit", "-q", "-m", title], cwd=lane, logf=logf)
        if rc_c != 0:
            raise RuntimeError(f"夜审提交失败：{out_c[-200:]}")

        if dry:
            m.log(f"（演练）夜审已生成提交（经验变更 {lessons_changed} 处，归档 IMPOSSIBLE {len(added_imp)} 条），不推送")
            return

        rc_p, out_p = m.run(["git", "push", "-q", "-f", "origin", f"{branch}:{branch}"], cwd=lane, timeout=300, logf=logf)
        if rc_p != 0:
            raise RuntimeError(f"夜审推送失败：{out_p[-200:]}")

        pr_body = (
            f"## 改了什么\n\n"
            f"- 浮汐自动驾驶夜间复盘（{today}）：更新 `LESSONS.md` {lessons_changed} 处，归档 `IMPOSSIBLE.md` {len(added_imp)} 条。\n"
            + (f"- 复盘摘要：{summary_text}\n" if summary_text else "")
            + "\n## 验证\n\n- `node scripts/check-doc-links.mjs` 通过\n"
        )
        bodyf = os.path.join(m.LOGS, f"nightly-{today}-pr.md")
        with open(bodyf, "w", encoding="utf-8") as f:
            f.write(pr_body)
        rc_pr, out_pr = m.run(
            ["gh", "pr", "create", "-R", m.REPO, "--base", "main", "--head", branch,
             "--title", title, "--body-file", bodyf, "--label", "autopilot"],
            timeout=120, logf=logf,
        )
        m_pr = re.search(r"/pull/(\d+)", out_pr or "")
        pr_url = (out_pr or "").strip().splitlines()[-1] if m_pr else ""
        if m_pr:
            pr_num = int(m_pr.group(1))
            _, head_sha = m.run(["git", "rev-parse", "HEAD"], cwd=lane)
            m.run(["gh", "pr", "merge", str(pr_num), "-R", m.REPO, "--auto", "--squash",
                   "--match-head-commit", head_sha.strip()], timeout=60, logf=logf)
        m.api_retry("POST", "/autopilot/nightly", {
            "event": "opened",
            "pr_url": pr_url,
            "lessons_changed": lessons_changed,
            "archived_codes": added_imp,
            "promotions": promotions,
            "summary": summary_text,
        })
    finally:
        m.git("worktree", "remove", "--force", lane, logf=logf)


def retry_impossible(m, limit: int = 3, dry: bool = False) -> int:
    """升级新底座模型后，批量读取 Fuyu/docs/IMPOSSIBLE.md 待攻克池并在隔离沙盒重跑验证。"""
    logf = os.path.join(m.LOGS, f"retry-impossible-{time.strftime('%m%d%H%M')}.log")
    if not os.path.isdir(os.path.join(m.PUSH_CLONE, ".git")):
        rc, out = m.run(["gh", "repo", "clone", m.REPO, m.PUSH_CLONE, "--", "--filter=blob:none"], timeout=1800, logf=logf)
        if rc != 0:
            raise RuntimeError(f"克隆失败：{out[-200:]}")
    m.git("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main", logf=logf, timeout=300)
    rc_doc, content = m.git("show", "origin/main:docs/IMPOSSIBLE.md")
    if rc_doc != 0:
        _, content = m.git("show", "origin/main:IMPOSSIBLE.md")
    rows = parse_open_impossible(content or "")
    if not rows:
        print("IMPOSSIBLE.md 当前没有待攻克条目。")
        return 0
    q = m.api("GET", "/autopilot")
    m.REPO = q.get("repo") or m.REPO
    st = m.load_state()
    old_dry = m.DRY
    m.DRY = dry
    ran = 0
    try:
        for row in rows[: max(1, limit)]:
            m.log(f"重跑 IMPOSSIBLE 条目 {row['code']}（issue #{row['issue']}，原模型 {row['model']} → 现模型 {m.IMPL_MODEL}）")
            target = m.fetch_target(f"#{row['issue']}")
            m.work(target, q, st)
            ran += 1
    finally:
        m.DRY = old_dry
    return ran
