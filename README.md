# aiverse-store

AiVerse 的第三方插件商店镜像：同步 [AiCode-Plugins-Store](https://github.com/jieapi/AiCode-Plugins-Store) 与 [Nox-Plugins-Store](https://github.com/xzyy03/Nox-Plugins-Store) 的上游插件，按 AiVerse 的安装规则校验后重新托管，每 6 小时自动跟一次。

## 怎么用

AiVerse → 设置 → 插件 → 商店 → 来源，加一行：

```
https://raw.githubusercontent.com/Spark1210/aiverse-store/main/index.json
```

## 目录

| 路径 | 说明 |
|---|---|
| `index.json` | 生成的商店索引（勿手改） |
| `packages/` | 镜像的插件包，`package_url` 直链指向这里 |
| `icons/` | 镜像的分类图标 |
| `state/upstream.json` | 每个插件的上游来源 / 版本 / sha256 / 是否重打包 |
| `sources.json` | 上游地址、审计级别 |
| `patches.json` | 重打包映射（中文 publisher 等例外） |
| `tools/sync_upstream.py` | 转换器 |
| `tools/audit_plugin.py` | 包审计 |

## 同步规则

- **包内 `plugin.json` 是唯一事实来源**：索引的 `id` / `author` / `repository` / `version` 一律跟着包走，不照抄上游索引（Nox 有一批条目 `repository` 填的是商店仓库，照抄会被 AiVerse 判 `REPOSITORY_MISMATCH`）。
- 同一 id 出现在两个上游时，按语义化版本取高的那份。
- 上游 publisher 必须是 ASCII，否则走 `patches.json` 重打包改名（当前 4 个 `一束挽风.*`）。补丁对每次新下载的上游包重新执行，上游一更新就自动重打包；上游自己合规后补丁自动退役。
- 审计默认 `warn`：可执行产物、路径越界、凭据外传直接拦截；`eval` / `su` / `pm install` 只记警告。要严格模式改 `sources.json` 的 `audit_mode` 为 `strict`。

## 本地跑

```bash
GITHUB_TOKEN=xxx python3 tools/sync_upstream.py --config sources.json --out . \
  --public-base https://raw.githubusercontent.com/Spark1210/aiverse-store/main --dry-run
```

`--dry-run` 只打印榜单，不写盘。

## 版权

包体均来自上游仓库，许可证见各包内 `license`。重打包的条目已在 `description` 里保留原作者署名。
