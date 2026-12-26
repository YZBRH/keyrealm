# Keyrealm 插件能力与操作审计

- 日期：2026-12-12（2026-12-15 复核更新；2026-12-18 补充 Gitee / Cursor / Cloudflare Tunnel 的真实校验与只读操作；2026-12-18 追加 OpenCode Console（`llm_opencode` 1.0.0）；2026-12-26 追加 6 个官方站点 LLM 插件；2026-12-27 CommandCode 1.1.0 增加额度/账号信息操作；2026-12-27 移除已停服的百度文心 `llm_wenxin`；2026-12-27 追加 9Router（`llm_9router` 1.0.1））
- 仓库：`/home/kali/vibecoding/Keyrealm`
- 范围：`plugins/` 下全部 `manifest.json` 与各 `plugin.py` 的 `actions()` / `run_action()`

## 一、范围与方法

1. 扫描 `plugins/` 下全部 84 个插件的 `manifest.json`，共 12 个类别（api、cloud、dev、dns、exchange、im、llm、mail、map、netdisk、remote、storage）。
2. 按框架的加载方式（插件目录 + 类别父目录临时加入 `sys.path`）动态导入每个 `plugin.py`，构造覆盖全部字段的 dummy data，并枚举所有 `select` 选项，调用 `actions(data)` 取并集；再逐项核对 `run_action()` 的 `id` 分支。
3. 操作名从源码 `actions()` 真实返回中提取（不是从文档转抄）；条件性操作在表内注明触发条件。
4. 统计口径：同一插件内因模式互斥而不会同时出现的操作也分别列出（如百度 AI 新旧平台、钉钉/企业微信应用态与 Webhook、OpenAI API Key 与 ChatGPT 登录态）。

## 二、总结

- 共 **84 个插件 / 12 个类别**；**82 个插件有操作**，操作声明合计 **238 条**（含互斥模式）。
- 2026-12-18：Gitee / Cursor / Cloudflare Tunnel 三个插件补充真实校验与只读操作（共 9 条：Gitee 4、Cursor 4、Cloudflare Tunnel 1），有操作插件数 72 → 75，操作总数 220 → 230；其中 Cloudflare Tunnel 声明 `batch_verify: false`，仅支持手动单条验证。同日后续调整：Cursor 移入 LLM 模型类别（3.7，`credential_type` 不变）；Gitee 增补 `download_repo` 打包下载（1.2.0）；Cloudflare Tunnel 改为原生边缘握手校验、不再依赖 cloudflared 二进制（1.2.0）。
- 2026-12-18 后续新增 OpenCode Console（`llm_opencode` 1.0.0）LLM 插件，提供简单对话操作（`chat`）；有操作插件数 75 → 76，操作总数 230 → 231，LLM 分类 21 → 22 插件 / 26 → 27 条操作。Go 端点的 `x-opencode-session` 会话头由插件自动附带。
- 2026-12-26 新增 6 个 LLM 专用插件（`llm_qianfan`、`llm_mistral`、`llm_baichuan`、`llm_antling`、`llm_tencent_maas`、`llm_commandcode`，均 1.0.0），均提供 `chat`（简单对话）；有操作插件数 76 → 82，操作总数 231 → 237，LLM 分类 22 → 28 插件 / 27 → 33 条操作。2026-12-27 `llm_commandcode` 升至 1.1.0，新增只读 `account_info`（获取账号信息），操作总数 237 → 238，LLM 分类操作 33 → 34。2026-12-27 移除百度文心旧版插件 `llm_wenxin`（旧版模型服务 V1 接口已由百度千帆官方于 2026-08-31 下线，Keyrealm 同步停止支持），有操作插件 82 → 81，操作总数 238 → 237，LLM 分类 28 → 27 插件 / 34 → 33 条操作。2026-12-27 新增 9Router 专用 LLM 插件（`llm_9router`，提供 `chat`；1.0.1 移除网关版本查询展示），有操作插件 81 → 82，操作总数 237 → 238，LLM 分类 27 → 28 插件 / 33 → 34 条操作。
- 上一轮（1.8.0）新增 **3 个服务**：
  1. 百度智能云千帆 v2（`api_baidu_ai` 增加 `bce_v3` 认证模式与「模型列表」）
  2. Langfuse（`api_langfuse`）
  3. TikHub（`api_tikhub`）
