<p align="center">
  <img src="assets/icon.png" width="120" height="120" alt="Keyrealm logo">
</p>

# 凭域 Keyrealm 

![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey.svg)
![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)

致力于 **ALL IN ONE** 的本地凭据管理与验证平台。 允许将红队渗透测试中获取的散落在各处的 API Key、云厂商 AK/SK、机器人 Token、邮箱授权码、登录态、SSH 密钥等集中加密保管、便捷验证与快速利用。

数据只存在自己本地机器的程序目录里，不联网同步、不上传云端。

---

## 功能

### 加密存储

- **AES-256-GCM** 字段级加密，密钥由主密码经 **PBKDF2-HMAC-SHA256** 派生，仅存内存。
- 敏感字段与非敏感字段分列存放：列表展示不必解密，同时保证密钥类字段全程不落明文。
- 主密码没有**任何**找回途径（无后门、无恢复码）——详见[安全说明](#安全说明)。

### 主动验证

- **单条 / 批量 / 定时**三种方式。批量验证并发数与请求超时可在对话框里就地调整。
- 定时计划的验证范围可选多种范围，更加自由。
- 校验结果不只是「有效 / 无效」，更有针对专一凭据的特殊标注。
- 验证本质是一次认证尝试：SSH 私钥默认走 PK_OK 查询、RDP 默认只做 NLA，避免建立完整会话；
  密码类验证（SSH / Telnet / FTP）仍会在目标侧留下一次认证记录，无法完全避免。
- 有写副作用或咱无法自动化的类型（如 DuckDNS、Telegram api_id/hash、短信网关）标记为不参与批量验证，只允许手动逐条验证，避免把人工判定的结果刷掉。

### 插件化

- 一个服务一个插件，现目前共有 **72 个插件、12 个类别**（见[支持的服务](#支持的服务)）。
- 插件放在程序目录的 `plugins/` 下，**放入即加载、删除即卸载**，无需安装器；临时停用无需删目录，在界面里禁用即可（状态记在 `plugins/.state.json`）。
- 禁用**不动磁盘目录**：名下凭据照常显示、可编辑、可导出，只是「操作」「验证」置灰、批量验证自动跳过，禁用≠删除，快速找回插件。

### 仪表盘

- **默认首页**：解锁后第一屏是 Vault Core HUD——中央状态环 + 轨道粒子，左右为状态矩阵、
  系统状态，下方是类别 / 分组分布、风险队列、最近验证与后台任务。
- 数据来自一次只读聚合（状态、新鲜度、类别、分组、风险、最近验证、任务、MCP / 代理 / TLS / 匿名模式），
  验证、任务、插件、代理变化会自动刷新；「批量验证」与凭据管理共用同一对话框（勾选范围 / 并发 / 超时）；
  各显示模块可通过「自定义」单独隐藏，偏好保存在本机。
- 零图表依赖：SVG + Canvas，颜色直接取主题令牌，6 套主题自动适配；粒子固定亮度、不闪烁，支持减少动效偏好。

### 凭据操作

部分插件在验证之外还提供操作，随凭据行出现「操作」按钮：

- **对话**：对 LLM 凭据直接发一次简单对话（流式返回）。
- **表单**：带写副作用的操作（如修改 DNS 解析记录、刷新令牌），提交前二次确认。
- **列表**：可下钻的查询，如「云主机实例」「对象存储桶 → 对象浏览」「域名列表 → 解析记录」。
- **SSH 控制台**：对 SSH 凭据打开交互式命令会话（支持 `cd` 等状态；默认采用非交互静默会话，不申请 PTY，自动关闭目标端命令历史；可切换「交互模式（PTY）」），关闭窗口即断开。
- **SSH 文件管理**：通过 SFTP 浏览远程目录，预览 / 编辑文本、预览图片、下载、上传、新建文件 / 文件夹、重命名与删除文件或目录（单文件上限 20MB），会话只认证、不启动 shell。
- **Telnet / RDP / FTP**：主机管理分类下新增三种服务；三者都实际登录校验凭据：Telnet 按常见提示完成登录并确认结果，RDP 使用 CredSSP/NLA（默认不回退完整登录以减少目标侧记录，可在凭据中开启「允许回退完整登录」），FTP / FTPS（显式 / 隐式）验证登录。

没权限的操作会自动隐藏（插件探测该凭据的真实权限），一个都没有时给出说明。

- **去重**：在指定范围内（默认全选）按「插件类型 + 敏感字段值」检测重复凭据；逐组选择保留项，可把其他项的备注 / 描述合并到保留项。

### 代理

- 可维护**多个代理**，设一个全局默认；**每条凭据**可三选一：跟随上层设置 / 指定某个代理 / 直连。解析优先级为 `本条凭据 > 该插件预设 > 所属类别预设 > 全局默认`。
- 代理支持 `http` / `https` / `socks4` / `socks5` / `socks5h`。
- 可把多个已保存代理按顺序组成**代理链**（A → B → C），作为普通代理用于全局、单条凭据或更新；
  程序在本机起 SOCKS5 转发器逐跳建立隧道。代理链成员暂只支持 `http` / `socks4` / `socks5`，
  不支持 HTTPS 代理嵌套。
- 任一代理可一键**对照测试**：同一批探测分别走直连与代理，比对出口 IP 归属与国内外站点可达性，直接给出「代理是否真的生效」的结论。
- 邮箱（SMTP / IMAP）走裸 TCP，不使用 HTTP 代理，会自动改用 SOCKS / HTTP CONNECT 隧道穿出去。

### 备份与恢复

- 导出为单个 JSON 文件：**加密导出**（保留密文）或**明文导出**（可跨主密码导入）。

- 可选「**全部**（凭据 + 分组 + 代理 + 预设 + 定时计划 + 设置 + 保险库 KDF + MCP + 插件启停）」或「仅选中的凭据」。整库档自带盐（salt），文件自包含。

- 导入是**填充式**的：以当前库为蓝本，把备份条目填进去，不删也不覆盖既有数据。
  
  插件不存在或被禁用、含当前插件不认识的字段、缺少必填字段的条目会整条判失败、不写库，并逐条列出原因；
  
  每次导入在 `data/logs/` 下留一份完整导入日志与（有失败时）一份失败日志，结果弹窗里可一键打开便于人工补录。
  
- 换保险库也能还原：在另一台机器 / 新装的 Keyrealm 上导入整库备份时，会再问一次它当时的主密码，并用它 + 文档里的盐派生源密钥解开密文，再以当前库的密钥重新加密写回（当前库自己的盐/校验值不受影响）。

### 其它

- **凭据简易操作、分组管理、6 套界面主题**（3 浅 3 深）、侧边栏与凭据目录树顺序均可拖拽调整。
- **后台任务**：下载 / 打包这类长操作登记为任务，可看进度、可取消，关掉弹窗照常跑；任务记录持久化到 `<data_dir>/tasks.json`，重启后历史仍在（上次没跑完的标为「已中断」）。
- **独立日志页**：级别可调、支持关键词搜索（含 traceback 的整条记录匹配）。
- **单实例**：重复启动不会开出第二个窗口，而是把已运行的拉到前台。
- **桌面 / CLI / Web 三种形态**：同一份程序可用桌面窗口、纯命令行或浏览器操作；CLI 版不带桌面图像层，命令行可直接管理凭据，`--web` 可选启用完整浏览器界面。
- **数据目录可配置**：默认 `<程序入口>/data`；CLI `--data-dir` 或用入口目录 `keyrealm.conf.json` 持久化到任意位置。
- **敏感值预览**（可选，默认开启）：凭据列表 / 去重结果展示脱敏片段；关闭后统一显示 `******`。
- **匿名模式**（可选，默认关闭）：开启后，任何未配置代理的凭据验证与操作都会在发起请求前被拒绝，避免直连暴露真实出口。
- **不锁定**（可选，默认关闭）：开启后不因空闲或重启而锁定，只有手动「立即锁定」才清除密钥；密钥交由系统凭据保护。
- **开机自启动**（默认关闭）：若关闭行为为「后台运行」，登录后静默驻留托盘、不弹出主窗口。
- **跨平台**：Windows 优先，兼容 macOS 与 Linux。

---

## 效果演示

![image-20261025224332989](img/image-20261025224332989.png)

![image-20261015163017704](img/image-20261015163017704.png)

![image-20261015163052544](img/image-20261015163052544.png)

![image-20261015163119165](img/image-20261015163119165.png)

![image-20261015163143274](img/image-20261015163143274.png)

![image-20261015163227247](img/image-20261015163227247.png)

![image-20261015163422850](img/image-20261015163422850.png)

![image-20261015163514281](img/image-20261015163514281.png)

## 支持的服务

| 类别 | 数量 | 服务 |
|---|---:|---|
| LLM 模型 | 20 | OpenAI（含 Codex / ChatGPT 登录态）、Anthropic、Gemini、DeepSeek、Moonshot、智谱 GLM、阿里百炼、火山方舟、文心、MiniMax、NVIDIA、OpenRouter、硅基流动、华为云 MaaS、商汤日日新、小米 MiMo、LiteLLM API、CodeBuddy、兼容接口、New API |
| API 服务 | 8 | Firecrawl、Tavily、秘塔 AI 搜索、Coze（扣子）、Dify、FOFA、Google API、百度 AI 开放平台 |
| 即时通讯 | 10 | 飞书、钉钉、企业微信、Telegram（Bot / api_id+hash）、Discord、QQ 频道机器人、微信 iLink Bot、微信公众号、微信小程序 |
| 云服务商 | 12 | 阿里云、腾讯云、AWS、GCP、华为云、Firebase、京东云、UCloud、百度智能云、火山引擎、天翼云、Cloudflare |
| 对象存储 | 2 | S3 兼容对象存储（MinIO / Ceph 等自建）、匿名对象存储（公开桶检测：匿名列举/读取/写探测） |
| 网盘 | 1 | 百度网盘（access_token；账号信息含容量 / 文件列表 / 搜索 / 详情 / 下载） |
| 域名解析 | 3 | DNSPod、DuckDNS、GoDaddy |
| 开发者平台 | 4 | GitHub、Hugging Face、Weights & Biases、npm |
| 地图 | 3 | 高德地图、百度地图、腾讯地图（腾讯位置服务） |
| 交易所 | 3 | OKX、Binance、国信证券（Skill 网关 / 开放 API） |
| 邮箱 / 短信 | 2 | 通用 SMTP（覆盖 Gmail / QQ / 163 / 126 等）、短信 / 接码网关 |
| 主机管理 | 4 | SSH（密码 / 私钥，私钥默认 PK_OK 静默校验；控制台 + SFTP 文件管理）、Telnet（登录校验）、RDP（NLA/CredSSP 登录校验）、FTP / FTPS（显式 / 隐式，登录验证） |

---

## 下载与安装

### 桌面版

如果你是个人PC本地使用，请选择这个版本。

预编译包采用 **启动器 + onedir** 布局：根目录的 `Keyrealm`（Windows 为 `Keyrealm.exe`）是启动器，
应用本体与全部依赖在 `runtime/` 下。启动时直接加载磁盘文件，不再像单文件包那样每次解压整包，
启动更快。升级时只替换启动器与 `runtime/`，`plugins/`、`data/` 与配置原样保留。

**macOS 桌面版额外生成原生 `Keyrealm.app`**：双击它启动，Dock 图标、菜单栏名称、Cmd+Q 退出、
窗口菜单与点 Dock 唤回都是系统原生行为；标题栏透明、内容铺到 traffic lights 下方，窗口边框与
深色界面贴合。应用本体仍在该 `.app/Contents/Resources/runtime/` 下，`Keyrealm`（外部启动器，
负责 CLI 与更新安装）、`plugins/`、`data/` 仍在 `.app` 外面。

> 请保持目录结构完整；Windows / Linux 不要单独移动启动器或 `runtime/`，macOS 不要单独移动
> `Keyrealm.app` 或删除它的 `Contents/Resources/runtime/`。

#### Windows

从 [Releases](../../releases) 下载对应平台与架构的压缩包，解压后直接运行，双击运行  `Keyrealm.exe` 即可。

发行目录包含启动器 `Keyrealm.exe`、应用本体 `runtime/`、插件 `plugins/` 与运行时数据 `data/`。
请**保持目录结构完整**，不要单独移动启动器或 `runtime/`——启动靠二者配合。

PS：需要 **WebView2 Runtime**（Windows 10/11 通常已内置；若启动时报缺 WebView2，从微软官网安装即可）。

PS：onedir 的 `runtime/_internal/` 目录层级较深，建议解压到**较短**的路径（如 `D:\Keyrealm`），
避免 Windows 的长路径限制导致文件缺失。



#### MacOS

从 [Releases](../../releases) 下载对应平台与架构的压缩包，解压后**双击 `Keyrealm.app`** 启动。
需要命令行 / `--web` 时用同目录的外部启动器：`./Keyrealm --cli status`。

发行目录包含 `Keyrealm.app`、外部启动器 `Keyrealm`、`plugins/` 与运行时数据 `data/`。
`Keyrealm.app` 必须和 `plugins/`、`data/` 放在同一目录下（应用按 `.app` 的父目录找用户内容）。

PS：由于未签名，首次打开会被 Gatekeeper 拦，需要右键 `Keyrealm.app`→「打开」，或在终端对
**解压后的整个目录**执行 `xattr -dr com.apple.quarantine <解压目录>` 放行（`.app/Contents/`
里的文件也要一并清除）。



#### Linux

从 [Releases](../../releases) 下载压缩包，解压后运行包内的 `Keyrealm`，免安装。

由于 Linux 生态的多样性，将预先给出**两种包**，请根据自身情况选择：

| 包                                            | 界面后端                    | 适合的系统                                                   |
| --------------------------------------------- | --------------------------- | ------------------------------------------------------------ |
| `Keyrealm-<版本>-linux-general-<架构>.zip`    | **Qt**（PySide6 自包含）    | **任意发行版**，基线 **glibc ≥ 2.35**（Ubuntu 22.04 / Debian 12 / Fedora 36 及更新）。通用兜底、体积大 |
| `Keyrealm-<版本>-linux-gtk-<系统>-<架构>.zip` | **GTK**（用系统 WebKitGTK） | **仅限构建它的那个发行版**（如 `ubuntu22.04`）。体积小、不依赖 GL |

对于 Linux 系统，我们更推荐自行构建源码运行，以适应各自高度个性化的系统，



### CLI版

如果你想要软件在服务器托管运行，请选择该版本。

同一份程序支持多种运行模式，**不是两个分支**：

- **桌面版**：默认打开窗口；也可用 `--cli` 执行命令，或用 `--web` 启动网页服务。

- **CLI 版**：`Keyrealm-CLI`，默认就是**纯命令行**——执行一条命令、读写本地库、退出。
  
  浏览器界面是显式可选项：加 `--web` 才启动 HTTP 服务。

从 Releases 下载带 `-cli` 后缀的包，解压后运行 `Keyrealm-CLI`（Windows 为 `Keyrealm-CLI.exe`）；
CLI 版同样是「启动器 + `runtime/`」，需要保留同目录的 `runtime/`：

```shell
# ── 命令行（默认，无端口）──
Keyrealm-CLI status                         # 版本 / 初始化 / 插件状态
Keyrealm-CLI init                           # 首次使用：设置主密码
Keyrealm-CLI list                           # 列出凭据
Keyrealm-CLI list --type api_fofa --search 主号
Keyrealm-CLI show 3                         # 敏感字段默认掩码
Keyrealm-CLI show 3 --reveal                # 显示完整值
Keyrealm-CLI add --type api_fofa --name fofa-main -f api_key=xxxx
Keyrealm-CLI update 3 -f notes=备用
Keyrealm-CLI verify --all                   # 任一失败时退出码为 1
Keyrealm-CLI action 3 download_object --param key=path/to/file
Keyrealm-CLI export backup.json             # 默认加密
Keyrealm-CLI import backup.json
Keyrealm-CLI dedupe                         # 扫描重复项
Keyrealm-CLI groups                        # 也可用 plugins / logs / version

# ── MCP（默认不开端口，需显式 start）──
Keyrealm-CLI mcp status                     # 状态、地址、Token 前缀
Keyrealm-CLI mcp start                      # 前台启动（Ctrl+C 停止）
Keyrealm-CLI mcp start --host 127.0.0.1 --port 8765 --new-token
Keyrealm-CLI mcp token                      # 查看前缀；--rotate 轮换并显示新 Token
Keyrealm-CLI mcp permissions                # 工具权限
Keyrealm-CLI mcp permission <工具> on|off

# ── 代理与 TLS ──
Keyrealm-CLI proxy list                     # 代理列表与当前全局代理
Keyrealm-CLI proxy add 本机 socks5://127.0.0.1:1080
Keyrealm-CLI proxy use 本机                 # 设为全局；none = 直连
Keyrealm-CLI proxy test 本机                # 测试连通性（不填则测全局）
Keyrealm-CLI proxy update 本机 --url socks5://127.0.0.1:1081
Keyrealm-CLI proxy rm 本机
Keyrealm-CLI tls show                       # 全局 TLS 版本
Keyrealm-CLI tls set 1.2                    # auto / 1.0 / 1.1 / 1.2 / 1.3
Keyrealm-CLI update 3 --proxy 本机 --tls 1.3   # 单条凭据覆盖
Keyrealm-CLI update 3 --proxy-mode global --tls inherit  # 恢复跟随全局

# ── 自更新（替换的是 -cli 资产）──
Keyrealm-CLI self-update check                   # 检查正式版
Keyrealm-CLI self-update check --test            # 检查测试版（main 分支）
Keyrealm-CLI self-update install                 # 下载并安装，交棒后自动重启
Keyrealm-CLI self-update install --no-restart    # 只替换，不自动重启
Keyrealm-CLI self-update install --test          # 从源码构建测试版
Keyrealm-CLI self-update status                  # 最近一次更新状态
```

自更新会按当前构建选择 `-cli` 资产；`--password`（或 `KEYREALM_MASTER_PASSWORD`）会解锁并
使用已保存的更新访问令牌，也可直接设置环境变量 `KEYREALM_UPDATE_TOKEN`。更新期间会占住
单实例锁，桌面端需先退出；`install` 交棒后本进程退出，由更新进程替换并可自动重启。

```shell
# ── 可选：浏览器界面 ──
Keyrealm-CLI --web                          # 默认 http://127.0.0.1:8766
Keyrealm-CLI --web --no-browser --port 8766 --host 127.0.0.1
Keyrealm-CLI --web --token <固定令牌>       # 默认每次启动随机生成
```

桌面版使用相同命令时加 `--cli` 前缀：`Keyrealm --cli list`、`Keyrealm --cli status`。
桌面版同样支持 `--web` 启动网页服务。



**主密码**：交互终端会提示输入；脚本里推荐用环境变量，避免出现在进程列表：

```shell
export KEYREALM_MASTER_PASSWORD='…'
Keyrealm-CLI --json list
```

也支持 `--password`（注意命令行参数可能被其他用户看到）。`--json` 输出机器可读结果，
适合管道与自动化。

安全提示（仅 `--web`）：默认只监听 `127.0.0.1`，访问地址必须带启动时打印的 `?token=…`。
监听 `0.0.0.0` 时同一网络内的其他设备可访问，请务必使用强令牌并做好网络隔离。按 `Ctrl+C`
停止服务。普通 CLI 命令不监听任何端口。

> CLI 版不包含桌面特有的功能（系统托盘、开机自启、窗口关闭行为、轻量模式）。
> 命令行可直接完成凭据增删改查、验证、插件启停、分组、备份导入导出、去重、日志等常用操作；
> 完整界面（含任务、MCP、定时计划、更新等常驻管理）仍可用可选的 `--web` 浏览器模式。
> 浏览器界面是显式选项，不是 CLI 的默认行为。
>
> `mcp start` 是**前台常驻**命令：会先解锁保险库，然后占住单实例锁运行 MCP，按 `Ctrl+C` 停止；
> 启动时会保存监听地址并写入 `mcp_enabled`，下次桌面/Web 启动会按设置自动恢复 MCP。
> 新 Token 只在创建 / 轮换时显示一次，请立即保存。

完整的命令参考、数据目录优先级与安全说明见 **[CLI / Web / 数据目录](docs/CLI_WEB.md)**。

#### 自定义数据目录

默认数据目录是**程序入口目录下的 `data/`**（数据库、日志、备份、任务记录）。可以改到别处，
桌面版与 CLI 共用同一份配置：

```shell
# 查看当前生效目录、来源（命令行 / 配置文件 / 默认）与配置文件位置
Keyrealm-CLI data-dir show

# 持久化到入口目录的 keyrealm.conf.json，下次启动生效
Keyrealm-CLI data-dir set /mnt/vault-data

# 清除配置，恢复默认目录
Keyrealm-CLI data-dir clear

# 仅本次 CLI 命令使用，不写配置（优先级最高，仅 CLI 支持）
Keyrealm-CLI --data-dir /tmp/alt-data list
```

查找顺序：**CLI `--data-dir`（仅命令行模式，一次性）→ 入口目录 `keyrealm.conf.json` →
默认 `<入口目录>/data`**。配置文件格式：

```json
{
  "data_dir": "/path/to/data"
}
```

- 桌面版直接开窗口时不接受 `--data-dir`（只认配置文件）；桌面版的 `--cli` 模式可以用参数。
- 配置里的相对路径按配置文件所在目录解析；CLI `--data-dir` 的相对路径按当前工作目录解析。
- 插件目录仍然固定在入口目录的 `plugins/`；改变的只有 `data/`（数据库/日志/备份/任务/下载临时文件）。
- 换目录后是一个**新的空保险库**；要沿用原数据，请先把原 `data/` 内容复制过去。



### 通过源码运行

如果你想要进行二次开发，或者release发行版中的版本都和你的机器架构不符合，又或者你想体验最新的测试版，请选择此版本。

基础环境要求：

| 依赖    | 版本  | 说明           |
| ------- | ----- | -------------- |
| Python  | 3.11+ | 后端与打包     |
| Node.js | 18+   | 仅用于构建前端 |

如果需要从源码运行，请参考以下流程：

```shell
git clone https://github.com/YZBRH/keyrealm.git
cd keyrealm

python -m venv .venv
.venv/bin/pip install -r requirements.txt

.venv/bin/python main.py --gui                   # 桌面窗口运行（Linux 默认：有 Qt 用 Qt，没有则退回 GTK）
KEYREALM_GUI=gtk .venv/bin/python main.py --gui  # 指定走系统 GTK 运行
.venv/bin/python main.py --web                   # 浏览器界面运行（会监听端口）
.venv/bin/python main.py --cli status            # 命令行模式运行（无端口）
```

如果你想要把他编译成二进制文件，参考追加执行命令：

```shell
.venv/bin/pip install pyinstaller
.venv/bin/python scripts/build.py --frontend             # 默认打成 Qt 版
.venv/bin/python scripts/build.py --frontend --gui gtk   # 打成 GTK 版
.venv/bin/python scripts/build.py --frontend --cli       # CLI 版（无窗口；命令行操作，可选 --web）
```

如果你是在 Linux 系统上运行的，还需要指定界面后端，它们之间的区别如下：

|              | **Qt**（默认）                                | **GTK**                                                      |
| ------------ | --------------------------------------------- | ------------------------------------------------------------ |
| 装什么       | `pip install "pywebview[pyside6]"`            | 按发行版装系统包（见下）                                     |
| 体积（实测） | 下载 ≈ 253 MB / 装完 ≈ **677 MB**             | 系统侧 ≈ **105 MB**，venv 侧 ≈ 0                             |
| **打包分发** | **自包含**——PyInstaller 把 PySide6 整包收进去 | **可打包**——打成"专项档"（收进系统 gi/WebKit），见 [docs/LINUX_GTK_MATRIX.md](docs/LINUX_GTK_MATRIX.md) |
| 适合         | 打包分发、给谁都能跑                          | 本机跑源码；或只在**同款机器**上分发                         |

详见 [CONTRIBUTING.md](CONTRIBUTING.md)。


---

## 程序更新

### 软件内更新

![image-20261016195757014](img/image-20261016195757014.png)

根据软件内选项选择即可。

将更新渠道设置为"正式版"时，将从 [Releases](../../releases) 中拉取对应架构的最新版本；

将更新渠道设置为"测试版"时，将从仓库当中拉取最新的 commit 并进行源码编译成最新的二进制文件。

如果是从 [Releases](../../releases) 中下载的预编译包运行的，我们推荐后续的所有更新都通过"正式版"方式更新。

> **从 1.4.7 及更早版本升级**：1.5.0 起改为「启动器 + `runtime/`」布局，**不支持 1.4.7 的应用内升级**。
> 请手动下载 1.5.0 的发行包替换程序目录，保留原 `data/`（自定义数据目录则保留该目录与
> `keyrealm.conf.json`）即可。macOS 从旧布局升级到 `Keyrealm.app` 时同理：保留 `plugins/`、`data/`，
> 用新包里的 `Keyrealm.app` + `Keyrealm` 覆盖程序文件。

CLI 版可直接：

```shell
Keyrealm-CLI self-update check      # 检查
Keyrealm-CLI self-update install    # 下载/安装并重启
Keyrealm-CLI self-update status     # 最近一次状态
```

如果 [Releases](../../releases) 中没有对应的预编译包，通过"正式版"渠道更新可能会出问题，欢迎提交 Issue 或 PR 来说明需要支持的更多操作系统版本。

### 软件外更新

如果你通过预编译程序运行的，请优先考虑通过软件内更新。



对于源码运行，只需要拉取最新 commit 提交，然后运行数据库迁移脚本即可（如果有），示例：

```shell
cd keyrealm
git pull

# 如果数据库结构版本有改动，运行对应的一跳迁移脚本（脚本默认只演练，加 --apply 才写库；
# 跑之前请先完全退出应用）
python scripts/migrations/m_1.2.1__to_1.2.2.py --apply

python main.py --gui
```

---

## 快速上手

1. **设置主密码。** 首次启动要求设置主密码——它用于派生加密密钥。
   
   **忘记即无法恢复**，请自行妥善保存。
   
2. **添加凭据。** 在左侧「凭据目录」选一个服务 → 点「添加凭据」→ 按表单填写。
   表单字段由插件声明（如 API Key、Base URL、备注），敏感字段保存前即加密。
   也可以先给某个**类别或插件**设好默认值（Base URL、备注、走哪个代理），新建时自动带出。

3. **验证。** 保存后默认自动验证一次；之后可随时点行内「验证」，或用工具栏的「批量验证」
   勾选多条一起验，或在「任务」页配置定时验证计划。

4. **看结果。** 列表里的「状态」列给出结论，「附加信息」列给出余额 / 套餐 / 使用率 / 账号信息；
   有些凭据行还会出现「操作」按钮，可做验证之外的查询与操作。

---

## MCP支持

Keyrealm 内置一个 **MCP Server**，Agent 可以直接查询、创建、验证凭据，不必把密钥复制到聊天上下文里。

启动方式（任选其一）：

- **桌面 / Web**：在「设置 → MCP 服务」页手动启动服务（默认监听 `127.0.0.1:8765`，仅本机）。
- **CLI**：`Keyrealm-CLI mcp start` 前台启动，`Ctrl+C` 停止；普通 CLI 命令不会自动开端口。

1. 端口被占用时直接报错，不自动换端口。`mcp start --host H --port P` 可持久化新的监听地址。
2. 页面 / `mcp token` 提供访问 Token（Bearer）；`mcp token --rotate` 可轮换。
3. **工具权限默认关闭**，需要在 MCP 设置页逐个开启（CLI：`mcp permission <工具> on`）。
   共 20 个工具：读类默认开，写与高危类默认关（开启前二次确认）。
4. Token 明文**只在创建 / 轮换时展示一次**，数据库只存哈希与前缀，鉴权失败返回 401。
5. CLI 启动 MCP 会先解锁保险库，并占住单实例锁；停止时写入 `mcp_enabled=0`。
   桌面 / Web 下次启动会按 `mcp_enabled` 自动恢复上次的开关状态。

完整接口规范见 [MCP 接口规范](docs/MCP_API.md)。

---

## 安全说明

| 项目 | 做法 |
|---|---|
| 加密算法 | AES-256-GCM（字段级，带认证） |
| 密钥派生 | PBKDF2-HMAC-SHA256，10 万次迭代，随机 16 字节 salt |
| 密钥存放 | 派生密钥只存在内存，锁定时立即清除 |
| 数据位置 | 默认程序目录下的 `data/`；可通过入口目录 `keyrealm.conf.json` 或 CLI `--data-dir` 改到别处。不联网同步、不上传任何第三方 |
| 网络行为 | 仅「验证 / 操作」时按你的配置发起请求；MCP Server 默认不启动、仅监听本机（CLI 需显式 `mcp start`） |
| Web 模式 | 默认只监听 `127.0.0.1`，必须携带启动时生成的 Bearer Token；`--host 0.0.0.0` 时请自行做好网络隔离 |
| 输出净化 | 插件的返回文本与日志会过滤掉回显的敏感字段值 |
| 空闲锁定 | 可选：一段时间无操作后自动清除内存密钥 |

主密码无法找回。加密密钥由主密码派生，没有任何后门或恢复码——丢了主密码就丢了解密能力。

建议定期用「备份」页导出（记得用同一个主密码，或选择明文导出自担风险）。

---

## 常见问题

**Q：忘记主密码了怎么办？**
无法恢复。只能删掉 `data/` 目录重新开始（已加密的数据无法解密）。

**Q：数据存在哪里？怎么整机迁移？**
默认在程序的 `data/` 目录：`credentials.db`（凭据库）、`logs/`（日志）、`tasks.json`（任务记录）、`webview/`（界面偏好）。
可用 `Keyrealm-CLI data-dir show` 查看实际位置；如果配置过自定义目录，迁移时把该目录与入口目录的 `keyrealm.conf.json` 一起拷走。
整机迁移也可以只用「备份」页导出 JSON，粒度更细。

**Q：升级会不会丢数据 / 重置我的插件启用状态？**
不会。升级只替换启动器与 `runtime/`（macOS 是 `Keyrealm.app/Contents/Resources/runtime/`），
以及 `plugins/` 的源码文件；**当前数据目录**（默认 `data/`）原样保留，`plugins/.state.json`
（启用 / 禁用状态）也不会被覆盖。更新期间旧运行时保留为 `runtime.old/`（macOS 在 `.app` 内），
新运行时正常启动后自动清理。

**Q：怎么更新到新版本？**
两种渠道，在「设置 → 更新」里选：
- **正式版**：从 GitHub Release 下载对应平台的预编译包替换当前程序（不编译），更新前会把启动器、
  `plugins/`、`data/` 备份到 `data/backup/`（只留最近一份），数据库结构有变动会逐级自动迁移。
- **测试版**：跟 `main` 最新提交从源码重新构建（本机没有源码会先拉一份到程序目录），如果本机缺少开发环境，运行可能会报错，建议优先选择正式版。

两种更新前都会自动备份；准备完成后会询问是否立即重启，选「稍后」则保留已下载的包 / 已构建的产物，下次更新直接复用、不重复下载或构建。默认开启「自动检测更新」——每次程序启动后会自动查一次，发现新版本弹通知提醒；也可以随时在「设置 → 更新」手动检查。

为了保障数据安全，我们仍建议在自动更新前，再进行一次手动导出备份。

也可以手动从 [Releases](../../releases) 下载压缩包。
详见 [程序内更新](docs/UPDATE.md)。

**Q：某个服务验证失败或有超时，是不是我的 Key 坏了？**
先看是不是网络问题。部分厂商（Telegram、Discord、Hugging Face 等）在国内需要代理才能访问，请在「设置 → 网络与代理」里配好代理，再对该凭据指定出口。

**Q：MCP 服务启动失败？**
多半是端口被占用。到「设置 → MCP 服务」改一个端口再启动（应用不会自动换端口）。

**Q：日志在哪里？**
`<data_dir>/logs/keyrealm.log`（默认 `data/logs/keyrealm.log`，1 MB × 5 轮转），也可以在「日志」页里直接查看与搜索。

**Q：验证会不会产生费用或副作用？**
校验一律使用**只读**接口，不会修改你在厂商侧的任何配置。唯一的例外是插件显式提供、由你**手动点击**的操作（如修改 DNS 记录、刷新登录态令牌）；另有「欠费探测」会额外发一次极小的对话请求（默认关闭，开启时会消耗极少量额度）。

---

## 文档

| 文档 | 内容 |
|---|---|
| [架构设计](docs/ARCHITECTURE.md) | 模块划分、数据流、线程模型、日志与配置 |
| [CLI / Web / 数据目录](docs/CLI_WEB.md) | 三种运行形态、命令参考、数据目录优先级、CLI 自更新与 MCP |
| [前端设计](docs/FRONTEND.md) | 页面结构、交互细节、主题与样式层 |
| [插件开发指南](docs/PLUGIN_GUIDE.md) | 插件结构、`manifest.json`、`plugin.py` 接口、插件清单 |
| [签名器校准证据](docs/SIGNER_CALIBRATION.md) | 五家云厂商签名算法的逐字源码依据（含版本 / commit）与重新校准步骤 |
| [MCP 接口规范](docs/MCP_API.md) | 连接方式、鉴权、全部工具与参数 |
| [数据库设计](docs/DATABASE.md) | 表结构、ER 图、迁移策略 |
| [程序内更新](docs/UPDATE.md) | 两种更新档、应用内 / 命令行更新、备份与回滚、数据库逐级迁移 |
| [更新日志](CHANGELOG.md) | 各版本变更 |

---

## 开发与贡献

构建、打包、插件开发与提交约定见 **[CONTRIBUTING.md](CONTRIBUTING.md)**。

发现问题或想加新插件服务，欢迎提 Issue / PR。

---

## 声明

**本工具仅限合法用途。** 仅可用于你本人拥有、或已从所有者处取得**明确书面授权**的系统与凭据；禁止用于任何未授权目标、账号或系统。

- **凭据来源自负其责**：你对导入本工具的全部凭据之来源合法性与使用权限负全责；作者不参与、不追认、不背书任何凭据的获取行为。
- **联网与第三方条款**：验证 / 操作会以你的凭据向对应厂商发起**真实请求**，可能消耗额度、触发风控或违反该厂商服务条款；部分「操作」带**写副作用**（改 DNS 记录、刷令牌、改写对象存储）；「匿名对象存储」插件会对目标桶发起**匿名列举 / 读取 / 写探测**，仅可用于已获授权目标。使用本工具进行相关操作时视为你已经知晓并同意承担相应风险。
- **数据与暴露面**：主密码**无找回途径**，遗失即永久失去数据；「明文导出」文件含**全部凭据明文**；「MCP 服务」一旦启用，本机任何能访问该端口的程序（含 AI Agent）均可读取整库凭据——均请自行评估并设防。

继续使用即表示你已理解并接受上述条款，以及 [MIT 许可](LICENSE) 的相关条款内容。

---

### 第三方商标

本项目分发的插件图标为**第三方商标图形**，取自各厂商官网、官方品牌资源包、App Store 官方图标与 [Simple Icons](https://simpleicons.org/)（CC0-1.0）、Iconify 的 `thesvg` 集合（MIT）等公开来源，仅用于**标识对应的服务**。

商标归各自权利人所有，本项目与这些厂商**无隶属或背书关系**。

图标的逐个来源与选取标准见 [插件开发指南](docs/PLUGIN_GUIDE.md) 的 logo 小节。



## 404星链计划
<img src="https://github.com/knownsec/404StarLink/raw/master/Images/logo.png" width="30%">

凭域 (keyrealm) 现已加入 [404星链计划](https://github.com/knownsec/404StarLink)