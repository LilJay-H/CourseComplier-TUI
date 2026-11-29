# 安装外部采集插件

TXT、音视频和标准资源 ZIP 直接进入本地流程，不需要插件。浏览器导出 ZIP 由单独安装的插件解析、下载，TUI 只接收安全摘要和标准包。

## 智云插件

插件和配套浏览器脚本位于独立仓库：https://github.com/Silhouette-my/zhiyun-collector 。新版 `0.3.0.dev3` 使用 `coursecompiler-zhiyun-collector` 作为工具 ID 和可执行文件名；按该仓库说明使用可获得的构建，并从可信渠道核对工具身份及可执行文件 SHA-256。该版本尚未推送或发布。插件不随本仓库 wheel、源码包或启动包分发。

```bash
course-compiler collector-configure \
  --executable /absolute/path/to/coursecompiler-zhiyun-collector \
  --sha256 <trusted-release-sha256> \
  --tool-id coursecompiler-zhiyun-collector \
  --exporter-script /absolute/path/to/zhiyun_exporter.user.js
course-compiler collector-inspect /path/to/browser.zip
```

已安装旧版插件时仍按原清单填写 `handouter-zhiyun-collector` 及对应旧文件名和摘要，无需更改旧制品。

Windows 将可执行路径换成绝对 `.exe` 路径，路径有空格时加引号；参数含义不变。浏览器脚本也可由插件的 `export-script --output <new-path>` 导出，配置中的脚本仅用于提示路径，不会执行它。更新插件后需重新核对摘要并配置。

TUI 中拖入浏览器 ZIP，运行时会展示预检返回的精确媒体域名。按 **Y** 确认后才允许下载；**N / Esc** 保留原 ZIP 并取消。CLI 则先预检，再显式重复传入全部确认域名：

```bash
course-compiler run --asset /path/to/browser.zip \
  --allowed-media-host media.example.edu --agent manual
```

### 协议 2：直接登录、目录浏览与采集（无需浏览器 ZIP）

支持协议 2 的独立插件可显式按 `--protocol-version 2` 注册，并通过站点无关的 CLI 命令完成登录、目录检索、域名预检和标准包下载（产出标准包经完整离线预检后直接交给 `course-compiler run --asset`）：

```bash
course-compiler collector-configure \
  --executable /absolute/path/to/collector-plugin \
  --sha256 <trusted-release-sha256> \
  --tool-id <trusted-tool-id> \
  --protocol-version 2
course-compiler collector-auth status
course-compiler collector-auth login
course-compiler collector-catalog --query "关键词"
course-compiler collector-catalog --parent-id <collection_id>
course-compiler collector-plan <resource_id>
course-compiler collector-collect \
  --plan-id <plan_id> \
  --allowed-media-host media.example.edu \
  --collector-binding <plan_binding> \
  --output /absolute/path/to/new-standard.zip
course-compiler run --asset /absolute/path/to/new-standard.zip --agent manual
```

## 开发者接口与隐私边界

`coursecompiler.external_collector` 通过参数数组启动用户明确配置、摘要固定的外部工具（`<executable> protocol`）。不扫描 EXE，不执行 ZIP 内程序，不拼接 shell。每次进程处理一条有界 NDJSON 请求，支持 `protocol_version: 1` 与 `protocol_version: 2`：

- 协议 1：`identity`、`inspect`、`convert`（面向本地浏览器导出 ZIP）。
- 协议 2：`identity`、`auth_status`、`auth_login`、`auth_logout`、`catalog`、`plan`、`collect`（面向直接目录浏览与采集）。
- 进度仅允许 preparing / downloading / packaging / publishing，最多 1000 帧，每帧最多 16 KiB；错误只映射白名单错误码，失败消息由宿主脱敏，不返回媒体 URL、Cookie 或脚本。

确认绑定工具配置和源 ZIP，变更后必须重新预检。插件负责 HTTPS、固定连接 IP、拒绝跳转和域名检查，宿主不绕过。生成包须通过完整离线标准包预检后才能流式解包（总量 8 GiB，单媒体 7 GiB，仍受本地预算限制），之后沿用转写、规则交接和用户 Agent 流程。插件超时或任务取消会清理子进程树；Windows 使用 Job Object。

原始浏览器 ZIP 只交给本机插件；宿主不读取 `private/source.json`，也不把原 ZIP、签名 URL、Cookie 放进工作区、日志、Agent 交接或成果。原 ZIP 不删除。站点协议与浏览器脚本测试由插件仓库维护；本仓库使用合成外部工具验证宿主契约。