- **2 个插件未提供操作**（`actions()` 未定义，按钮置灰）：
  - `api/google_api_credentials`：API Key 与 OAuth 客户端密钥是应用级密钥，没有可枚举资源，也没有除「验证本身」之外的只读查询端点；强行做列表/读取只会产生假操作。
  - `remote/rdp`：RDP 没有无副作用的读接口；任何操作都是登录尝试，会在目标侧留下认证记录，因此只做凭据验证，不提供操作。

## 三、按类别操作清单

> 格式：`操作 id`（中文名）。标「写操作」的会修改远端数据或发送消息；标「需…」的是 `actions()` 的触发条件。

### 3.1 API 服务（10 个插件 / 27 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| 百度 AI 开放平台（`api_baidu_ai`） | 1.2.3 | `probe_permissions`（权限枚举）；`list_face_groups`（人脸库分组列表）；`list_face_users`（人脸库成员列表）；`refresh_access_token`（用 AK/SK 换取新 access_token）；`list_models`（模型列表，仅 `bce_v3` 模式） |
| 字节扣子 Coze（`api_coze`） | 1.1.1 | `workspaces`（查看工作区）；`list_bots`（Bot 列表）；`bot_detail`（Bot 详情） |
| Dify（`api_dify`） | 1.0.1 | `app_info`（应用信息）；`app_parameters`（应用参数）；`chat`（对话）；`run_workflow`（运行工作流） |
| Firecrawl（`api_firecrawl`） | 1.2.1 | `scrape`（抓取网页）；`map`（站点地图）；`search`（搜索） |
| FOFA（`api_fofa`） | 1.1.0 | `account_info`（账号信息）；`search`（资产搜索） |
| Google API（`google_api_credentials`） | 1.0.2 | 无操作（原因见「总结」） |
| Langfuse（`api_langfuse`） | 1.0.1 | `list_projects`（项目列表）；`list_observations`（最近观测数据）；`list_scores`（scores 列表） |
| 秘塔 AI 搜索（`api_metaso`） | 1.0.3 | `search`（搜索）；`read`（网页解析） |
| Tavily（`api_tavily`） | 1.2.0 | `search`（执行搜索）；`extract`（网页抽取）；`map`（站点地图） |
| TikHub（`api_tikhub`） | 1.0.3 | `user_info`（当前用户信息）；`video_detail`（作品详情） |

