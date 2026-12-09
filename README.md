# aiverse-store

AiVerse 的第三方插件商店镜像：同步 [AiCode-Plugins-Store](https://github.com/jieapi/AiCode-Plugins-Store)、[Nox-Plugins-Store](https://github.com/xzyy03/Nox-Plugins-Store)、[liulei92/aiverse-plugins](https://github.com/liulei92/aiverse-plugins) 的上游插件，按 AiVerse 的安装规则校验后重新托管，每 6 小时自动跟一次。

当前：上游 68 条记录，去重后 65 个条目，**63 个可安装**（全部通过索引校验、清单校验、包审计与四项一致性检查）。其中 62 个镜像自上游，1 个自托管（`dev.root-bridge`，见 `local/`）。

## 怎么用

AiVerse → 设置 → 插件 → 商店 → 来源，加一行：

```
https://raw.githubusercontent.com/Spark1210/aiverse-store/main/index.json
```

## 目录

| 路径 | 说明 |
|---|---|
| `index.json` | 生成的商店索引（勿手改） |
| `packages/` | 镜像的插件包，`package_url` 直链指向这里；每轮只保留在架版本 |
| `icons/` | 镜像的分类图标 |
| `state/upstream.json` | 每个插件的上游来源 / 版本 / sha256 / 是否重打包 |
| `sources.json` | 上游地址、`public_base`、`audit_mode`、`overrides` |
| `local/index.json` | 自托管插件清单；`local/packages/` 放原始包，`prune.py` 不清这里 |
| `patches.json` | 重打包映射：改 id / publisher / repository 的条目 |
| `tools/sync_upstream.py` | 转换器：拉上游 → 解析包 → 校验 → 重打包 → 写 index |
| `tools/audit_plugin.py` | 包审计：硬拦可执行产物、路径越界、凭据外传 |
| `tools/summary.py` | 生成 Actions 摘要与告警正文 |
| `tools/prune.py` | 按 index 清理残留包与 state 幽灵条目 |

## 同步逻辑

1. 拉三个上游的 `index.json`，逐条解析包：AiCode / liulei92 去自己仓库的 Release 找 `{id}_{version}.zip`，Nox 用 `package_url` 直链。
2. 自托管插件走 `sources.json` 里的 `local` 源：源地址与包地址可以写仓库内相对路径（`local/index.json`、`local/packages/*.zip`），同步时按仓库根解析成本地文件，不依赖 raw 的缓存新鲜度。
3. 按 AiVerse 规则校验 `plugin.json`：未知顶层字段与未实现贡献类型直接拒，`publisher` 必须等于 `id` 首段，`repository` 必须是 github.com，`pluginApi` 范围要含 `1.0.0`。
4. 索引四项（`id`/`author`/`repository`/`version`）**以包内清单为准**，不照抄上游索引——否则安装时会 `REPOSITORY_MISMATCH`。
5. 同一 `id` 出现在多个上游时，取语义化版本最高的那份。
6. 上游 `publisher` 不合规的条目，按 `patches.json` 重打包：改 `id`/`publisher`/`repository`，并把包内写死的旧 `id` 全量替换；补丁每次同步都重新执行，所以上游发新版会自动跟着重打包。
7. 有 `REJECT`/`FAIL` 时开 `sync-alert` issue，内容有变化才追加评论。

## 已被正确拒掉的 3 个

AiVerse 没实现它们要用的能力，镜像救不回来：

- `jieapi.vue-language`：`contributes.languages`
- `arsnyeon.ds-harness-remote`：`executionBackends` / `sessions` / `workflows`，以及未支持的 hook `chat.model.changed`
- `wxichen.imbridge`：包内清单有 AiVerse 不认的顶层字段 `homepage`

## 注意

全量镜像等于把这些插件挂在本仓库名下分发。`audit_mode` 默认 `warn`（`eval`/`su`/`pm install` 之类只记警告），要一刀切把它改成 `strict`，届时网关类插件会大面积被拒。各插件 `license` 不同，镜像保留原 `license` 与 `author`，重打包条目在 `description` 里署名原作者。
