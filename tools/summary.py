#!/usr/bin/env python3
"""把同步日志变成 Actions 摘要 + 失败计数。

输入：
  --log      sync_upstream.py 的控制台输出（tee 下来的）
  --before   上一轮 state/upstream.json（判断谁是这轮新增/升级）
  --summary  写 markdown 的文件（给 $GITHUB_STEP_SUMMARY 和 issue 正文用）
  --fail     写失败插件数量的文件（给告警步骤用）

只做展示，不影响同步结果。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# 日志行格式："  OK      <id> <version>" / "  REJECT  <id>  <原因>"
LINE = re.compile(r"^ {2}(OK|SKIP|REJECT|FAIL|INFO)\s+(\S+)\s*(.*)$")
HEADER = re.compile(r"可上架 (\d+) 个，跳过/拒绝 (\d+) 个")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", type=Path, required=True)
    ap.add_argument("--before", type=Path)
    ap.add_argument("--summary", type=Path, required=True)
    ap.add_argument("--fail", type=Path, required=True)
    args = ap.parse_args()

    rows: dict[str, list[tuple[str, str]]] = {"OK": [], "SKIP": [], "REJECT": [], "FAIL": [], "INFO": []}
    total_ok = total_other = 0
    for line in args.log.read_text(encoding="utf-8", errors="replace").splitlines():
        m = HEADER.search(line)
        if m:
            total_ok, total_other = int(m.group(1)), int(m.group(2))
            continue
        m = LINE.match(line)
        if m:
            rows[m.group(1)].append((m.group(2), (m.group(3) or "").strip()))

    before: dict = {}
    if args.before and args.before.is_file():
        try:
            before = json.loads(args.before.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            before = {}

    added = [pid for pid, _ in rows["OK"] if pid not in before]
    bumped = [(pid, ver) for pid, ver in rows["OK"]
              if pid in before and before[pid].get("version") != ver]

    lines = [f"## 本次同步：{total_ok} 个上架，{total_other} 个未上架", ""]
    if added:
        lines.append(f"- **新增 {len(added)} 个**：" + "、".join(f"`{p}`" for p in added))
    if bumped:
        lines.append(f"- **升级 {len(bumped)} 个**：" + "、".join(f"`{p}` {v}" for p, v in bumped))
    if not added and not bumped:
        lines.append("- 上架清单与上一轮一致（内容没变就不会产生提交）")

    for key, title in (("REJECT", "未通过校验"), ("FAIL", "抓取失败"), ("SKIP", "跳过"), ("INFO", "提示")):
        if rows[key]:
            lines += ["", f"### {title}（{len(rows[key])}）", ""]
            for pid, why in rows[key]:
                lines.append(f"- `{pid}` — {why[:300]}")

    lines.append("")
    args.summary.write_text("\n".join(lines), encoding="utf-8")
    args.fail.write_text(str(len(rows["REJECT"]) + len(rows["FAIL"])), encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