### 3.2 云服务商（13 个插件 / 61 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| 阿里云（`cloud_aliyun`） | 1.1.7 | `whoami`（查看调用者身份）；`list_regions`（地域列表）；`list_instances`（云主机实例列表）；`list_buckets`（对象存储桶列表）；`list_objects`（对象浏览）；`download_object`（下载对象）；`download_prefix`（打包下载（zip）） |
| AWS（`cloud_aws`） | 1.0.7 | `whoami`（查看调用者身份）；`list_regions`（区域列表）；`list_instances`（云主机实例列表）；`list_buckets`（对象存储桶列表）；`list_objects`（对象浏览）；`download_object`（下载对象）；`download_prefix`（打包下载（zip）） |
| 百度智能云（`cloud_baiducloud`） | 1.0.2 | `list_users`（IAM 子用户列表）；`list_groups`（IAM 用户组列表）；`list_roles`（IAM 角色列表）；`list_policies`（IAM 权限策略列表）；`list_buckets`（BOS 存储桶列表）；`list_objects`（BOS 对象浏览） |
| Cloudflare（`cloud_cloudflare`） | 1.0.2 | `list_zones`（站点列表）；`list_dns_records`（DNS 记录）；`set_dns_record`（新增 / 修改 DNS 记录，写操作） |
| Cloudflare Tunnel（`cloud_cloudflare_tunnel`） | 1.2.1 | `probe`（注册探测，原生边缘握手校验；`batch_verify: false` 仅手动单条验证） |
| 天翼云（`cloud_ctyun`） | 1.0.4 | `list_regions`（地域列表） |
| Firebase 管理密钥（`firebase_admin`） | 1.1.0 | `details`（获取详细信息）；`list_apps`（应用列表） |
| GCP 服务账号（`cloud_gcp`） | 1.2.0 | `list_projects`（项目列表）；`list_buckets`（存储桶列表）；`list_instances`（云主机列表）；`list_service_accounts`（服务账号列表） |
| 华为云（`cloud_huaweicloud`） | 1.0.7 | `whoami`（查看调用者身份）；`list_regions`（区域列表）；`list_instances`（云主机实例列表）；`list_buckets`（对象存储桶列表）；`list_objects`（对象浏览）；`download_object`（下载对象）；`download_prefix`（打包下载（zip）） |
| 京东云（`cloud_jdcloud`） | 1.0.2 | `whoami`（查看调用者身份）；`list_access_keys`（AccessKey 列表）；`list_regions`（地域与可用区）；`list_instances`（云主机实例列表）；`list_disks`（云硬盘列表） |
| 腾讯云（`cloud_tencentcloud`） | 1.1.7 | `whoami`（查看调用者身份）；`list_regions`（地域列表）；`list_instances`（云主机实例列表）；`list_buckets`（对象存储桶列表）；`list_objects`（对象浏览）；`download_object`（下载对象）；`download_prefix`（打包下载（zip）） |
| UCloud（`cloud_ucloud`） | 1.0.0 | `whoami`（账号信息）；`list_regions`（地域列表）；`list_projects`（项目列表）；`list_hosts`（云主机列表）；`list_eips`（弹性 IP 列表）；`list_firewalls`（防火墙列表） |
| 火山引擎（`cloud_volcengine`） | 1.1.1 | `whoami`（账号信息）；`list_regions`（地域列表）；`list_zones`（可用区列表）；`list_instances`（云服务器列表）；`list_images`（镜像列表） |

### 3.3 开发者平台（5 个插件 / 19 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| Gitee（`dev_gitee`） | 1.2.0 | `account_info`（账号信息）；`list_repos`（我的仓库）；`repo_detail`（仓库详情）；`list_issues`（Issue 列表）；`download_repo`（打包下载） |
| GitHub（`dev_github`） | 1.0.2 | `account_info`（账号信息）；`list_repos`（我的仓库）；`repo_detail`（仓库详情）；`download_repo`（打包下载） |
| HuggingFace（`dev_huggingface`） | 1.1.0 | `account_info`（查看账号信息）；`my_models`（我的模型）；`my_datasets`（我的数据集）；`my_spaces`（我的 Spaces）；`search_models`（模型搜索） |
| npm（`dev_npm`） | 1.1.0 | `whoami`（当前用户）；`list_tokens`（访问令牌列表）；`user_profile`（用户资料） |
| Weights & Biases（`dev_wandb`） | 1.1.1 | `account_info`（查看账号信息）；`list_projects`（项目列表） |

### 3.4 域名解析（3 个插件 / 11 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| DNSPod（`dns_dnspod`） | 1.0.1 | `list_domains`（域名列表）；`list_records`（解析记录）；`add_record`（新增解析，写操作）；`edit_record`（修改解析，写操作） |
| DuckDNS（`dns_duckdns`） | 1.0.1 | `view_records`（当前解析）；`update_record`（更新解析，写操作）；`clear_txt`（清除 TXT，写操作） |
| GoDaddy（`dns_godaddy`） | 1.0.5 | `list_domains`（域名列表）；`list_records`（解析记录）；`add_record`（新增解析，写操作）；`edit_record`（修改解析，写操作） |

### 3.5 交易所（3 个插件 / 10 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| Binance（`exchange_binance`） | 1.1.0 | `account`（查看账户信息）；`spot_balance`（查看现货余额）；`open_orders`（查看未成交订单）；`server_time`（查看交易所时间） |
| 国信证券（`exchange_guosen`） | 1.1.2 | `quote`（查询实时行情）；`market_rank`（查看涨跌幅排名） |
| OKX（`exchange_okx`） | 1.1.1 | `balance`（查看账户余额）；`positions`（查看持仓）；`pending_orders`（查看未成交订单）；`account_config`（查看账户配置） |

