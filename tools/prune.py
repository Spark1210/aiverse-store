#!/usr/bin/env python3
"""按当前 index.json 清理仓库里的残留文件。

同步只增量写文件，上游下架或版本被覆盖后，旧包以及 state 里的旧记录会一直留着：
仓库只增不减，state 也会出现索引里根本不存在的「幽灵条目」，干扰告警时的差异比对。

用法：python3 tools/prune.py <仓库根目录>
"""

import json
import sys
from pathlib import Path


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    index_path = root / "index.json"
    if not index_path.is_file():
        print("缺少 index.json，跳过清理")
        return 0
    plugins = json.loads(index_path.read_text(encoding="utf-8")).get("plugins") or []
    live = {p["id"] for p in plugins}
    keep_zips = {f"{p['id']}_{p['version']}.zip" for p in plugins}
    keep_icons = {p["logo"].rsplit("/", 1)[-1] for p in plugins if p.get("logo")}

    removed = []
    for f in sorted((root / "packages").glob("*.zip")):
        if f.name not in keep_zips:
            f.unlink()
            removed.append(f"packages/{f.name}")
    for f in sorted((root / "icons").glob("*")):
        if f.name not in keep_icons:
            f.unlink()
            removed.append(f"icons/{f.name}")

    state_path = root / "state" / "upstream.json"
    if state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        stale = [k for k in state if k not in live]
        if stale:
            for k in stale:
                state.pop(k)
                removed.append(f"state:{k}")
            state_path.write_text(
                json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8")

    print(f"清理 {len(removed)} 项")
    for r in removed:
        print("  -", r)
    return 0


if __name__ == "__main__":
    sys.exit(main())