### 3.6 即时通讯（10 个插件 / 33 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| 钉钉（`im_dingtalk`） | 1.1.2 | 应用态：`token`（调用凭据）；`departments`（部门列表）；`users`（成员列表）。Webhook 模式：`webhook_send`（发送文本消息，写操作） |
| Discord Webhook（`im_discord`） | 1.1.0 | `webhook_info`（查看 Webhook 信息）；`send_message`（发送消息，写操作） |
| 飞书（`im_feishu`） | 1.0.1 | `app_info`（账号与权限）；`bot_info`（机器人信息）；`user_detail`（查询通讯录用户）；`list_chats`（群组列表）；`list_wikis`（知识库）；`list_docs`（云文档） |
| QQ 频道机器人（`im_qq_bot`） | 1.1.0 | `guilds`（频道列表）；`channels`（子频道列表）；`send_message`（发送频道消息，写操作） |
| Telegram Bot（`im_telegram`） | 1.1.0 | `bot_info`（查看机器人信息）；`webhook_info`（查看 Webhook 信息）；`send_message`（发送消息，写操作） |
| Telegram API ID / Hash（`im_telegram_apihash`） | 1.1.0 | `session_info`（查看会话信息，需填 session_string） |
| 微信 iLink Bot（`im_wechat_ilink`） | 1.0.3 | `messages`（拉取消息）；`download`（下载附件） |
| 微信小程序（`im_wechat_miniprogram`） | 1.0.1 | `token`（获取调用凭据）；`basicinfo`（小程序基础信息）；`quota`（接口调用配额） |
| 微信公众号（`im_wechat_mp`） | 1.0.1 | `token`（获取调用凭据）；`users`（关注者列表）；`quota`（接口调用配额） |
| 企业微信（`im_wecom`） | 1.1.3 | 应用态：`token`（获取调用凭据）；`departments`（部门列表）；`users`（成员列表）；`follow_users`（客户联系成员）；`external_contacts`（成员的外部联系人）。Webhook 模式：`webhook_send`（发送文本消息，写操作） |

### 3.7 LLM 模型（28 个插件 / 34 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| Anthropic（`llm_anthropic`） | 1.0.9 | `chat`（简单对话） |
| 火山方舟（`llm_ark`） | 1.1.10 | `chat`（简单对话） |
| 腾讯 CodeBuddy（`llm_codebuddy`） | 1.0.12 | `token_info`（登录态信息，需 access_token） |
| 阿里云百炼 DashScope（`llm_dashscope`） | 1.1.9 | `chat`（简单对话） |
| DeepSeek（`llm_deepseek`） | 1.0.10 | `chat`（简单对话） |
| Google Gemini（`llm_gemini`） | 1.1.11 | `chat`（简单对话） |
| 智谱 GLM（`llm_glm`） | 1.3.12 | `chat`（简单对话） |
| 华为云 ModelArts MaaS（`llm_huawei_maas`） | 1.0.9 | `chat`（简单对话） |
| LiteLLM API（`llm_litellm`） | 1.0.10 | `chat`（简单对话） |
| 小米 MiMo（`llm_mimo`） | 1.1.10 | `chat`（简单对话） |
| MiniMax（`llm_minimax`） | 1.1.11 | `chat`（简单对话） |
| 月之暗面 Moonshot（`llm_moonshot`） | 1.1.1 | `chat`（简单对话）；Kimi Coding：`account_info`（获取账号信息） |
| New API（`llm_newapi`） | 1.1.10 | `chat`（简单对话） |
| NVIDIA NIM（`llm_nvidia`） | 1.1.9 | `chat`（简单对话） |
| OpenAI（`llm_openai`） | 1.0.14 | API Key 模式：`chat`（简单对话）。ChatGPT 登录态：`chat`（简单对话）；`token_info`（登录态详情）；`refresh`（刷新 access_token，需 refresh_token） |
| OpenCode Console（`llm_opencode`） | 1.0.0 | `chat`（简单对话） |
| 百度千帆（`llm_qianfan`） | 1.0.0 | `chat`（简单对话） |
| Mistral AI（`llm_mistral`） | 1.0.0 | `chat`（简单对话） |
| 百川智能（`llm_baichuan`） | 1.0.0 | `chat`（简单对话） |
| Ant Ling（`llm_antling`） | 1.0.0 | `chat`（简单对话） |
| 腾讯 MaaS TokenHub（`llm_tencent_maas`） | 1.0.0 | `chat`（简单对话） |
| CommandCode（`llm_commandcode`） | 1.1.0 | `chat`（简单对话）；`account_info`（获取账号信息） |
| 9Router（`llm_9router`） | 1.0.1 | `chat`（简单对话） |
| 兼容接口（`llm_openai_compatible`） | 1.2.10 | `chat`（简单对话） |
| OpenRouter（`llm_openrouter`） | 1.0.14 | `chat`（简单对话） |
| 商汤 SenseNova（`llm_sensenova`） | 1.0.9 | `chat`（简单对话） |
| 硅基流动 SiliconFlow（`llm_siliconflow`） | 1.0.9 | `chat`（简单对话） |
| Cursor（`api_cursor`） | 1.1.0 | `account_info`（账号信息）；`list_models`（模型列表）；`list_agents`（云智能体）；`get_agent`（智能体详情） |

### 3.8 邮箱 / 短信（2 个插件 / 4 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| 短信服务商（`sms_gateway`） | 1.1.5 | `account_info`（查看账户 / 余额，仅对支持只读余额接口的厂商） |
| 通用 SMTP 邮箱（`mail_smtp`） | 1.2.1 | `inbox`（查看收件箱）；`read_mail`（看正文）；`send_mail`（发送邮件，写操作） |

### 3.9 地图（3 个插件 / 21 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| 高德地图（`map_amap`） | 1.2.1 | `geocode`（地理编码）；`regeo`（逆地理编码）；`district`（行政区划）；`weather`（实况天气）；`forecast`（预报天气）；`ip`（IP 定位）；`distance`（距离测量） |
| 百度地图（`map_baidu`） | 1.1.1 | `geocode`（地理编码）；`regeo`（逆地理编码）；`place`（地点检索）；`ip`（IP 定位）；`weather`（实况天气）；`forecast`（预报天气） |
| 腾讯地图（`map_tencent`） | 1.1.1 | `geocode`（地理编码）；`regeo`（逆地址解析）；`place`（地点搜索）；`district`（行政区划）；`distance`（距离计算）；`ip`（IP 定位）；`weather`（实况天气）；`forecast`（预报天气） |

### 3.10 网盘（1 个插件 / 5 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| 百度网盘（`netdisk_baidu`） | 1.1.1 | `uinfo`（账号信息）；`list_files`（文件列表）；`search`（文件搜索）；`file_meta`（文件详情）；`download`（下载文件） |

### 3.11 主机管理（4 个插件 / 5 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| FTP（`remote_ftp`） | 1.2.0 | `list_dir`（目录浏览）；`download`（下载文件） |
| RDP（`remote_rdp`） | 1.1.1 | 无操作（原因见「总结」） |
| SSH（`remote_ssh`） | 1.0.0 | `console`（SSH 控制台）；`files`（文件管理） |
| Telnet（`remote_telnet`） | 1.2.0 | `banner`（Banner） |

### 3.12 对象存储（2 个插件 / 8 条操作）

| 插件（credential_type） | 版本 | 操作 id（中文名） |
|---|---|---|
| 匿名对象存储（`storage_anon`） | 1.0.13 | `list_objects`（匿名浏览对象）；`download_object`（匿名下载对象）；`download_prefix`（匿名打包下载（zip））；`write_probe`（匿名写探测，写操作） |
| S3 兼容存储（`storage_s3`） | 1.0.10 | `list_buckets`（对象存储桶列表）；`list_objects`（对象浏览）；`download_object`（下载对象）；`download_prefix`（打包下载（zip）） |

## 四、新增服务详情

### 4.1 百度智能云千帆 v2（`api_baidu_ai` 1.2.3，`bce_v3` 扩展）

- **新增字段**：`auth_mode` 增加选项 `bce_v3`（千帆 v2 API Key）；`bce_v3_token`（password，sensitive，`show_if auth_mode=bce_v3`，形如 `bce-v3/ALTAK-...`）；`base_url` 增加「千帆 v2 · `https://qianfan.baidubce.com`」预设，留空时按密钥种类自动选默认域名。
- **验证端点**：`GET {base}/v2/models`，请求头 `Authorization: Bearer <bce_v3_token>`。
- **判定口径**：HTTP 200 且 `data` 为列表 → valid；401 → invalid；403 仅当响应明确含鉴权失败短语（如 `InvalidAccessKeyId`、`invalid access key`、`invalid credential`、`signature mismatch`）才 invalid，其余 403（如 `AccessDenied`）→ error（不判 valid、不判 restricted，也不给 account_info）——千帆 `/v2/models` 对无效/缺失 Bearer 同样返回 403 `AccessDenied`，故 403 本身不构成鉴权证据；429 / 5xx / 其他状态 → error；200 但解析不出模型列表 → error（不判绿）。
- **操作**：`list_models`（模型列表，只读）；老平台模式仍保留 `probe_permissions`、`list_face_groups`、`list_face_users`、`refresh_access_token`。
- **测试情况**：离线单测 `tests/test_baidu_ai_bce_v3.py`（约 21 项，FakeClient 不联网）。live 实测 2 把真实 bce-v3 Key：一把 valid（`list_models` 返回 30 个模型），一把 error（403 `AccessDenied`，无法判定鉴权），均未被误判为 invalid。

### 4.2 Langfuse（`api_langfuse` 1.0.1）

- **字段**：`host`（url，默认 `https://cloud.langfuse.com`，预设欧洲 / 美国 / 日本 Cloud，可填自建实例根地址）；`public_key`（text，必填，`pk-lf-...`）；`secret_key`（password，必填，sensitive，`sk-lf-...`）；`notes`。
- **鉴权**：HTTP Basic，用户名 Public Key、密码 Secret Key。
- **验证端点**：`GET {host}/api/public/projects`。
- **判定口径**：200 且响应是 JSON 对象、`data` 为列表 → valid（可展示项目名）；401 → invalid；403 先要求可解析的非空 JSON 错误体：是 → restricted（已认证但无权访问该项目），空体 / HTML / 非 JSON → error（可能被 WAF/门户拦截）；404 → error（地址错误或未启用 Public API）；200 但非 Langfuse 格式 → error（防止 SPA catch-all 的 200 HTML 造成假绿）；其他 → error。操作层与 verify 同口径。
- **操作**：`list_projects`（`/api/public/projects`）、`list_observations`（`/api/public/v2/observations`）、`list_scores`（`/api/public/v3/scores`），全部只读。
- **测试情况**：离线单测 `tests/test_langfuse_plugin.py`（约 27 项）。live 实测：真实 pk/sk 判 valid（项目 `customer-service-test`），三个操作均返回 200；错误 Secret Key live 判 invalid（HTTP 401）。

### 4.3 TikHub（`api_tikhub` 1.0.3）

- **字段**：`base_url`（url，默认 `https://api.tikhub.io`）；`api_key`（password，必填，sensitive）；`notes`。
- **验证端点**：`GET /api/v1/tikhub/user/get_user_info`，请求头 `Authorization: Bearer <api_key>`。
- **判定口径**：HTTP 200 且业务码 `code == 200` → valid（附带余额 USD / 邮箱）；401/403 先要求可解析的非空 JSON 错误体（空体 / HTML / 非 JSON → error，可能被 WAF/门户拦截）；JSON 中权限 / 作用域措辞 → restricted，明确指向 API Key 无效 / 过期 → invalid，其余 → error（不再无证据兜底 restricted）；**402 或响应明确提示余额不足 / 欠费 → valid**（欠费不等于凭据失效，原因写入 message）；其他 → error。操作层与 verify 同口径。
- **操作**：`user_info`（当前用户信息，同一端点）；`video_detail`（作品详情，按作品 ID 走 `/api/v1/tiktok/app/v3/fetch_one_video`，按分享链接走 `.../fetch_one_video_by_share_url`）。两者均只读，但按调用计费。
- **测试情况**：离线单测 `tests/test_tikhub_plugin.py`（约 43 项）。live 实测无效 Key：verify 判 invalid（HTTP 401），`user_info` 操作返回「鉴权失败：API Key 无效」。有效 Key 未反复 live 调用（按调用计费），以单测 + 官方契约核对；`video_detail` 官方明确按次扣费，未做 live。

### 4.4 Gitee / Cursor / Cloudflare Tunnel（2026-12-18 补充）

- **Gitee（`dev_gitee` 1.2.0）**：验证走真实联网 `GET /api/v5/user?access_token=...`，200 且含 `login` / `id` 才判 `valid`，并回填账号名 / 昵称 / 用户 ID；401/403 仅按明确凭据无效证据判定（403 权限不足判 `restricted`，裸 401/403 与 5xx 均判 `error`），错误正文令牌脱敏。只读操作：`account_info`（`GET /api/v5/user`）、`list_repos`（`GET /api/v5/user/repos`，支持 `page` / `per_page` 分页）、`repo_detail`（`GET /api/v5/repos/{owner}/{repo}`）、`list_issues`（`GET /api/v5/repos/{owner}/{repo}/issues`）、`download_repo`（`GET /api/v5/repos/{owner}/{repo}/zip[/ref]`，流式另存为 zip 归档，404/403 脱敏报错）。离线单测 `tests/test_gitee_plugin.py`（20 项，FakeClient / FakeStreamResponse）；live 实测有效令牌判 `valid`，只读操作均返回 200 并可正常渲染。
- **Cursor（`api_cursor` 1.1.0）**：验证走真实验证 `GET {base_url}/v0/me`（`Authorization: Bearer`），按实际回包识别 `userEmail` / `apiKeyName`（兼容 `userId` / 姓名 / `email` 等字段），通过后展示邮箱 / Key 名称 / 用户 ID；401/403 按明确证据口径判定。只读操作：`account_info`（`GET /v0/me`）、`list_models`（`GET /v0/models`）、`list_agents`（`GET /v0/agents`，支持 `limit` / `cursor`）、`get_agent`（`GET /v0/agents/{id}`）。端点来自 Cursor Cloud Agents API（v0 legacy）并用真实 Key 核对：`/v0/me`、`/v0/models`、`/v0/agents`、`/v0/agents/{id}` 均返回 200；离线单测 `tests/test_cursor_plugin.py`（18 项，FakeClient）。
- **Cloudflare Tunnel（`cloud_cloudflare_tunnel` 1.2.1）**：改为**原生边缘握手校验**，不再依赖本机 `cloudflared` 二进制。格式校验（Account Tag 32 位十六进制 / Tunnel ID UUID / Tunnel Secret Base64 32 字节 / 可选 Zone ID）通过后，插件以 Python 原生实现（HTTP/2 服务端会话 + 手写 Cap'n Proto RPC 客户端，协议复现自 cloudflared `connection/*.go` 与 `tunnelrpc`）直连 `region1/2.argotunnel.com:7844`（SNI `h2.cftunnel.com`），在边缘主动打开的 control-stream 上发送 `Bootstrap` + pipelined `Call registerConnection`（TunnelAuth）；边缘返回 `connectionDetails`（含机房代码）判 `valid`，返回 `error` / RPC 异常（如 `Failed to get tunnel` / `Invalid tunnel secret`）判 `invalid`，连不上 / 超时 / 协议解析失败判 `error`；握手结束立即发 Finish + GOAWAY 并关闭连接，不建立任何真实隧道流量，密钥只进注册报文、日志与提示统一脱敏。出网走框架代理设置（SOCKS / HTTP），manifest 声明 `batch_verify: false`（仅手动单条验证）；操作 `probe` 复用同一握手。消息布局（判别值 / 槽位 / bool 取反存储）经 pycapnp 真实 schema 交叉验证，编码器黄金字节与真实边缘应答 fixture 固化进离线单测 `tests/test_cloudflare_tunnel_plugin.py`（20 项，含打桩映射 / 黄金字节 / 真实 fixture 解码 / 脱敏 / 批处理排除）；1.2.1 修复 `ClientInfo.clientId` 默认生成随机 16 字节 UUID（此前发空 Data，真实凭据会被边缘报 `invalid client ID`），另以随机假凭据实测边缘握手：约 1.2 秒返回 `Failed to get tunnel` 判 `invalid`；真实 TunnelSecret live 验证判 `valid`（边缘回 `connectionDetails`）。

## 五、特殊说明

1. **Firecrawl v1 → v2**：官方已下线整套 v1（`/v1/*` 返回 410 `ENDPOINT_REMOVED`）。插件的验证与 `scrape` / `map` / `search` 全部改走 `/v2/...`；额度查询先试 `/v2/team/credit-usage`（camelCase `remainingCredits` / `planCredits`），取不到再回退 v1 的 snake_case，都取不到就不显示。v2 的 `map.links` 是对象数组、`search.data` 是 `{web: [...]}` 信封。
2. **Langfuse traces → v2 observations / scores v3**：Langfuse Cloud 已移除旧的 traces / scores 读取端点（访问返回 HTTP 410）。插件改用 `GET /api/public/v2/observations` 与 `GET /api/public/v3/scores`；自建实例若返回 404，会按端点提示改用 v1 的 `/api/public/observations` 等兼容接口。
3. **TikHub 402 欠费判 valid**：402 或响应正文明确提示余额不足 / 欠费时，状态仍为 **valid**，message 写明「凭证有效，但账户余额不足（欠费）」；欠费不是凭据失效。只有响应明确指向 Key 无效 / 过期才判 invalid。
4. **QQ 频道机器人官方主机**：验证与频道接口以 `https://api.bot.qq.com` 为主（`POST /app/getAppAccessToken`、`GET /users/@me/guilds` 等）；仅当官方主机不可达（网络异常、404/405）时才回退旧域名 `api.sgroup.qq.com` / `bots.qq.com`。

## 六、已知限制

1. **部分服务未做在线实测**：OKX、Binance、HuggingFace、GCP 等因本机出网限制（网络不可达 / 无可用代理）未做在线实测，结论以离线单测 + 官方接口契约核对为准；其余标注「环境不通」的插件同理。
2. **发送类与写操作未做 live**：`send_mail`、`webhook_send`（钉钉 / 企业微信）、QQ `send_message`、Discord `send_message`、短信实际发送、DNS 新增 / 修改、Cloudflare `set_dns_record`、`storage_anon.write_probe` 等均未对真实目标执行，避免产生真实消息、修改远端数据或费用。写操作均带 `write: true` 与二次确认。
3. **TikHub 按调用计费**：`user_info` / `video_detail` 每次调用都会发起请求，`video_detail` 官方明确按次扣费；有效 Key 未反复 live 调用，避免消耗额度。
4. **统计口径**：238 条操作声明包含互斥模式（百度 AI 新旧平台、钉钉 / 企业微信应用态与 Webhook、OpenAI API Key 与 ChatGPT 登录态），同一凭据实际可用的操作是该插件的子集。
5. **本文不含任何密钥 / 真实凭据**；live 测试仅记录判定结果，不记录凭据值。
6. **Cloudflare Tunnel 探测副作用**：验证 / 注册探测会向 Cloudflare 边缘发起一次短时注册握手（只读：不创建 / 修改任何隧道或 DNS 配置，不建立真实隧道流量），收到结论立即发 Finish + GOAWAY 并关闭连接；该插件 `batch_verify: false`，不会进入批量验证，只能手动单条触发。
