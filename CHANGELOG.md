# 更新日志

版本规则（**末位** = 修 bug / 优化，**中位** = 新增特性 / 功能，**首位** = 较大型的框架变动）：

- **版本号只在明确要求时才提升**；其余修改照常提交 commit，不动版本号。
- **每次提升版本号，必须在本文件留一条记录**（新增 / 修复 / 变更 / 数据库）。
- **各分区按「与上一个发行版对比」的净变化填写**：本版本新引入的功能及其迭代只写在「新增」；
  「变更」只写上一发行版已有行为的变化，「修复」只写上一发行版确实存在的缺陷。不按 commit 流水账。
- **数据库结构有变动时**，除了写记录，还必须在 `scripts/` 附一份迁移脚本（见 README「版本规则」）。

## [Unreleased]

### 新增

- **FOFA 支持自定义站点域名**：新增可选 `base_url` 字段，默认仍为官方 `https://fofa.info`；
  填写第三方 FOFA 兼容站点地址（支持 http/https 及路径前缀，兼容填写到 `/api/v1` 为止的地址）时，
  验证、账号信息与资产搜索均使用该站点，官方默认行为不变。

- **9Router 专用插件**：新增 `llm_9router`（1.0.1），支持 API Key 验证、模型列表、简单对话与对话探测。

### 修复

- 补充 Ark 停用 Key 判 `invalid`、DashScope API Key IP 白名单拒绝判 `restricted`；
  上游 `provider temporarily unavailable` 归为渠道暂不可用（保持 `valid` + `chat_probe: 异常`），
  嵌套上游 401 / 通用 5xx 仍按 `error`。

## [1.9.0] - 2026-12-27

### 新增

- **新增 6 个 LLM 专用插件**：百度千帆（`llm_qianfan`）、Mistral AI（`llm_mistral`）、百川智能
  （`llm_baichuan`）、Ant Ling（`llm_antling`）、腾讯 MaaS TokenHub（`llm_tencent_maas`）与
  CommandCode（`llm_commandcode`），均支持 API Key 验证、模型列表、简单对话及「验证通过后再发一次
  对话探测」；百川模型列表兼容其 `data[].model` 响应格式。

- **CommandCode 额度与账号信息**：`llm_commandcode` 验证通过后展示套餐/状态、五小时剩余、周剩余
  与月度/购买/免费 credits；「操作 → 获取账号信息」可查询 whoami、订阅与额度完整字段（仅隐藏
  包含 API Key 的值）。

- **Moonshot 支持 Kimi Coding**：选择 `https://api.kimi.com/coding/v1` 后，验证显示套餐等级、
  五小时剩余、月度总剩余与月度代码剩余；「操作 → 获取账号信息」展示 `/coding/v1/me` 返回的完整账号资料。

- **分组管理支持排序**：工具栏新增排序依据（按创建时间 / 按更新时间 / 按分组名称 / 按凭据数）
  与升序 / 降序切换，默认按创建时间降序、更新时间降序、分组名称升序、凭据数降序；选择持久化到
  localStorage，表格新增「更新时间」列，仅影响展示顺序。数据库结构：`groups` 新增 `updated_at`
  （新建时同 `created_at`，`update_group` 任意更新时刷新，存量行迁移时回填 `created_at`），
  `SCHEMA_VERSION` 1.2.6 → 1.2.7，迁移脚本 `scripts/migrations/m_1.2.6__to_1.2.7.py`。
- **邮箱收件箱支持搜索与分页加载**：`mail_smtp` 1.2.1「查看收件箱」新增搜索关键词（匹配主题或
  正文，非 ASCII 关键词优先 `CHARSET UTF-8`，不被支持时回退 GBK / GB2312 / GB18030），移除
  「拉取封数」字段并固定每页 20 封；列表操作新增通用 `next_params` 分页返回字段，前端列表弹窗
  据此显示「加载更多」并追加行、显示已加载数 / 总数，下钻返回保留已加载页与分页状态。

### 变更

- **移除百度文心旧版插件（`llm_wenxin`）**：百度千帆官方已于 **2026-08-31** 正式下线模型服务 V1
  调用接口（旧地址 `https://aip.baidubce.com/rpc/2.0/ai_custom/v1/wenxinworkshop/`），相关旧模型与
  文心 V1 接口均已停服，Keyrealm 同步停止支持并移除 `plugins/llm/wenxin`。旧凭据数据不会被自动
  删除但无法继续验证；请改用「百度千帆」专用插件（`llm_qianfan`，千帆 V2 单 Bearer `bce-v3` API Key），
  详见 `docs/PLUGIN_GUIDE.md` 的「旧版文心插件移除与迁移」。同时移除百度 AI 开放平台插件
  （`api_baidu_ai` 1.2.3）权限枚举中指向已下线 V1 端点的「文心大模型」探测项。

- **列表与插件验证性能优化**：凭据列表在行缓存全部命中时不再查询并解析全部插件字段表，
  空列表直接返回；Kimi Coding 验证的 `/usages` 与 `/me` 共用同一 HTTP 客户端；前端
  「附加信息」按 `account_info` 对象缓存渲染结果并至少展示 4 行，避免 Kimi 额度字段被默认
  行高截断。启动时批量清理已移除插件的记录，只提交一次。
- **页面刷新优化**：仪表盘合并并发刷新，离页取消补拉；MCP 操作日志空列表也复用 30 秒，
  明细最多缓存 200 条。

### 修复

- **LLM 鉴权失败分类**：共享 `llm_protocols` 识别结构化 401 鉴权失败证据判 `invalid`、结构化 403 权限拒绝判 `restricted`（含英文拒绝证据），泛化 401/403 仍判 `error`，不覆盖独立的 `valid` 结论。
- **瞬时连接错误重试**：共享 LLM 请求对瞬时网络连接错误做最多 3 次、0.4s/0.8s 退避重试；TLS 证书错误与流式响应不重试。
- **HTTP 连接失败诊断与 TLS 协商**：验证结果保留脱敏后的连接失败诊断（阶段、TLS、代理、运行库等）；自动 TLS 协商对齐 `httpx` 默认并保留按需兼容回退。
- **MCP 局部更新凭据**：`vault_update_credential` 提交局部 `data` 时保留未提交的非敏感字段，不再清空未传字段；敏感字段按原规则处理。
- **后台任务**：任务结束后进行中任务仍排在前面；刷新不再覆盖新推送，侧栏角标只保留运行中的任务 ID。

- 备份恢复时重映射定时计划的分组与凭据，跳过无法匹配的计划并提示；导入日志写入失败时返回原因，MCP 审计参数截断后保持有效 JSON 且不超过 6000 字符。
- 更新后 WebView 缓存清理在枚举失败时保留旧标记并可重试，损坏标记按缺失处理；空闲锁定看门狗重启后旧线程不再恢复轮询；构建失败日志限量读取且不掩盖退出码；代理链在进入转发前异常时关闭已建立的上游连接。
- 跳过损坏的任务历史，非法进度按零处理；排队时取消的批次不再启动，线程池启动或提交失败时正确结束任务。
- OpenRouter 分开展示账户与单 Key 额度，缺少限额或用量时不再误报不限额或余额；GitHub 验证成功后显示 API 剩余请求次数。

- **LLM 插件**：GLM 订阅与额度接口独立容错，GLM、MiniMax 跳过异常百分比窗口；额度缓存超出容量时淘汰最旧条目，模型缓存忽略损坏的时间戳并防止进程内并发写入相互覆盖。
- **API 插件**：TikHub 缺少字段时不再推断密钥永不过期、账户正常或邮箱验证状态，验证摘要单独展示免费额度。Firecrawl 拒绝布尔值、非有限数和转换溢出的额度；剩余额度异常时回退查询，套餐额度异常时仅省略使用率。
- **OpenAI Codex 模型清单过旧（看不到 GPT-6.3）**：`llm_openai` 1.0.14 的 ChatGPT 登录态模式
  目录端点 `?client_version=` 改用**高版本哨兵** `99.0.0`（实测服务端只按
  `minimal_client_version` 过滤，`0.166.0` / `0.179.0` / `1.0.0` / `99.0.0` / `999.0.0` /
  `1000.0.0` / `2147483647.0.0` 均 200 且返回相同的完整 13 条目录），普通校验与模型列表
  请求**不再访问 npm/外部版本源**，无额外延迟；哨兵被服务端 400 拒绝时自动回退到
  max(本机 `~/.codex` 版本, 已知下界 `0.166.0`) 重试一次。新增可选字段
  `codex_client_version`（`x.y.z`）手动覆盖版本；仅用户点「刷新模型列表」（`force=True`）
  时才可选查询一次 npm `@openai/codex/latest`（3s 超时、失败忽略、不缓存）。修复旧版
  codex（如 0.162.1）或旧下界 0.159.1 被服务端按客户端版本过滤、只能看到 6.1 及更早模型
  的问题，默认仍返回 `gpt-6.3-astra` / `gpt-6.2-*` 等完整目录。API Key 模式（`/v1/models`）
  不受影响。
- **Gemini 受限状态原因细分**：`llm_gemini` 1.1.11 的受限消息括号内不再笼统显示
  `ACCESS_DENIED` / `PERMISSION_DENIED`，而是按上游 `error.details[].reason`
  （ErrorInfo，兼容顶层/嵌套与大小写）展示具体原因：`CONSUMER_SUSPENDED`、
  `API_KEY_SERVICE_BLOCKED`、`API_KEY_HTTP_REFERRER_BLOCKED`、`SERVICE_DISABLED`
  （保留原有中文启用提示），其余/缺失/未知值统一显示 `OTHER`；原生 `/v1beta/models`
  只回泛化 `ACCESS_DENIED` 时，仅在 403 restricted 分支 best-effort 请求 OpenAI 兼容端点
  `/v1beta/openai/models` 补全根因（带超时，失败/非 403 回退 `OTHER`，不改判定与脱敏）；
  `CONSUMER_SUSPENDED` 同步纳入受限判定。valid / invalid / error / 429 / 401 / 裸 403 判定不变。

## [1.8.1] - 2026-12-18

### 新增

- **TLS 证书校验开关（默认不校验，可开启）**：验证目标常是自签证书的自建站（LLM 中转、
  内网服务），默认校验会让它们一律 `ConnectError (CERTIFICATE_VERIFY_FAILED)`。框架
  `plugin_sdk` 的 `make_client()` / `ssl_context()` 默认**不校验**证书（TLS **版本**
  策略不受影响、可组合生效）；新增凭据保留键 `_tls_verify`（空/`off` = 不校验，
  `on` = 开启标准证书校验），按「凭据 > 插件/类别预设 > 全局 `tls_verify`」逐级解析，
  与 `_tls_version` 同一套继承链。凭据编辑表单与默认设置对话框的「TLS 版本」处新增
  「证书校验」下拉，「系统设置」新增全局「TLS 证书校验」项；对象存储插件的
  `skip_tls_verify` 显式字段与 SMTP/IMAP 固定不校验行为不变。
- **DashScope MaaS 专属端点形状识别**：`llm_dashscope` 识别 MaaS 专属端点
  （`https://llm-<id>.<region>.maas.aliyuncs.com/api/v1`）的非 OpenAI 形状——
  `GET {base}/models` 回 200 且 `success:true` + `output.models`（非空、元素含 `model`）
  时判 `valid`，附加信息带模型数与首个模型；缺 models / 空 models / 非 JSON 仍判
  `error`，恶意/网关页不会误判。共享 `llm_protocols` 新增 `probe_models_response`
  （返回判定结果 + 原始响应，供厂商做自家形状的二次识别），`probe_openai_models`
  行为不变。
- **OpenCode Console（原 OpenCode Zen）**：新增 LLM 插件（`llm_opencode` 1.0.0），以
  `Authorization: Bearer oc_sk_...` 对配置的 OpenAI 兼容 Base URL 调用
  `GET {base_url}/models` 验证（默认按量付费 `https://opencode.ai/inference/openai/v1`，
  预设含 OpenCode Go `https://opencode.ai/inference/go/openai/v1` 与旧版
  `https://opencode.ai/zen/v1`；200 需为 `data` 模型列表，401/403 按明确凭据无效证据判定，
  5xx 一律 `error`）；有效后 best-effort 调 `GET {origin}/console/api/v2/me` 补充工作区 /
  凭据类型 / scopes、调 `GET {origin}/inference/go/v1/usage` 补充 Go 的 5 小时 / 周 / 月
  用量（未订阅 403 或失败不影响结论）。Go 对话端点要求的 `x-opencode-session` 由插件自动
  发送（`session` 字段优先，留空按 Key 派生稳定会话 ID），并支持可选 `extra_headers`；
  提供「简单对话」（`chat`，流式）操作与 `probe_chat` 最小对话探测。共享 `llm_protocols`
  的 `chat_completion` / `chat_completion_stream` / `probe_openai_chat` 与模型列表读取
  支持透传 `extra_headers`。

### 变更

- **LLM 403 实名认证归 restricted**：共享 `llm_protocols` 的 models / chat / Responses
  判定识别「identity verification / 实名认证」文案——Key 被服务端识别、仅账号需完成
  实名认证的情况判 `restricted`（原判 `error`，误导向「无法确认凭证状态」）；明确的
  凭据无效证据（`Invalid API key` 等）仍优先判 `invalid`。实测覆盖硅基流动
  `{"message":"Access denied: please complete identity verification before trying again."}`。
  以上三条共享层/框架行为变化同批生效，涉及版本（20 个 LLM 插件全部 patch+1）：
  `llm_anthropic` 1.0.9、`llm_ark` 1.1.10、`llm_codebuddy` 1.0.12、`llm_dashscope` 1.1.9、
  `llm_deepseek` 1.0.10、`llm_gemini` 1.1.10、`llm_glm` 1.3.11、`llm_huawei_maas` 1.0.9、
  `llm_litellm` 1.0.10、`llm_mimo` 1.1.9、`llm_minimax` 1.1.10、`llm_moonshot` 1.0.10、
  `llm_newapi` 1.1.9、`llm_nvidia` 1.1.9、`llm_openai` 1.0.12、
  `llm_openai_compatible` 1.2.10、`llm_openrouter` 1.0.13、`llm_sensenova` 1.0.9、
  `llm_siliconflow` 1.0.9、`llm_wenxin` 1.1.10。
- **MiniMax M Plan 套餐档位**：按额度接口的 `current_interval_status == 3`（Scale 档无
  5 小时窗口）将「套餐」显示为 `MiniMax M Plan Scale`，其余档位及缺失/非法值保持
  `MiniMax M Plan`；验证消息中的套餐名同步显示。

### 修复

- **Gitee**：新增开发者平台插件（`dev_gitee`），以私人令牌调用 `GET /api/v5/user` 做真实
  联网验证，通过后展示账号名 / 昵称 / 用户 ID；401/403 仅在正文给出明确凭据无效证据时判
  `invalid`（403 权限不足判 `restricted`，裸 401/403 与 5xx 均判 `error`），错误正文中的
  令牌统一脱敏。提供操作：账号信息（`account_info`）、我的仓库（`list_repos`，支持分页，
  行内「仓库详情」/「Issue 列表」/「打包下载」下钻且右键菜单文案各自唯一）、仓库详情
  （`repo_detail`）、Issue 列表（`list_issues`）与打包下载（`download_repo`，
  `GET /api/v5/repos/{owner}/{repo}/zip[/ref]` 流式另存为 zip 归档，404/403 脱敏报错）。
  前端行内右键菜单的 label 改为优先展示插件声明的文案（无声明才回退「打开」）。
- **Cursor**：新增插件（`api_cursor`，2026-12-18 起归入 LLM 模型类别，`credential_type`
  与存量凭据不受影响），以 `Authorization: Bearer` 调用
  `GET {base_url}/v0/me`（默认 `https://api.cursor.com`，Base URL 可改）做真实联网验证，
  按实际回包识别 `userEmail` / `apiKeyName`（及 `userId` / 姓名等）并展示邮箱 / Key 名称 /
  用户 ID；前缀 `crsr_` 仅作提示不硬拒，401/403 按明确证据口径判定。提供只读操作：
  账号信息（`account_info`）、模型列表（`list_models`）、云智能体列表（`list_agents`）与
  智能体详情（`get_agent`）。
- **Cloudflare Tunnel**：新增云服务商插件（`cloud_cloudflare_tunnel`），对 Account Tag、
  Tunnel ID、Tunnel Secret（Base64 解码 32 字节）与可选 Zone ID 做格式校验后，由插件
  **原生实现**直连 Cloudflare 边缘（region1/2.argotunnel.com:7844，SNI `h2.cftunnel.com`）
  完成一次短时注册握手——HTTP/2 服务端会话等边缘打开 control-stream，再以手写 Cap'n Proto
  RPC 客户端发送 `Bootstrap` + pipelined `Call registerConnection`（协议复现自 cloudflared
  `connection/*.go` 与 `tunnelrpc`，布局经 pycapnp 真实 schema 交叉验证），**无需安装
  cloudflared**：边缘返回 connectionDetails（含机房代码）判 `valid`，明确拒绝（如
  `Failed to get tunnel` / `Invalid tunnel secret`）判 `invalid`，连不上 / 超时 / 协议
  异常判 `error`；收到结论立即 Finish + GOAWAY 断开，不建立真实隧道流量，Tunnel Secret
  只进注册报文、日志与提示统一脱敏；出网走框架代理设置。声明 `batch_verify: false`
  （仅支持手动单条验证），并提供「注册探测」（`probe`）操作。
  涉及版本：`dev_gitee` 1.2.0、`api_cursor` 1.1.0、`cloud_cloudflare_tunnel` 1.2.1。
- **Cloudflare Tunnel 注册握手补齐 ClientInfo.clientId**：原生注册握手的 `registerConnection`
  请求此前把 `ClientInfo.clientId` 固定发成空 Data（cloudflared 传 16 字节原始 UUID），
  真实 Tunnel Secret 会被边缘判 `invalid` 并报 `invalid client ID , cannot convert into UUID`。
  改为默认每次生成随机 16 字节 UUID（`uuid.uuid4().bytes`），保留显式覆盖与长度校验；
  同步更新编码器黄金字节与单测（默认随机 UUID / 固定覆盖 / 非法长度拒绝）。
  涉及版本：`cloud_cloudflare_tunnel` 1.2.1。
- **LLM 明确鉴权失败证据补全**：共享 `llm_protocols` 的 401/403/400 凭据无效证据补充
  SiliconFlow / 兼容接口 `Token is invalid`、DashScope `InvalidApiKey` /
  `Invalid API-key provided`、Ark `API key doesn't exist`、GLM `身份验证失败`、兼容接口
  `invalid key` / 印尼语 `tidak valid` 与 400 `expired_key` / `expired key`；NewAPI 的
  `Invalid token` 仅在同时带 `type=new_api_error` 时判 `invalid`（裸 `Invalid token`
  仍判 `error`）；OpenRouter `/auth/key` 401/403 纳入 `User not found`；Gemini
  `/models` 同时检查 `error.status` 与 `details[].reason`，`UNAUTHENTICATED` 不再被更细的
  `ACCOUNT_STATE_INVALID` 遮蔽。
  涉及版本：`llm_anthropic` 1.0.9、`llm_ark` 1.1.10、`llm_dashscope` 1.1.9、
  `llm_deepseek` 1.0.10、`llm_gemini` 1.1.10、`llm_glm` 1.3.11、`llm_huawei_maas` 1.0.9、
  `llm_litellm` 1.0.10、`llm_mimo` 1.1.9、`llm_minimax` 1.1.10、`llm_moonshot` 1.0.10、
  `llm_newapi` 1.1.9、`llm_nvidia` 1.1.9、`llm_openai` 1.0.12、
  `llm_openai_compatible` 1.2.10、`llm_openrouter` 1.0.13、`llm_sensenova` 1.0.9、
  `llm_siliconflow` 1.0.9、`llm_wenxin` 1.1.10。

## [1.8.0] - 2026-12-17

### 新增

- **百度 AI · 千帆 v2**：`baidu_ai` 新增 `bce-v3` API Key 模式（单 Bearer 直连
  `qianfan.baidubce.com`），用只读的 `GET /v2/models` 验证并列出模型。
- **Langfuse**：新增 Public API 凭据插件（`host` + Public / Secret Key，HTTP Basic 鉴权），
  验证走 `/api/public/projects`（要求 200 响应确为 Public API 的 JSON 形状），并提供项目列表、
  最近观测数据（`v2/observations`）与 scores 列表（`v3/scores`），错误正文回显的 Basic 令牌与
  Public / Secret Key 统一脱敏。
- **TikHub**：新增社媒数据 API Key 插件，验证 `GET /api/v1/tikhub/user/get_user_info`，
  并提供当前用户信息与单个 TikTok 作品详情（按调用计费）；401/403 无明确 Key 无效证据时
  判 `restricted` / `error`，避免把限流、权限或网关错误当成密钥失效。
- **操作补齐**：为一批插件新增只读 / 写入操作（逐项见插件指南「内置简易操作一览」）：
  - api：FOFA（账号信息、资产搜索）、Coze（工作区、Bot 列表 / 详情）、
    Firecrawl（抓取、站点地图、搜索）、Tavily（搜索、网页抽取、站点地图）；
  - cloud：GCP（项目、存储桶、云主机、服务账号列表）；
  - dev：npm（当前用户、访问令牌列表、用户资料）、HuggingFace（账号信息、我的模型 / 数据集 /
    Spaces、模型搜索）、Weights & Biases（账号信息、项目列表）；
  - im：钉钉（调用凭据、部门 / 成员列表、Webhook 发消息）、QQ 频道机器人（频道 / 子频道、发送消息）、
    Telegram（机器人信息、Webhook 信息、发送消息）、Telegram API ID/Hash（会话信息）、
    Discord（Webhook 信息、发送消息）；
  - exchange：OKX（余额、持仓、未成交订单、账户配置）、Binance（账户信息、现货余额、
    未成交订单、交易所时间）、国信证券（实时行情、涨跌幅排名）；
  - remote：FTP（目录浏览、文件下载；FTPS 数据通道加密、控制与数据连接均经代理）、Telnet（Banner）；
  - mail：SMTP（收件箱、正文、发送邮件）、短信网关（账户 / 余额）。

### 变更

- **OpenAI ChatGPT 登录态附加信息**：Codex 登录态模式改为按「套餐 / 五小时剩余 / 周剩余」
  固定顺序展示（由 `/backend-api/wham/usage` 两个额度窗的 `used_percent` 换算为剩余百分比，
  缺失窗口不显示，文案与格式对齐 MiniMax），不再显示旧的单个「使用率」与邮箱行
  （邮箱仍保留在「登录态详情」中）；API Key 模式不受影响。
- **Firecrawl 改用 v2 端点**：官方已下线整套 v1（`/v1/*` 返回 410），验证与抓取 / 站点地图 /
  搜索全部走 `/v2/...`，并适配 v2 的字段结构。
- **凭据表固定列**：凭据名称列与操作列在窄屏横向滚动时固定（左右吸附），不再裁掉名称或
  验证 / 删除按钮；锁定列不参与表头拖拽。
- **启动器路径落盘**：启动器把自身真实路径写入数据目录的 `.launcher-path`；启动器被改名后，
  应用内更新与自启仍能找到正确入口（某些启动方式不会传递环境变量）。
- **单实例锁测试 / 部署钩子**：新增环境变量 `KEYREALM_INSTANCE_LOCK`（绝对路径）显式指定锁
  身份——POSIX 下即锁文件路径，Windows 下据此派生独立互斥体名。未设置时行为完全不变；测试
  可据此把锁挪到临时目录，不再创建 / 改写真实安装目录下的 `data/.instance.lock`。
- **启动器更新锁跟随该变量**：启动器安装期间占用的更新锁与后端应用锁使用同一覆盖规则
  （POSIX 同一锁文件、Windows 同一派生互斥体名）；未设置或非绝对路径时保持原状。
- **CLI 去重 `--remove` 支持逗号分隔**：`--keep A --remove B,C` 与 `--remove B --remove C`
  等价。每个参数先按 ID / 名称整串精确匹配，命中就只用它（名称本身含逗号也不会被拆开）；
  整串未命中且含逗号时才按逗号拆分。空项报错。

### 修复

- **LLM 协议层与相关插件验证假绿 / 假红**：共用的 `llm_protocols` 模型列表 / 对话 / Responses
  探针改为先判 HTTP 状态——5xx 一律判 `error`，不再被欠费 / 订阅关键字引向 `valid` 或
  `invalid`；`chat_completion` / `chat_completion_stream` 在 5xx 时先于欠费文案判定、
  `quota_chat_probe` 不再把 5xx 错误文本里的欠费字样当成欠费结论；200 必须带预期成功结构
  （模型列表 `data`/`models`、对话 `choices`/`content`、Responses
  `output`/`object=response`/`resp_` 身份），HTML、空对象或业务错误信封判 `error`；
  裸 401/403 仅在正文给出机器可读的凭据无效证据（`invalid_api_key` / `invalid_client` /
  `invalid_token` 等）时判 `invalid`，否则判 `error`（WAF / 代理 / 上游故障同样会回这两个码；
  泛化的 `unauthorized` / `unauthenticated` / `authentication failed` / `invalid credentials`
  等自然语言文案不算证据）；业务码只接受整数 `0`，布尔 / 浮点不再当作成功。JSON 证据改为
  递归收集所有字符串值后逐个独立匹配（不跨字段拼接，顶层 JSON 数组 / 字符串与 Unicode
  转义后的机器码同样识别），拆分的字段不再拼出无效证据。OpenRouter `/auth/key`、文心 OAuth、
  Gemini `/models`、CodeBuddy 额度接口按同一口径收紧：各自要求 2xx + 预期结构，401/403 仅在
  响应体给出明确凭据无效证据时判 `invalid`（文心只认 OAuth 错误码或点名凭据的固定短语；
  Gemini 要求 `API_KEY_INVALID` / `UNAUTHENTICATED` 等机器码或点名 Key 的固定文案；
  OpenRouter `/auth/key` 200 只接受带身份/用量字段的 `data` 对象或非空对象列表，空列表 /
  非对象元素 / 缺字段均判 `error`，空 error 对象与泛化文案一律 `error`，403 与 401 同口径，
  余额查询改为跟随凭据 Base URL 拼接 `/credits`，自定义中转地址不再把 Key 发往官方
  `openrouter.ai`）。CodeBuddy 裸 401 不再覆盖本地 JWT 结论，返回 401/403 时提示保留实际
  状态码；JSON 响应按解析后的字符串逐个匹配证据并纳入 `invalid_api_key` / `invalid_client` /
  `invalid_grant` / `unauthorized_client` / `invalid_credentials` 机器码，顶层数组 / 字符串
  解析后同样按 JSON 证据匹配，非 JSON 响应只认 `invalid_token` / `token_expired` 等机器码
  形状标记，HTML / WAF 页里的 `invalid token` / `token expired` 自然语言短语不再误判为
  `invalid`；未过期 JWT 在无明确证据时回退本地校验，`refresh_token` 只保存、不参与验证结论，
  不再把 401/403 明确证据或联网未知改判为 `valid`。模型列表 / 对话 / Responses 探针的
  HTTP 400 统一按同一套鉴权证据（含顶层非对象 JSON、Unicode 转义与机器码）判 `invalid`；
  CodeBuddy 额度探测依次尝试 X-Domain 候选域名时，任一候选已收到 401/403 明确无效证据后，
  后续候选的网络错误 / 5xx / 非预期 200 不再覆盖该证据（仍判 `invalid`，不再回退本地 JWT
  判有效）；Gemini `/models` 的凭据无效文案改为按解析后的 JSON 字符串值逐个匹配（覆盖
  Unicode 转义与顶层非对象 JSON）。华为 MaaS Token Plan 与文心欠费探测同步
  收紧（文心另改为逐字段匹配欠费错误码 / 文案，且非 2xx 的 `result` 不再判可用）。
  验证通过后的 `quota_chat_probe` 不再因探测模型 / 中转路由不可用把有效凭据覆盖成
  `error`：`ModelNotOpen`、`model_not_found`、404/405 与 new-api 中转模型池返回的
  503 `No available accounts` 视为模型层不可用，继续试下一个候选；全部候选都属此类时
  保持 `valid` 并记录 `chat_probe=异常`、在状态说明中注明「对话探测不可用」及原因
  （真正欠费、明确 401/403 凭据无效证据与通用 5xx
  仍按原口径判定，裸 401/403 无明确证据也不再判 `invalid`；流式回退后按流式响应
  重新走同一优先级判定）。火山方舟 `list_models`
  优先常用对话模型（Doubao / Seed / DeepSeek 等）与便宜款；智谱 GLM 自定义中转按
  flash/lite 等便宜模型优先并排除 embedding 等非对话模型，对话探针命中模型不可用错误时
  回退 `/models` 确认 Key 本身。
  涉及版本：`llm_anthropic` 1.0.7、`llm_ark` 1.1.8、`llm_codebuddy` 1.0.11、
  `llm_dashscope` 1.1.7、`llm_deepseek` 1.0.8、`llm_gemini` 1.1.8、`llm_glm` 1.3.9、
  `llm_huawei_maas` 1.0.7、`llm_litellm` 1.0.8、`llm_mimo` 1.1.7、`llm_minimax` 1.1.7、
  `llm_moonshot` 1.0.8、`llm_newapi` 1.1.7、`llm_nvidia` 1.1.7、`llm_openai` 1.0.10、
  `llm_openai_compatible` 1.2.8、`llm_openrouter` 1.0.11、`llm_sensenova` 1.0.7、
  `llm_siliconflow` 1.0.7、`llm_wenxin` 1.1.8。
- **其他插件 401/403 JSON 凭据无效证据匹配（同类 sweep）**：新增 `plugin_sdk.json_any` 解析
  任意顶层 JSON 值，OpenRouter `/auth/key`、文心 OAuth、短信网关与 `llm_protocols` 共享探针
  不再用只认顶层对象的 `safe_json` 丢掉顶层 JSON 数组 / 字符串（含 Unicode 转义后的机器码，
  如 `"\u0069nvalid_api_key"`）；JSON 证据改为递归按单个字符串值独立匹配，不跨字段拼接（如
  `{"error":"invalid","field":"api key"}`、`{"error":"invalid","error_description":"client"}`
  不再拼出 `invalid api key` / `invalid client`），纯文本 / HTML 自然语言仍判 `error`。
  同步排查并修复同类插件：百度 AI（OAuth / token / 千帆 v2 证据逐值匹配，错误文案不再拼接）、
  Coze（403 证据逐值匹配）、TikHub（401/403 证据逐值匹配）、秘塔（401/403 顶层 JSON 与业务错误
  均只认点名凭据失效的固定短语，`invalid request` / `invalid` 等泛化词不再误判）、
  OKX（顶层 JSON 与 Unicode 转义，非 JSON 仅认机器码标记）、Weights & Biases（403 / 200 证据
  逐值匹配）、天翼云（错误体字段不再拼接）、京东云 `signer.interpret`（逐字段匹配）、微信 iLink
  Bot（401/403 顶层 JSON，仅明确登录态失效短语或 ret=-14 判 invalid，token 限流 / 认证服务不可用 /
  session cache miss 等泛化 JSON 判 error）、国信证券（401/403 顶层 JSON，仅点名 API Key / 凭据
  无效的固定短语判 invalid，`invalid request` / `invalid parameter` / 跨字段拆分不再误判）、
  短信网关 `_json_auth_rejected`（laaffic / buka 的 2xx JSON 与 401/403 逐值匹配）、
  Ultramsg 4xx 凭据失效证据（按解析后的 JSON 字符串值逐值匹配，键名不再误当证据，覆盖
  Unicode 转义与顶层数组 / 字符串，verify 与账户查询同口径）。
  `_business_auth_error`、Gemini 错误提示与京东云签名原因文案同样改为逐字段匹配，不再跨字段拼出
  `access key` / `invalid secret` 等短语。涉及版本：`api_baidu_ai` 1.2.2、`api_coze` 1.1.1、
  `api_tikhub` 1.0.2、`api_metaso` 1.0.3、`exchange_okx` 1.1.1、`dev_wandb` 1.1.1、
  `cloud_ctyun` 1.0.4、`cloud_jdcloud` 1.0.2、`im_wechat_ilink` 1.0.3、`exchange_guosen` 1.1.2、
  `sms_gateway` 1.1.5、`im_dingtalk` 1.1.2。
- **钉钉验证判定**：钉钉换 token 的 `_token_failure` 此前把 JSON 各字符串值用空格拼接后再
  归一化匹配 `invalidAppKey` 等标记，`{"error":"invalid","field":"appkey"}` 或
  `["invalid","appkey"]` 会跨字段拼出 `invalidappkey` 而误判凭据无效（401/403/400 均受影响，
  新版 OAuth 与旧版 gettoken 端点相同）；现改为逐字符串值独立匹配，跨字段拼接不再构成凭据
  无效证据，单字段或明确错误码仍判 invalid，换取 token 时顶层 JSON 数组 / 字符串证据同样
  识别。换取 token 的 5xx 即使响应体带 `message` / `errmsg` 也只判 `error`；Webhook `verify`
  改为 HTTP 状态优先，非 2xx 即使 `errcode=0` 也判 `error`（`im_dingtalk` 1.1.2）。
- **TikHub 5xx 欠费关键词误判 valid**：此前在判定 5xx 之前先做欠费文案匹配，502 HTML /
  500 JSON 响应体出现 `insufficient balance` / `余额不足` 时被判 valid；现 5xx 一律判 error
  （verify 与只读操作同口径），仅 402 或明确的业务欠费证据才判 valid（`api_tikhub` 1.0.2）。
- **OKX / Coze / Tavily / Binance 验证假绿**：HTTP 状态优先，非 2xx 一律不判有效；200 但业务码
  报鉴权失败时判 `invalid`（其它业务错误判 `error`），响应形状不对（HTML / 空对象 / 陌生字段）
  时判 `error`；Binance 另按业务码区分：`-2015/-1022/-1102` 判 `restricted`（密钥可能无效、
  未启用现货或 IP 未白名单），只有真正 401 且无业务码才判 `invalid`（裸 403 仍判 `error`，
  可能是 WAF / 代理拦截）；列表操作同样不再把异常响应当空结果（`exchange_okx` 1.1.1、
  `api_coze` 1.1.1、`api_tavily` 1.2.0、`exchange_binance` 1.1.0）。
- **业务码布尔值误判**：飞书 / 企业微信 / 钉钉 / QQ 频道机器人的业务码只接受整数，布尔
  `false` / `true` 不再当作成功码；非 2xx 或响应缺少 token 的一律不判有效。飞书 / 钉钉的错误
  消息对 `access_token` 脱敏；钉钉旧版 `gettoken` 的布尔码与新版端点的布尔 `errcode` 同样不再
  判有效（`im_feishu` 1.0.1、`im_wecom` 1.1.3、`im_dingtalk` 1.1.2、`im_qq_bot` 1.1.0）。
- **地图与百度网盘验证假绿 / 假红**：高德、百度地图、腾讯位置服务改为 HTTP 2xx 优先，再按
  契约校验业务码——非 2xx 一律不判成功（5xx 恒 `error`，4xx 仅在响应体给出明确 invalid
  证据时才 `invalid`，裸 401/403 判 `error`），业务码只接受契约内形状（高德字符串 `"1"`，
  百度 / 腾讯整数 `0`），布尔 / 浮点 / 整数 `1` 等异常形状视为「无法确认」。百度网盘先判
  2xx 再读业务信封，非 2xx 即使正文伪造 `{"errno": 0}` 也不采信。
  涉及版本：`map_amap` 1.2.1、`map_baidu` 1.1.1、`map_tencent` 1.1.1、`netdisk_baidu` 1.1.1。
- **短信网关验证判定与脱敏**：Engagelab / Infobip / nxcloud / buka 等的 200 响应必须能解析出
  预期结构；非 JSON、业务错误体或非 2xx 不再判有效 / 返回成功。Engagelab 的 `errcode` 必须是
  整数 `0`（`false` / `0.0` / 缺失 / 非零均判 `error`，200 仍须带模板列表结构，verify 与
  account_info 同口径）；laaffic / buka 先判 HTTP 状态与 JSON 形状，5xx、200 非 JSON / HTML
  不再因 `status=-2` 或正文里的 `Authentication error` 被判 valid/invalid，401/403 及 2xx JSON
  仅按逐字段明确证据判 invalid，laaffic `status=-2` 仅在 2xx JSON 契约下判 valid；CM 仅在
  2xx（或 401）按 `status=9` 判 invalid，500 正文即使 `status=9` 也判 error；Ultramsg 200 必须
  是非空 dict 且含预期状态字段（`status` / `instance` 等），`{}` / `[]` / 缺字段判 error。
  Engagelab 的 `Basic base64(apiKey:apiSecret)` 若被上游错误正文回显，verify 与账户查询会把
  派生令牌原样带进提示；现与标识 / 密钥一起替换为 `***`（`sms_gateway` 1.1.5）。
- **操作菜单权限探测竞态**：`Credentials.vue` 的 `openActions` 异步探测 `capabilities` 时
  缺少请求序号 / 行校验，旧行迟到的探测结果会覆盖新打开的另一行菜单（把旧行才允许的操作重新
  显示给新行并重新定位到旧行按钮）；现与列表行右键菜单同样用递增序号丢弃过期响应，并校验菜单
  当前行与请求行一致，关闭菜单或切换行后旧响应不再修改菜单项、提示或位置。
- **状态枚举文档补齐 restricted**：`docs/DATABASE.md` 的 `credentials.status` 注释与
  `docs/MCP_API.md` 的验证出参注释均补上 `restricted`，统一为
  `valid / restricted / invalid / error / unknown`。
- **凭据列表菜单与状态展示一致性**：
  - 列表行右键菜单（`list-ctx-menu`）改用与同页菜单一致的主题变量，浅色主题下不再深底深字；
  - 状态文案 / 颜色 / el-tag 语义 type 收敛到 `utils/format.js` 的 `STATUS_META` 唯一来源
    （统一口径为「错误」「未验证」），`StatusBadge.vue`、`Dashboard.vue`、`DashboardCore.vue`
    全部复用，仪表盘类别堆叠条补上 `restricted` 受限段；
  - 列表类操作 `type: "tag"` 列按状态语义自动着色（仅 `status` / `state` / `lifecycle` 列或
    显式 `tag_types` 映射，DNS 记录类型等普通枚举保持默认色）；
  - 顶层操作菜单按 `group` 分组并显示分组标题、按 `order` 排序，`write: true` 操作标注
    「（写）」；列表行右键菜单补齐 `capabilities` 权限过滤；后端凭据列表行新增按凭据数据计算的
    `has_actions`（插件禁用或 `actions` 异常为 false，按密文摘要 / key 指纹 / 插件启用状态 /
    插件代际缓存，插件重载 / 卸载 / 删除后自动失效，不泄漏明文），前端据此准确置灰「操作」按钮。
- **CLI `verify --all` 尊重禁用插件**：此前遍历全部凭据，对禁用插件逐条写入 `error` 并退出码 1；
  现与界面批量验证同口径（`batchable_types`），跳过禁用插件及 `batch_verify=false` 插件对应的
  凭据，不修改这些凭据状态、不计失败、退出码 0；全部被跳过时输出明确提示，单条 `verify` 行为不变。
- **restricted（有效但受限）状态在 CLI / 前端验证回填的一致性**：CLI `verify` 不再把
  `restricted` 计为失败（计入有效数、退出码 0、逐条标记与有效一致），与调度器 / 界面批量验证
  口径一致；前端单条验证（含开发模式 Mock）在 `restricted` 结果时同步刷新「最后有效时间」
  `last_valid_at`，与后端落库语义一致。
- **CLI 备份导入**：解密失败等整份导入失败时保留并展示底层原因，不再输出「新增 None 条」。
- **CLI 去重 `--remove` 边界**：`dedupe --remove` 遇到名称本身含逗号且重名时，整串解析报出的
  「对应多条凭据」歧义曾被误当成未命中并拆成逗号，删除了同名的无关凭据；且「整串歧义不拆分」
  判定此前按错误文案子串（「多条凭据」「请改用 ID」）匹配，名称本身含这些短语时，整串未命中
  的普通错误也会被当成歧义而跳过逗号拆分。现改用专用异常类型区分，歧义原样报错并提示改用 ID，
  只有整串确实未命中时才按逗号拆分，文案与退出码不变。
- **凭据表单弹窗**：修复 `el-dialog` 根元素不带 scoped 属性导致 `max-height` 不生效的问题；
  小窗口下弹窗内容内部滚动，底部「取消 / 保存」始终可见。
- **匿名模式本地操作**：插件的本地操作 / 本地 verify（Telegram 会话解析、LLM 登录态本地解析）
  在匿名模式下放行；真正联网的路径仍照常拦截。
- **百度 AI access_token 验证**：200 但响应缺少 `error_code`（空对象 / 门户页）时判 `error`，
  不再 fail-open 成有效。
- **macOS 托盘刷新**：pywebview 的 JS API 在工作线程执行，托盘状态刷新改为主线程投递，
  避免 AppKit 的非主线程 UI 操作。
- **macOS 启动失败弹窗**：`osascript` 改用 argv 传递消息，中文、换行与引号不再触发
  AppleScript 语法错误。
- **POSIX 单实例锁**：只有 `EAGAIN` / `EWOULDBLOCK` 才算「已有实例」；目录不可写、文件系统
  不支持等错误改为放行，避免只读安装位置无法启动。
- **敏感值预览掩码缓存**：掩码缓存的键未包含「展示敏感值预览」开关状态，切换开关后仍复用
  上一次的掩码（关闭预览后列表继续显示旧的部分值）；缓存键现纳入预览开关，切换即重新计算。
- **凭据列表掩码性能**：掩码缓存命中路径此前仍为每条凭据读取一次「展示敏感值预览」设置，
  2000 条列表会产生大量小查询；现每次列表只读一次并作为缓存键的一部分，展示行为不变。
- **对象 key 的 `.` / `..` 段编码**：S3 / 匿名桶 / 各家云对象的下载与写入探测请求按路径段
  百分号编码（`%2E` / `%2E%2E`），避免 httpx 或中间层把 `a/../b` 折叠成 `/b`，导致请求落到
  别的对象或签名 path 与实际请求不一致；前缀打包同样逐对象使用编码后的 key，所有对象都因
  路径不安全被跳过时返回「没有可安全写入的对象」，不再退化成泛化的「打包失败（RuntimeError）」。
- **微信配额 200 异常形状**：公众号 / 小程序的 `quota` 为 `null`、字符串、空对象或没有数值
  字段时判为失败（「响应不是预期的配额数据」），不再在 2xx 下返回一屏「—」；配额字段直接
  位于正文顶层且为数值时仍正常展示。
- **前缀打包下载（download_prefix）**：六个实现改为在父线程创建并复用同一个 client，凭据指定的
  代理 / TLS 只在父线程解析一次，修复下载线程自建 client 时丢代理或匿名模式下直接报错；
  输出里的「实际写入字节数」只统计真正写入 zip 的对象，被跳过的对象不再计入；zip 条目路径
  含反斜杠 `\` 的 key 直接拒绝（不再把 `\` 归一化成 `/`，避免 `a\b.txt` 与 `a/b.txt` 在 zip
  内同名），并拒绝空段、`.` / `..` 穿越以及含 Windows 盘符 / 冒号（`C:`、`C:evil`）的段；
  匿名桶写入探测接受「2xx + `ETag` + 空正文」（真实 S3 / MinIO 的 PUT Object 响应），
  同时继续排除 HTML / 门户页（`storage_s3` 1.0.10、`storage_anon` 1.0.13、`cloud_aliyun`
  1.1.7、`cloud_aws` 1.0.7、`cloud_huaweicloud` 1.0.7、`cloud_tencentcloud` 1.1.7）。
- **S3 / 匿名桶对象 key 的前导 `/`**：对象 URL 不再用 `lstrip("/")` 去掉前导斜杠；
  `/a/b.txt` 与 `a/b.txt` 是两个不同对象，保留首段空串按字面请求，避免下载 / 写入探测落到
  另一个对象；根地址 / 虚拟主机模式下请求行实测保持 `//a.txt`，不被折叠成 `/a.txt`
  （`storage_s3` 1.0.10、`storage_anon` 1.0.13、`cloud_aliyun` 1.1.7、`cloud_aws` 1.0.7、
  `cloud_tencentcloud` 1.1.7、`cloud_huaweicloud` 1.0.7）。
- **GoDaddy 写操作成功判定**：`record-add`（PATCH）与 `record-replace`（PUT）的官方成功响应
  为空正文（204 No Content，部分响应列 200 Empty），此前 `resp.json()` 解析失败被判「响应不是
  预期的 JSON」，用户重试 PATCH 会重复追加记录；2xx 非空回包此前只要含任一记录字段
  （`type` / `name` / `data` / `ttl`）即判成功，错误信封（如
  `{"code":401,"message":"Unauthorized","data":null}`、带 `name` 的业务错误对象、
  `success:false` 的对象）也会被误报为写入成功。现 2xx + 空正文判成功，2xx + 非空正文要求
  对象同时具备 `type` / `name` / `data`、`type` / `name` 为非空字符串且不含 `code` / `message`、
  `success` 不为 `false`（合法记录对象 / 记录数组仍判成功），HTML / 门户页、错误信封与
  空 / 空白主机名一律失败（`dns_godaddy` 1.0.5）。
- **GoDaddy `api_key` 存量明文**：`api_key` 标为敏感字段后，旧版写入 `data_plain` 的该字段
  不会自动迁移，列表与 MCP 仍回显明文；解锁后的数据升级现按当前插件 schema 清理存量凭据
  `data_plain` 中的敏感字段（值仍在密文，验证 / 编辑不受影响，无需重新编辑）。
- **禁用插件的存量明文**：敏感字段清理此前跳过 `enabled=0` 的插件，但其 `fields_schema`
  仍由插件同步写入且可信，导致禁用插件的存量 `api_key` 继续留在 `data_plain` 并被列表 / MCP
  回显；现只要有插件记录与可读 schema 就清理，仅在记录缺失或没有 schema 时跳过。
- **CLI `action` 结构化列表输出**：插件 `list` 操作返回的 `columns` 是对象数组
  （`{"key","label",...}`，如 S3 / 匿名桶），CLI 人类可读输出把它当作行键，
  抛 `TypeError: unhashable type: 'dict'`；现按 `key` 取值、`label` 展示表头，
  `--json` 输出保持不变。
- **天翼云签名模块导出**：`eop_signer.__all__` 引用了不存在的 `probe`（实际为
  `sign_probe`），`from eop_signer import *` 会 `AttributeError`；按模块实际导出修正
  （`cloud_ctyun` 1.0.4）。
- **火山方舟类型注解**：`quota_probe` 的返回注解引用未导入的 `Optional`，
  补齐 `from typing import Optional`（`llm_ark` 1.1.8）。
- **测试 teardown 伪报错**：全局路径复原只把系统临时目录视为测试沙箱，仓库 `ROOT/tmp`
  下沙箱在前一模块快照中被误当仓库默认值，组合运行 pytest 时报 teardown ERROR；现统一
  归一化系统临时目录与 `ROOT/tmp` 两类沙箱。
- **前端文档计数**：插件管理页示意与类别折叠说明中的插件总数、LLM 子插件数过时，
  更新为 74 个插件 / 20 个 LLM 插件。
- **代理连通性测试无限挂起**：代理只 accept TCP、却始终不回 SOCKS 握手时，`proxy test`
  （CLI / 界面同一路径）会一直等握手、进程无法退出；现每组探测（直连 / 代理）有 30 秒硬
  截止，超时返回结构完整的「探测超时」结果（三项均 `ok=False`）。探测改为可取消的异步
  任务：到点取消未完成请求并关闭连接，线程与 socket 回到基线，不再阻塞进程退出，也不会在
  反复测试时累积资源。
- **CLI `update` 校验失败丢失原因**：与 `add` 对齐，把 `validation_failed` 的 `details`
  拼进错误信息（未声明字段、名称超长等具体原因可见），不再只显示 `validation_failed`。
- **CLI `proxy rm` 被引用时必然失败**：删除被凭据 / 默认设置引用的代理需要用主密钥重置引用，
  但该命令未先解锁，即使提供了密码也报「保险库已锁定」；现与其它写命令一致先解锁，删除语义
  与确认提示不变。
- **RDP 文档与实现矛盾**：插件指南中「服务器不支持 NLA 时回退完整登录」的表述与实现 /
  `allow_full_login` 默认 `false` 不符；统一为「默认只做 CredSSP/NLA 登录校验、不回退，
  显式开启后才回退一次并立即断开」，同步修正 `plugin.py` 模块说明（`remote_rdp` 1.1.1）。
- **S3 / 匿名桶打包前缀提示**：`download_prefix` 表单此前复用对象浏览的「留空为桶根」提示，
  但空前缀会被明确拒绝；现「前缀（文件夹）」独立为必填字段，提示填写如 `dir/` 的文件夹前缀
  且不支持打包整个桶，`run_action` 的拒绝文案与之一致（`storage_s3` 1.0.10、
  `storage_anon` 1.0.13）。
- **S3 / 匿名桶打包前缀按路径段匹配**：前缀没有尾 `/` 时（如 `dir`），此前用
  `startswith(prefix)` 截 key，会把 `dirty/a.txt` 截成 `ty/a.txt`；现先归一化为带尾 `/`
  的前缀，只去掉 `dir/` 部分（或恰好等于 `dir` 的对象本身），不匹配时保留完整 key
  （`storage_s3` 1.0.10、`storage_anon` 1.0.13）。
- **云厂商打包前缀按路径段匹配**：阿里云 / AWS / 腾讯云 / 华为云的 `download_prefix` 此前同样用
  `startswith(prefix)` 截 key，`prefix=dir` 会把 `dirty/b.txt` 截成 `ty/b.txt`、把 `dira.txt`
  截成 `a.txt`，还可能让不同对象在 zip 里重名；现与 S3 / 匿名桶一致，只去掉 `dir/` 这一段
  （或恰好等于 `dir` 的对象本身），不匹配时保留完整 key
  （`cloud_aliyun` 1.1.7、`cloud_aws` 1.0.7、`cloud_tencentcloud` 1.1.7、
  `cloud_huaweicloud` 1.0.7）。
- **匿名桶验证把 WAF / 代理页当「桶存在」**：此前任意 HTTP 403 都判 `invalid`「桶存在但未开放
  匿名列举」，HTML / 空正文也会命中；现仅当响应体是 S3 XML `<Error>` 且错误码为
  `AccessDenied` / `AllAccessDisabled` 时才判 `invalid`，其它 403 判 `error`「无法确认
  （可能是 WAF / 代理）」；200 `ListBucketResult` 判定不变；5xx / 401 等非 403 状态即使正文
  是 `AccessDenied` XML 也只判 `error`，不再被 XML 错误码改写成「桶存在但私有」
  （`storage_anon` 1.0.13）。
- **企业微信 Webhook 响应判定**：HTTP 200 时区分三种「无法确认」——响应不是可解析的 JSON
  （HTML / 空正文）、合法 JSON 但缺少 `errcode`、`errcode` 类型不可接受（布尔 / 浮点 /
  `null` 等）；缺业务码时不再笼统提示「不是可解析的 JSON」，改为提示「缺少 errcode 业务码」
  并附脱敏截断的原始正文，状态仍为 error（`im_wecom` 1.1.3）。
- **AWS / 阿里云 / 腾讯云「打包下载」前缀未标必填**：三家的 `download_prefix` 表单前缀此前
  不标 `required`、沿用「如 dir/sub/」占位，与 `list_objects` 的「可留空」提示混淆，但后端
  实际拒绝空前缀；现与 S3 / 匿名桶口径一致，标记「前缀（文件夹）」为必填，提示明确
  「填写要打包的文件夹前缀（如 dir/；不支持留空打包整个桶）」（`cloud_aws` 1.0.7、
  `cloud_aliyun` 1.1.7、`cloud_tencentcloud` 1.1.7）。
- **S3 / 匿名桶下载对象失败被吞**：`download_object` 在非 200 时直接读取流式响应的
  `text` 而没先 `read()`，httpx 抛 `ResponseNotRead`，异常被边界兜成「执行异常：
  ResponseNotRead」，真实的 404 / 403 错误码与消息丢失；现先读取错误体再解析（读不出来
  退回 HTTP 状态码），返回「请求失败：NoSuchKey / AccessDenied / HTTP 404」等明确失败，
  成功下载仍保持流式、不预读错误体（`storage_s3` 1.0.10、`storage_anon` 1.0.13）。
- **华为云打包前缀字段缺提示**：`download_prefix` 的「前缀（文件夹）」此前缺 `hint`、
  占位为「如 dir/sub/」，与其余五家不一致；现与 S3 / 匿名桶 / AWS / 阿里云 / 腾讯云一致
  （必填、占位「如 dir/」、提示不支持留空打包整个桶），六家表单字段逐项一致
  （`cloud_huaweicloud` 1.0.7）。
- **打包下载 zip 条目空段重名**：六个 `download_prefix` 的 `_zip_entry_name` 此前对相对路径做
  `lstrip("/")`，会把连续斜杠产生的前导空段吞掉（`dir//dup.txt` 与 `dir/dup.txt` 变成同名
  条目、`dir///a.txt` 变成 `a.txt`）；现不再吞并空段，交由既有空段校验拒绝并跳过，根前缀
  `/` 仍只去掉一层前导斜杠（`/a` → `a`）；zip-slip / 盘符 / `.` / `..` 规则不变
  （`storage_s3` 1.0.10、`storage_anon` 1.0.13、`cloud_aliyun` 1.1.7、`cloud_aws` 1.0.7、
  `cloud_tencentcloud` 1.1.7、`cloud_huaweicloud` 1.0.7）。
- **对象 key 首尾空白被裁剪**：六个对象存储实现（S3 兼容 / 匿名桶 / 阿里云 / AWS / 腾讯云 /
  华为云）此前在 XML 解析 `<Key>` 与读取 `key` / `prefix` 参数时 `.strip()`，导致列表显示的
  ` a.txt ` 被写成 `a.txt`、下载请求落到 `/a.txt`、打包 zip 条目名也被裁掉空格；现 `<Key>`
  与 `<Prefix>` 保留原文（XML 实体仍解码但不 trim），`key` / `prefix` 参数只把空字符串当
  缺失、保留前导 `/`、连续斜杠与 `.`/`..` 编码，下载 URL 中的空格编码为 `%20`
  （`/%20a.txt%20`），zip 条目保留 key 首尾空格；空 key 仍报「缺少对象 Key」，既有 zip
  安全规则不变（`storage_s3` 1.0.10、`storage_anon` 1.0.13、`cloud_aliyun` 1.1.7、
  `cloud_aws` 1.0.7、`cloud_tencentcloud` 1.1.7、`cloud_huaweicloud` 1.0.7）。
- **CLI 分组重名报错**：`group add` 或 `group update --name` 使用已存在的分组名时，此前直接
  透传 SQLite `IntegrityError: UNIQUE constraint failed: groups.name`；现 API 层先检查同名
  （并发仍由唯一约束兜底）并返回「分组名称已存在」，CLI 以可读错误退出 1。
- **CLI `export` 写入失败**：目标路径不可写（目录被同名文件占用、权限不足等）时此前抛底层
  异常 / traceback；现捕获 `OSError` 转为「写入失败：<原因>」并以退出码 1 结束，`--path -`
  与成功路径不变。
- **`--scope credentials` 加密备份无法跨保险库还原**：此前只有 `scope=all` 的备份带
  `vault.salt` / `verify_token`，仅导出凭据的加密备份在新库用 `--orig-password` 导入时
  派生不出源 key；现加密导出（无论 scope）都带这两项 KDF 材料，正确原主密码可跨库导入，
  错误密码仍报主密码不匹配；明文导出与 `scope=all` 的文档结构不变。
- **匿名桶写探测前缀尾斜杠**：`write_probe` 的 `prefix` 以 `/` 结尾（如 `probes/`）或为 `/`
  时无条件再拼 `/`，生成 `probes//` / `///` 探针键；现拼接前去掉尾部斜杠，保留前导 `/` 与
  中间连续斜杠的字面处理（`storage_anon` 1.0.13）。
- **列表行右键菜单权限探测用错 ID**：`openListContextMenu` 此前把远端结果行的 `row.id` 当作
  凭据 ID 传给 `loadCapabilities`——无 `id` 的行直接 fail-open 跳过权限探测，带远端数字 id 的
  行会查询到错误 / 不存在的凭据，导致右键菜单的 `row_actions` 过滤与空结果提示失效或按错误
  凭据；现改用当前凭据 `actionDialog.credentialId`（与 `runRowAction` 一致），
  `docs/FRONTEND.md` 同步。
- **操作菜单排序 `order: null` / 空串被当作 0**：`actionOrder` 此前对 `order: null` / `''`
  做 `Number(...)` 得到 0，把这类分组排到所有正数 `order` 之前；现 `null` / `undefined` / 空串 /
  布尔 / 非数字值一律按缺省 999 处理，`0`、负数与数字字符串保持原值。

## [1.7.0] - 2026-12-12

本版聚焦**性能与验证准确性**：启动、列表、备份、验证与 MCP 全面提速，修正一批状态误判，
并统一状态标签样式。

### 性能

- **SQLite 写入**：WAL 下改用 `synchronous=NORMAL` 并设置 `busy_timeout`；单次 commit
  从 ~4ms 降到 ~30µs，导入 2000 条凭据由 ~8.8s 降到 ~0.3s。WAL 仍保证库一致，
  只有整机断电可能回滚最后若干事务（进程崩溃不丢已提交数据）。
- **凭据列表**：掩码按「密钥指纹 + 密文摘要」缓存，重复刷新不再重复 AES 解密
  （2000 条约 44ms → 20ms）；响应去掉前端用不到的 `data_encrypted`，同样 2000 条
  的载荷由 ~1.36MB 降到 ~0.84MB。仪表盘查询不再读取密文 / 明文列。
- **插件图标**：位图统一下采样到 72px 并把结果与明暗垫底判定缓存到 `data/.icon_cache`；
  `list_plugins` 载荷由 ~744KB 降到 ~355KB，图标处理由每次启动 ~190ms 降到热启动 ~40ms。
- **启动**：插件模块改为按需加载（CLI 一次性命令与锁屏态不再导入 72 个插件模块），
  APScheduler 延迟到真正启动调度器时导入，`webbrowser` 延迟到 Web 模式打开浏览器时导入；
  CLI 冷启动约 0.50s → 0.25s，常驻内存约 54.9MB → 47.8MB。
- **插件列表不再导入模块**：`has_actions` 改为静态扫描 plugin.py 顶层定义（行首正则 +
  mtime 缓存），插件页不再为 72 个插件导入全部模块；首次加载约 59ms、之后约 8ms，
  常驻内存少约 3–6MB，插件模块只在验证 / 执行操作时按需加载。
- **MCP 子模块按需导入**：`mcp_server`（连带 asyncio / starlette，约 20ms）只在查询或
  启动 MCP 时加载，CLI 冷启动约 0.24s → 0.23s。
- **httpx 延迟加载**：`plugin_sdk` 不再在模块级导入 httpx，TLS 传输层拆到
  `backend/http_transport.py`，只在 `make_client()` 时才加载；CLI 冷启动约 0.23s → 0.17s，
  常驻内存约 47.8MB → 41.3MB。
- **凭据列表服务端分页**：新增 `list_credentials_page` / `count_credentials`。按「添加时间 /
  最后验证 / 最后有效」排序时只拉当前页与总数；名称 / 分组 / 状态排序仍切回全量 + 本地排序
  （保持中文 Collator 与「插件禁用」派生状态的语义）。批量验证 / 批量删除 / 去重对话框打开时
  按需拉一次全量；分组页的未分组数量改用 COUNT，不再为计数拉全量凭据。
- **Web 模式大响应 gzip**：`/api/call` 与备份导入 / 导出的大 JSON（≥1KB）按
  `Accept-Encoding` 压缩；SSE 事件流不经过该路径，保持实时推送。
- **模型清单缓存**：写入时清掉 7 天未命中的条目，避免密钥指纹不断累积导致缓存文件无限增长。
- **切换功能项不再整页重建**：路由视图启用 keep-alive（最多 10 个实例），切走后再回来复用
  组件与已加载数据；各页在 `onActivated` / `onDeactivated` 中恢复定时器、暂停粒子动画与日志
  自动刷新，避免后台空转。实测再次进入凭据页主线程长任务 ~297ms → 0，且不再重拉插件列表。
- **插件列表按需缓存**：凭据 / 仪表盘 / 任务页挂载时改走 `ensurePlugins()`，已有列表就不再
  重复拉取（该响应约 355KB，含 72 个插件的字段表与图标）；插件增删改仍由事件统一刷新。
- **表格列宽批量测量**：原来逐格「写样式 → 读 getBoundingClientRect → 还原」，10 行 × 9 列
  会触发上百次强制布局；改为一次改样式、一次读取、一次还原，实测该函数占用从 ~64ms 降到
  个位数毫秒。
- **MCP 列表工具载荷减半**：MCP SDK 按返回注解推断出 `{result: [...]}`，除逐条 text 外还会
  把整份列表**再序列化一遍**塞进 `structuredContent`——457 条凭据时纯属重复的约 210KB。
  列表工具（含代理列表）统一关闭结构化输出后，凭据列表响应 ~436KB → ~225KB、插件列表 ~203KB → ~113KB；
  同时列表不再读取密文列（只取 `data_plain`），批量验证启动也不再为取 id 读整库密文。
- **MCP 事件流压缩**：SSE 通道按标准 HTTP gzip 压缩（Starlette 默认排除 `text/event-stream`，
  这里显式放开）。457 条凭据的 225KB 列表结果压缩后约 20KB；客户端（httpx / 浏览器
  EventSource）按 `Content-Encoding` 自动解压，未声明 gzip 的客户端仍收原文。本机测试里
  耗时主要花在逐条解析上，这项收益体现在跨网络 / Windows 宿主这类带宽受限通道。
- **远端主机连接按时限收敛**：新增 `connect_direct`，用同一份截止时间在解析出的多个地址间
  分配预算，替代 `socket.create_connection`「每个地址各等一份超时」的行为——双栈目标不可达时
  SSH 15 秒档实际会等 30 秒（真实库一次批量验证因此多耗数分钟）。Telnet / FTP 共用的
  `open_socket` 同步受益。
- **启动导入进一步懒加载**：`backend/api.py` 把开机自启、备份、匿名模式、会话密钥、更新检查、
  调度器、插件管理器的导入移到真正使用它们的函数里；`import main` 中位由约 92ms 降到约 67ms
  （本机波动 ±10ms），CLI 一次性命令不再为更新/备份/自启付导入成本。
- **插件列表整块缓存**：`list_installed_plugins(sync=False)` 的静态部分（72 条字段表、类别图标、
  相对路径）改为建一次缓存、逐条浅拷贝返回；连续调用由 ~6.8ms 降到 ~0.02ms。所有增删/启停
  入口都经 `sync_plugins()` 失效，凭据数量仍每次现算以保证即时正确。
- **Web 模式静态资源 gzip**：dist 下的 html/js/css/svg/json 等在 Accept-Encoding 支持且非 Range
  请求时按 gzip 返回，按 (路径, mtime, 大小) 做进程内缓存；530KB 的入口 JS 压到 ~183KB、
  170KB 的 CSS 压到 ~27KB，no-store / immutable 缓存策略不变。
- **插件页首访减负**：挂载时复用 store 的 `ensurePlugins()`（不再重复拉 72 个插件），行列表加
  `content-visibility: auto`，默认设置对话框改为首次打开才加载；首访主线程长任务由 ~369ms
  降到 ~232–244ms（-34%）。
- **凭据页首访减负**：新增/默认设置/SSH 控制台/SSH 文件/批量验证对话框改为异步组件且首次打开
  才挂载（凭据页 chunk 108KB → 63KB）；目录树每个节点的 el-tooltip 改为原生 title。首访
  异步组件与依赖的求值开销减少约一半（CPU profile 的 native/program 段 266ms → 126ms）。
- **仪表盘空闲 CPU**：外圈旋转由 SVG `transform: rotate` 改为 `stroke-dashoffset` 关键帧
  （rotate 会让浏览器每帧重排整棵 SVG），粒子 Canvas 限到 30fps。仪表盘可见时 5 秒主线程
  任务时间 916ms → 272ms（约 -70%），切到其他页面后为 0 且 rAF/draw 全部停止。
- **数据库排序索引**：凭据表补 created_at / updated_at / last_verified_at 与
  (status, updated_at) 索引。2 万行实测分页排序不再走临时 B 树，深翻页 34.3ms → 2.2ms
  （-93%）；索引约占「每 2 万行 +2.6MB」，既有库下次启动自动补建（约 40ms/2 万行）。
- **备份导入导出**：导入改为分块批量落库（原来每条一次 commit + 回读整行）、按类型缓存插件
  字段表与启用状态、同库同密钥时直接复用原密文；导出改用精简查询。5 千条导入 2.63s → 0.66s
  （-75%）、2 万条 11.1s → 2.05s（-82%）；导出 -40%~-54%，备份文件字节与格式完全不变。
- **解锁到首屏**：解锁后不再串行等待托盘状态（本地同步 is_locked），并提前发起仪表盘概览请求
  与路由切换重叠。实测解锁→首屏有数据 316ms → 231ms（-27%），IPC 调用 5 次 → 4 次，
  锁定校验与错误重试路径不变。
- **日志增量解析**：日志文件只增长且前 4KB 未变时，从上次字节偏移继续解析新增行（跨块的
  traceback / 未写完的行会正确拼接）；截断、替换、轮转则回退全量解析。5MB 日志追加后的首次
  读取 174ms → 0.6～0.9ms，峰值内存 22.6MB → 0.3MB。
- **仪表盘聚合改 SQL**：状态、新鲜度、类别/分组分布改为单次分组查询，风险队列与最近验证用
  `LIMIT` 只取前 12/8 行，不再把整表元数据读进 Python 遍历。2000 条 23.5ms → 6.7ms（-71%），
  2 万条 278.6ms → 72.6ms（-74%），返回结构逐字段比对一致。
- **验证热路径缓存**：批量验证时按「凭据类型 + 代理/TLS 选择 + 全局代理 + 环境变量」缓存
  作用域解析与结果净化用的字段表；单条验证的框架开销由约 180–200µs 降到约 16–22µs
  （-88%～-92%）。解析优先级不变，预设改动最长 1 秒内生效，插件装卸/启停立即清空缓存。
- **凭据页首访继续减负**：操作列每行两个 tooltip 改为原生 title，过滤区下拉与列设置弹层
  改为关闭即卸载（首访少挂载约 160 个节点）。同一时段交错对照首访长任务中位 311ms → 220ms
  （-29%），第二次进入仍为 0。
- **验证落库与事件载荷**：单条验证复用 `update_credential` 的返回值（去掉一次重复读取），
  事件推送副本不再携带用不到的密文（多 KB 密文条目的序列化 46µs → 8µs）；验证框架段耗时
  约 -4%～-10%。`secrets` 与 `webview_cache` 改为使用时导入，`import main` 再降约 10ms。
- **后台不空转**：仪表盘在窗口隐藏时停时钟并丢弃已排队的刷新，恢复可见立即刷新一次；
  日志自动刷新隐藏时同样为 0 调用。日志页改为先渲染 200 行、「显示更多」按 200 追加，
  1000 行刷新 71ms 长任务 → 0（数据、搜索、过滤、计数语义不变）。
- **内存护栏**：插件加载失败原因表加 256 条上限（键可来自表单草稿里的任意类型）；
  长跑审计确认其余缓存均有上限（掩码 4096、作用域 2048、插件列表单例、图标按代际清空、
  任务保留 50 条、MCP 审计 5000 行）。
- **非时间排序两段式取数**：名称 / 分组 / 状态排序不再把全量完整行（含密文、明文与掩码）
  拉回前端，改为先取轻量排序键（id + 名称 / 分组 / 类型 / 状态 / 手动标记），本地用中文
  Collator 排序后只按当前页 id 取已装饰行；翻页 / 改每页条数只重取该页。2000 条实测传输
  1.0MB → 0.23MB（-77%），切页只发当前页 10 个 id。
- **生产构建基线**：用 dist + 真实后端 + 457 条沙箱跑通 Web 模式：解锁→仪表盘有数据
  152–194ms，主 bundle 184KB(gzip)，静态资源已全部按需 gzip（<1KB 除外）；唯一只在真实
  后端出现的大成本是首次插件列表 365KB（图标 data URL 占 69%），改为解锁后 2.5s 空闲窗口
  预热（慢网络 / 省流模式跳过），首次进凭据页的插件传输 209KB → 2KB。
- **插件 HTTP 连接复用**：`make_client()` 改为借用进程内共享客户端（按代理 / TLS / verify /
  重定向 / 超时分组，上限 32、空闲 5 分钟回收），退出 `with` 只归还租约不关闭连接。本地同键
  10 次请求的连接数 10 → 1，100 次同 URL 请求 1084ms → 214ms（-80%）；`VAULT_HTTP_POOL=0`
  可退回每次新建。
- **设置页单次批量读取**：新增 `get_settings_bundle()`，设置页首屏 IPC 由 18 次降到 3 次
  （bundle + 代理列表 + 托盘状态）；16 个字段与逐个 getter 逐项一致（脱敏规则不变），
  bundle 失败时自动回退逐项读取。
- **启动包拆分**：Vue 运行时拆成独立 vendor chunk，Setup 页与开屏动画模块改为按需加载。
  生产构建实测导航→解锁表单 430ms → 294ms（-31.6%），最长长任务 119ms → 86ms（-27.7%），
  首屏常驻 JS 541KB → 476KB（gzip 184KB → 166KB）；开屏仍只播一次，三种启动路径冒烟正常。
- **插件图标改用 WebP**：位图图标下采样后以 WebP(q80) 输出（SVG 原样保留，编码不可用时回退
  PNG，缓存目录换代避免读旧 PNG）。39 张位图合计 -47.9%，`list_plugins` 载荷 ~358KB → ~261KB
  （-27%）；图标实际显示约 40px，对照图未见质量差异。
- **Web 大响应不堵事件循环**：Web 模式序列化大容器时按顶层子项分块、块间让出事件循环，
  ≥64KB 的响应把 gzip 放到线程池。366KB 响应期间事件循环最大停顿 14.7ms → 1.5ms（-90%），
  请求总耗时不回退，响应字节与 Content-Encoding 语义不变。
- **批量/删除/去重对话框按需轻量取数**：新增候选清单接口（只含 id / 名称 / 类型 / 分组 /
  状态），候选列表每页 100 行、勾选跨页保留，去重结果默认显示前 100 组可展开。2 万条实测
  对话框打开主线程长任务 11.1s → 0.13s，候选负载 8.54MB → 2.66MB（gzip -70%）；1 千 / 5 千
  条同样受益，规模越大越明显。
- **排序索引补齐**：「最后有效」也是列表排序项，补 `idx_credentials_last_valid`；此前该
  排序会退回全表扫描 + 临时 B 树（2 万行约 9.9ms，补索引后约 0.1ms）。
- **日志页切页卡顿**：MCP 审计卡片改为滚动到附近才挂载（el-table 首次挂载与数百行渲染是切页
  卡顿主因），切回日志页时 30 秒内不重复拉取；首次渲染窗口与默认行数收敛，进入页面先画一帧
  再取数。实测 300 条审计 + 200 行日志：切换日志页主线程长任务约 1.2s/次 → 首次 79ms、
  再次切换 0。

### 变更

- 日志内容先显示 200 行，其余点「显示更多」按 200 条追加；搜索、级别过滤、复制与计数仍
  作用于取回的全部日志。刷新/筛选后会回到首屏 200 行，避免上千行同时进 DOM。
- 凭据目录树悬停提示由 Element Plus tooltip 改为原生 `title`（内容仍是 `plugins/<路径>`，
  上百个节点不再各建一个 popper 实例）。
- 批量验证 / 批量删除 / 去重对话框的候选清单改为每页 100 行渲染（全选与勾选状态仍作用于
  当前筛选下的全部凭据）；去重结果默认展示前 100 组，可点「显示全部」展开。
- **状态标签样式统一**：所有入库状态（有效 / 受限 / 失效 / 异常 / 未验证）改为同一种「浅色底 +
  彩色文字 + 同色描边」的胶囊样式（12% / 26% 透明度），不再有的实心、有的描边。
- **「受限」独立配色**：改用主题专用的 `--v-restricted`（青 / 紫系），不再借用品牌主色——
  默认黑曜主题的主色是青柠绿，会和「有效」的绿色撞色，也导致该标签与其他状态样式不一致。
  仪表盘状态分布与状态环同步。

### 修复

- **`restricted`（有效但受限）状态**：部分插件会返回 `restricted`（配额超限 / IP 白名单 /
  权限不足），但此前只有 valid/invalid/error/unknown 是一等状态——列表显示英文原文、状态
  筛选选不到、仪表盘把它并进「未知」、手动标记也被拒绝。现在前后端都把它当作正式状态：
  显示「受限」、可筛选 / 手动标记、仪表盘单独计数并计入有效时间（仍不计入健康度）。
- **Gemini 403/429 误判**：`SERVICE_DISABLED`（项目未启用 Gemini API）、`ACCESS_DENIED` /
  `PERMISSION_DENIED`（权限/来源受限）此前判「错误」，实际 Key 已被识别，现判「受限」；
  `reported as leaked` / Key 过期等改为「无效」；429 不再直接判有效，改为「受限」并提示
  未能确认鉴权。
- **兼容接口 429/400 判定**：`GET /models` 返回 429 时不再判有效（中转站可能先限流后鉴权，
  曾把百度千帆的 `invalid_iam_token` Key 判成有效），改为「受限」；400 正文含
  `Please pass a valid API key` / `invalid_iam_token` 等明确鉴权文案时判无效；
  `/models` 404/405 且填写了「探测使用的模型」时自动改用最小对话探测。
- **受限标签显示为品牌绿且样式不同**：`styles/base.css` 里针对 `.el-tag--primary` 的浅底描边
  规则覆盖了状态标签，而「受限」用的是类型 `primary`（即主题品牌色）。现为状态标签改用内联
  颜色变量并让该规则只作用于非状态标签，五个状态样式一致、颜色各自可辨。

## [1.6.0] - 2026-12-03

### 新增

- **凭据值复制**：新增 / 编辑凭据表单的文本、URL、多行与敏感字段在输入框内右侧新增仅图标
  复制入口（与密码框的小眼睛并列，眼睛在左、复制在右），点击即可把当前值写入剪贴板；
  备注不是凭据值，不提供复制。
- **百度网盘**：新增「网盘」类别与百度网盘插件，验证 access_token 有效性，并提供账号信息
  （含容量）、文件列表（目录下钻）、文件搜索、文件详情与**文件下载**（流式落盘、可取消）。
- **火山引擎 STS 临时凭据**：凭据新增可选 `Session Token` 字段。STS 临时凭据
  （AccessKeyId 以 `AKTP` 开头）需一并填写，签名时附带 `X-Security-Token`；长期 AK/SK
  留空即可。令牌过期会判为失效并给出原因。
- **智谱 GLM 账务、双端点与 Coding Plan**：验证通过后调用控制台财务接口
  `query-customer-account-report`，在「附加信息」展示可用余额（国内站 CNY / Z.ai USD）；
  先查 Coding Plan（订阅列表 + 配额接口），有有效套餐时显示套餐与窗口额度，无套餐只展示
  余额，套餐账号不再因按量付费余额为 0 被误判欠费。按 Base URL 自动识别 OpenAI 兼容
  （`/api/paas/v4`）与 Anthropic 兼容（`/api/anthropic`，Claude Code）端点；Anthropic 端点
  缺少 Coding Plan 时的 429（code `1309`）判为「无可用套餐/订阅」而非限流。
- **MCP 凭据出口设置**：`vault_create_credential` 新增可选 `proxy_mode` / `proxy_id`
  （跟随默认 / 直连 / 指定代理）；`vault_import_credentials` 也可给整批导入统一指定出口。
  创建、修改与导入都会校验代理保留键：模式非法、`proxy` 缺 id、指向不存在的代理一律拒绝，
  不再静默降级成直连。
- **MiniMax M Plan 套餐额度**：M Plan 套餐 Key 验证后查询
  `GET {origin}/v1/token_plan/remains`，附加信息显示「套餐 MiniMax M Plan / 五小时剩余 /
  周剩余」；无套餐的 Key 不误报，欠费探测也不会再覆盖套餐结论。
- **小米 MiMo 余额与套餐**：`sk-` Key 查询 `GET /v1/platform/balance`（现金 + 赠送余额），
  `tp-/ttp-` Key 查询 `GET {token-plan区域主机}/v1/platform/token_plan`（套餐名 / 本周期剩余 /
  到期时间）；按官方 V2.2.0 文档接入，库中暂无真实 MiMo Key 可实测。
- **New API Key 信息与可调用模型**：优先读取 `GET /api/usage/token/`（已用额度 / 到期 /
  模型限制 / 令牌额度，可选账号额度），`unlimited_quota=true` 时改用 `user_quota` 展示账号
  余额；额度按 `/api/status` 的 `quota_per_unit` / `quota_display_type` 换算，billing 接口
  仅作兜底。裸域名自动补 `/v1`（此前打到前端 HTML，验证误判有效且模型列表为空）。模型列表
  只保留该 Key 所在分组与 `model_limits` 范围内的模型（不按模型模态过滤）。
- **百炼 Token Plan 支持**：Base URL 下拉新增「百炼 Token Plan · 华北2（北京）/ 新加坡
  （国际）」；自动识别 `sk-sp-` 套餐 Key，配错端点或地域时给出可操作提示（不再误报
  「凭证无效」），验证通过后附加信息显示「套餐 百炼 Token Plan」；模型与对话沿用 OpenAI
  兼容路径。套餐额度仍需阿里云 AK/SK 查控制台，推理 Key 本身无额度接口。
- **操作对话框返回上一级**：从列表行打开的表单 / 对话保存上一份列表快照，顶部提供
  「返回上一级」，原样还原下钻栈与查询表单且不重新请求；执行中禁用该按钮。列表下钻点
  「返回」时同步还原「目录」等查询条件。

### 变更

- 移除编辑凭据表单中关于手动状态与重新验证默认值的提示文字。
- **智谱 GLM 附加信息**：官方端点不再执行对话欠费探测（附加信息不会出现「实测 /
  chat_probe」行）；有套餐时按「余额 / 套餐 / 五小时剩余 / 周剩余」分行展示，配额接口的
  已用百分比换算成剩余。
- **对话探测统一跳过已查到账务的凭据**：验证结果里已有余额（`balance`）、用量
  （`usage_rate` / `usage_label`）、套餐（`plan` / `套餐*` / `*剩余`）时不再执行
  `probe_chat`，避免多消耗一次对话额度，也避免「实测」结论覆盖余额与套餐；
  DeepSeek、Moonshot、OpenRouter、LiteLLM、New API、兼容接口的提示同步。
- **MCP「导入备份」更名为「导入凭据」**：工具名改为 `vault_import_credentials`，
  显示名与说明同步为「导入凭据」；旧的工具权限记录在启动时自动清理，客户端需重新连接一次。
- **LLM 账务接口核对**：逐一核对现有 LLM 插件，确认 DashScope / 火山方舟 / SenseNova /
  NVIDIA / 华为 MaaS / OpenAI / Gemini / Anthropic / 硅基流动 / 文心等没有 API Key 可查的
  余额或套餐接口（仅控制台、AK/SK 控制面或登录态）；相关结论已写入插件文档。

### 修复

- **HTTP 200 包业务鉴权失败的误判**：部分网关（z.ai / bigmodel 的 Anthropic 兼容 `/v1/models`）
  在 Key 过期时返回 HTTP 200 + `{"code":401,"msg":"token expired or incorrect"}`，探针只看
  状态码会把过期 Key 判为「有效」。现解析正文的业务码 401/403、`success=false` / `error`
  与鉴权文案，判为「凭证无效」；正常模型列表与对话响应不受影响。
- **Gemini 模型列表与默认模型**：`/models` 未传 `pageSize`/未翻页（62 个模型只拿到 50 个），
  且未按 `supportedGenerationMethods` 过滤非文本模型；默认模型取字母序首项，恰好命中仅支持
  Interactions API 的 `antigravity`，简单对话直接 400。现改为分页拉全、过滤
  embedding/TTS/image/omni/antigravity/deep-research 等非文本族，稳定 `*-latest` 别名优先排序；
  默认模型失败时按错误码回退下一个候选，并把 404 项目退役、400 Interactions-only、400 TTS 模态、
  429 免费层配额 0 分别给出准确提示。
- **SSH 文件管理无法列出非 UTF-8 文件名**：服务器用 GB18030 / GBK 编码文件名时，目录列表
  因 `'utf-8' codec can't decode` 直接失败；现按 UTF-8 → GB18030 → Latin-1 宽松解码显示，
  读写 / 下载 / 删除 / 重命名时回传原始字节，正常 UTF-8 服务器行为不变。
- **SSH 控制台长路径挤占输入框**：输入行左侧的提示在路径过长时压缩为 `…/尾部路径`
  （完整路径悬停可见），并单独固定 `$` 提示符，命令输入框不再被压到难以输入。

## [1.5.3] - 2026-11-06

### 新增

- **MCP 操作日志**：日志页新增审计面板，记录每次 MCP 工具调用的来源 IP、函数名、操作描述、
  已脱敏参数与返回结果、成功 / 失败、耗时与错误摘要；保留最近 5000 条，支持搜索与清空。
- **企业微信操作**：应用态支持获取调用凭据、部门列表、成员列表、客户联系成员、成员外部联系人；
  群机器人支持发送文本消息（写操作）。
- **批量验证取消**：运行中的批量验证横幅新增「取消」，可中断当前任务；已开始的几条会跑完，
  剩余任务不再执行，结果横幅显示「已取消（已处理 n/m）」。
- **国信证券（交易所）**：支持两种密钥种类——Skill 网关 `GS_API_KEY`（用只读行情接口验证，
  可选 `tx_skills` / `coze_skills` 渠道）与开放 API AK/SK（按官方规范做 HMAC-SHA256 签名，
  可配置验证接口与项目路由头；未配置接口时只保存、不判定有效性）。
- **兼容接口扩展**：新增 OpenAI Responses（`/responses`）格式与「额外请求头」字段，可验证
  opencode 等需要会话头的网关；Responses 格式需填写探测模型。
- **仪表盘**：解锁后的默认首页（Vault Core HUD）。中央状态环 + 轨道粒子，展示健康度、状态 / 新鲜度分布、
  类别与分组分布、风险队列、最近验证、后台任务，以及 MCP / 代理 / TLS / 匿名模式等系统状态；
  验证、任务、插件、代理变化自动刷新。「批量验证」与凭据管理共用同一对话框（勾选范围 / 并发 / 超时）。
  各显示模块可在「自定义」中单独隐藏，偏好保存在本机。
  零图表依赖（SVG + Canvas），粒子固定亮度、不做闪烁；跟随主题与减少动效设置。
- **匿名模式**：系统设置可开启；开启后任何未配置代理的凭据验证与操作都会在发起请求前被拒绝。
- **Telnet / RDP / FTP 凭据**：主机管理分类新增 Telnet（实际登录校验）、RDP（CredSSP/NLA 登录校验，默认不回退完整登录以减少目标侧记录）、FTP / FTPS（显式 / 隐式 FTPS 登录验证）；均支持代理与代理链。
- **SSH 文件管理**：SSH 凭据「操作」新增文件管理，经 SFTP 浏览目录、预览 / 编辑文本、预览图片、下载、上传、
  新建文件 / 文件夹、重命名与删除文件或目录（单文件 20MB 上限）；列表行改为右键唤出子功能栏执行打开 / 下载 / 重命名 / 删除；
  会话只认证、不启动 shell。
- **手动设置凭据状态**：编辑凭据弹窗内可手动标记为有效 / 失效 / 错误 / 未验证并填写说明；
  手动状态在下一次实际验证时被覆盖，不修改最后验证 / 最后有效时间；
  「保存后重新验证」默认不勾选。
- **百度 AI 开放平台**：原「百度人脸」升级为平台级插件（`api_baidu_ai`）。支持
  API Key + Secret Key 与**直填 access_token** 两种密钥种类；「操作」新增权限枚举
  （逐个只读探测人脸 / OCR / 图像识别 / NLP / 文心）、人脸库分组与成员列表，
  AK/SK 模式可换取新 access_token 并写回本凭据。人脸等操作按真实权限自动显隐。
- **敏感值预览开关**：系统设置新增「展示敏感值预览」，默认开启；关闭后凭据列表与去重结果中的
  预览位置统一显示 `******`。

### 变更

- **日志页**：日志内容改为最新在上、旧日志在下；「日志内容」与「MCP 操作日志」各有一个
  「刷新」按钮（与「清空」同位置）；「日志配置」新增页面级「自动刷新」开关与间隔
  （5 / 10 / 30 / 60 秒），同时刷新两个面板，且只在日志页可见时运行，
  离开页面或窗口切到后台即暂停，避免无意义请求。
- **删除验证代理**：先列出正在使用该代理的凭据与类别 / 插件默认设置；确认后先把这些引用
  恢复为初始设置，再删除代理。被代理链引用的成员仍拒绝删除。
- **全局顶栏移除**：MCP 状态与最小化到托盘移入左侧栏底部，锁定按钮放在侧栏工具条右侧
  （仅图标），内容区增加约 62px 高度；页面名称继续由各页自身的标题呈现。
- **仪表盘状态点**：SYSTEM 列表条目前的圆点统一为绿色，不再按运行 / 停止切换颜色。
- **界面动效统一**：时长收紧为 140 / 200 / 280ms 三档，进入 / 退出改用强 ease-out 曲线；
  弹窗与消息去掉回弹；按钮按下改为 `scale(0.97)` 反馈；悬停位移仅精确指针生效；
  仪表盘数字与图表过渡同步缩短。
- **凭据管理分组筛选**：支持直接输入按分组名称匹配；下拉高度限制为 240px，分组过多时内部滚动。
- **默认首页改为仪表盘**：解锁 / 认证完成后进入仪表盘；侧栏新增「仪表盘」并默认置顶，
  旧版保存的自定义菜单顺序会把它补到最前。
- **列表类操作**（对象存储桶 / 对象浏览等）：移除行内「操作」列，改为双击打开（桶 / 文件夹）、
  右键菜单执行下载 / 打包下载等可用动作。

### 性能

- **前端按需加载**：非首屏路由改为懒加载，首屏 JS 由约 946 KB 降到约 526 KB
  （gzip 316 KB → 181 KB），CSS 由 289 KB 降到 170 KB；启动与托盘恢复只解析当前页面代码。
  侧栏悬停/聚焦时立即预取目标页面，解锁后再利用空闲时间逐个预取其余页面，
  避免首次切换功能卡时临时解析 chunk 造成卡顿。
- **插件列表不再每次重扫**：页面切换 / 凭据增改删只读插件表，不再重执行全部插件模块、
  清空图标缓存并逐条查询凭据；凭据数量改为一条 `GROUP BY` 聚合。插件管理页「刷新」
  仍会显式重扫 `plugins/` 目录。实测重复加载由约 100–200 ms 降到约 5 ms。
- **空闲锁定看门狗按需启动**：自动锁定关闭（默认）或开启「不锁定」时不再常驻轮询，
  省去每天约 8,640 次唤醒与 17,000 余次 SQLite 查询；修改设置时即时启停。
- **日志解析缓存**：`read_logs` 按文件路径 / mtime / size 缓存解析结果，文件未变化时
  直接复用；1.4 MB 日志重复读取由约 24 ms 降到约 0.2 ms，日志页自动刷新不再反复全量解析。
- **MCP 操作日志瘦身**：列表只返回 200 字符预览，展开行按 id 懒取完整参数/结果；
  200 行响应约 2.3 MB → 124 KB。保留清理改为 rowid 区间删除，避免每次写入全表反连接。
- **前台刷新去重**：窗口 focus 与 visibilitychange 共用 5 秒节流，避免切回窗口时把全量凭据
  拉两遍；仪表盘时钟在页面隐藏时停表，DashboardCore 复用缓存的媒体查询对象。

### 修复

- 日志页 `onMounted` 不再先等待三次 IPC 再注册自动刷新定时器与 `visibilitychange` 监听，
  消除「请求返回前离开页面」时定时器 / 监听器残留并持续拉取日志的竞态。
- `init_db()` 不再把已有语义化版本的旧库直接标成当前 `SCHEMA_VERSION`：版本推进只由迁移
  运行器负责，避免「结构未迁移却被当作最新」导致新列缺失、MCP 审计等写入静默失败。
- 批量验证横幅覆盖整个工作区：移除全局顶栏后 `el-container` 不再自动进入竖向排列，
  改为显式 `direction="vertical"`，横幅恢复为内容区顶部的一行提示。
- 仪表盘在窗口宽度不超过 1280px、`CATEGORY DISTRIBUTION / RISK QUEUE / RECENT ACTIVITY /
  GROUP MATRIX` 改为竖排时，卡片被 `flex-basis: 0` 压成只有标题的高度、条目不可见；
  竖排时改为按内容高度排布。
- 兼容接口的账户级错误不再误判：`402`、余额不足与「无可用订阅」判为凭证有效但受限，
  不再显示 `invalid` / 无法确认；Anthropic 站点缺少 `/models` 时自动改用 `/v1/messages`
  发一次最小对话完成验证。
- 「验证通过后再发一次对话探测」不再以「余额未知」为前提：`/models` 与余额接口都正常、
  但对话渠道已失效（上游 Key 失效、无可用渠道）时也会实测。实测 401/403 判为凭据无效，
  503 等信息判为无法确认，不再继续显示「凭证有效」。
- SMTP 验证在 QQ 等服务器返回 `535` 后立即断开连接时，只显示「Connection unexpectedly closed」，
  看不到真实的认证失败原因。现在优先手工 `AUTH LOGIN` 读取服务端返回码，`535` 明确判为认证失败；
  真正在认证阶段断连时给出「授权码错误 / 账号未开启 SMTP / 登录频率限制」的提示。
- Gemini 对 `API_KEY_SERVICE_BLOCKED` 等被 API 限制的 Key 只提示「无法确认」。现在明确提示
  「API Key 有效，但被 API 限制禁止调用 Gemini API」，并给出检查 API 限制 / 项目启用的方向。
- 凭据写入缺少统一取值校验：MCP 更新、备份导入与插件操作回写等非表单路径可写入插件字段表之外的
  值（例如 SSH 的 `auth_type` 写成 `private_key`），导致后续校验按非法值运行。现在所有写入都走
  同一套字段校验（select 选项、number 类型、未知字段、名称长度），MCP 更新与分组创建不再绕过 API；
  被禁用插件的已有凭据仍可正常编辑。
- 去重误判：同一密码 / 密钥用于不同主机、端口、用户名、端点或项目时不再判为重复。去重扫描按
  「凭据类型 + 目标字段 + 敏感值」分组，备份导入的重复跳过同样按目标判定；去重结果会显示目标依据。
- 匿名模式在「库里已配置全局代理、但当前进程环境变量未同步」时（MCP / CLI / 子进程，或设置变更后
  未同步的进程）会把请求误判为直连并拒绝。现在解析最终出口时会回落到库中的全局默认代理，
  校验与实际请求使用同一出口。
- SSH 文件管理的新建 / 重命名在桌面与 Web 模式下报「后端未实现接口」：补齐 `VaultApi` 桥接方法，
  并新增前后端桥接面一致性测试。
- 列表下钻的面包屑重复显示同一操作名（如「匿名浏览对象/匿名浏览对象/…」）：改为显示所进入的
  桶 / 文件夹名称。
- 开发模式的内存 Mock 补齐缺失的后端方法（后台任务、全局 TLS、类别 / 插件默认设置、MCP 监听地址、
  更新令牌、另存为、简易操作能力探测等），`npm run dev` 下相关页面不再报「后端未实现接口」。

### 数据库

- 新增 `mcp_operation_logs` 表（`SCHEMA_VERSION` 1.2.3 → 1.2.4），保存已脱敏的 MCP 操作审计
  （来源 IP、参数、返回结果）；迁移脚本 `scripts/migrations/m_1.2.2__to_1.2.3.py`、
  `scripts/migrations/m_1.2.3__to_1.2.4.py`。
- 插件类型 `api_baidu_face` 改名为 `api_baidu_ai`（`SCHEMA_VERSION` 1.2.4 → 1.2.5）：
  迁移脚本同步凭据、定时计划、插件默认设置与 `.state.json` 禁用状态；
  旧备份导入时类型自动归一，旧凭据数据自动补 `auth_mode=ak_sk`。
- 百度 AI 插件目录由 `api/baidu_face` 迁到 `api/baidu_ai`（`SCHEMA_VERSION` 1.2.5 → 1.2.6）：
  确认新目录就位后删除退役旧目录并更新 `plugins.plugin_path`。

## [1.5.2] - 2026-11-01

### 新增

- **SSH 凭据**：支持密码 / 私钥（含私钥口令、公钥备查）认证，验证结果展示登录用户与 SSH 版本；
  私钥验证默认使用 PK_OK 查询（只确认公钥是否被接受，不完成登录，通常不产生 Accepted 记录），
  服务器不支持查询时自动回退完整认证，可在凭据字段中关闭。
  凭据「操作」中提供交互式 SSH 控制台（会话仅存内存，关闭窗口 / 空闲 30 分钟自动断开）。
  控制台采用非交互 `sh` 静默会话（不申请 PTY），连接成功后自动关闭目标端命令历史
  （`HISTFILE=/dev/null`）；输出不含提示符与输入回显，可直接选择复制，并对命令、错误 / 警告
  做高亮。可切换「交互模式（PTY）」申请伪终端并使用登录 shell 环境，切换后自动重连。
- **代理链**：可把多个已保存代理按顺序串联（A → B → C），作为普通代理用于全局默认、单条凭据
  或更新；程序在本机启动 SOCKS5 转发器逐跳建连，成员只支持 http / socks4 / socks5。
- **不锁定**：开启后不会因空闲或重启而锁定，只有手动「立即锁定」才清除密钥。为支持重启恢复，
  解锁密钥交给系统凭据保护（Windows DPAPI / macOS 钥匙串 / Linux Secret Service；Linux 无
  Secret Service 时退化为本机绑定加密文件）。仅桌面端与 Web 模式生效，CLI 不读取持久化密钥。
- **开机自启静默启动**：当「关闭主窗口时」为「后台运行（最小化到托盘）」且已开启开机自启时，
  登录后直接驻留托盘，不再弹出主窗口。仅桌面端生效。

### 变更

- 凭据列表的敏感值预览调整：长度不超过 10 位的值显示前 4 位；更长的仍保留首 6 位与末 4 位。

### 修复

- 修复升级 / 测试版更新后 WebView 缓存导致「后端已是新版本、界面还是旧的」的问题：
  构建版本变化时自动清理页面与脚本缓存，保留主题、列顺序等界面偏好。

## [1.5.1] - 2026-10-25

### 新增

- **开屏动画**：桌面端与 Web 端启动时播放「UNSEAL」开屏动画；保险库锁定或尚未创建时，
  解锁 / 创建主密码表单直接嵌在开屏右侧，成功后转场进入主界面。窗口小于 1024×600 自动跳过，
  可在「系统设置 → 外观」禁用。
- **总是展示开屏动画**：默认关闭；开启后桌面端每次从托盘唤出、Web 端每次刷新页面都会重播。
  「禁用开屏动画」开启时该选项不可用。

### 变更

- 独立解锁 / 创建主密码页改为与开屏一致的静态战术风格：星野背景、四角取景框、品牌字排版，
  错误提示使用红色语义。

### 修复

- 修复居中消息条入场时先偏右再回正的问题。

## [1.5.0] - 2026-10-25

### 升级提示

> **1.5.0 涉及底层架构调整：发行形态改为「启动器 + `runtime/`」，与 1.4.7 及更早版本的更新器不兼容。**
> 请勿从旧版本使用应用内更新升级到 1.5.0；建议重新下载 1.5.0 发行包，解压后替换程序目录。
> 原 `data/`（以及自定义数据目录与入口目录的 `keyrealm.conf.json`）保留即可。

### 新增

- **CLI 模式**：与桌面版共用同一套后端，`Keyrealm-CLI <命令>` / `Keyrealm --cli <命令>`
  可直接完成凭据增删改查、验证、插件启停、分组、代理 / TLS、备份导入导出、去重、日志等操作；
  普通命令不监听端口。
- **Web 模式**：`--web` 通过浏览器操作完整界面；`web-bridge.js` 把 pywebview API 映射为 HTTP RPC，
  SSE 推送同名事件；备份 / 下载类操作适配浏览器文件选择与下载。
- **CLI MCP**：`mcp status|start|token|permissions|permission`，可前台启动 MCP 并显示 / 轮换 Token。
- **数据目录可配置**：CLI `--data-dir`（一次性）→ 入口目录 `keyrealm.conf.json` → 默认
  `<入口>/data`；桌面版与其他 CLI 命令共用同一份配置。新增 `data-dir show|set|clear`。
- **CLI 自更新**：`self-update check|install|status`，正式版选择 `-cli` 资产，测试版从源码构建。
- **CLI 发布包**：`scripts/build.py --cli` 与 CI 的 `-cli` 资产；不打包 pywebview / PySide6 / 托盘。

### 变更

- **发行形态改为「启动器 + onedir」**：根目录的 `Keyrealm`（`Keyrealm-CLI`）是只依赖标准库的
  启动器，应用本体与依赖放进 `runtime/`。启动时直接从磁盘加载，不再把整包解压到临时目录，
  `--version` / `status` 等命令的启动耗时明显下降；桌面版与 CLI 版采用同一布局。
- **更新由启动器安装**：应用退出后，启动器**占住单实例锁**、整体替换 `runtime/`，再由新运行时
  完成数据库迁移；迁移成功后启动器释放锁并重启应用。运行中的应用不再需要替换自己所在的程序
  目录；旧运行时保留为 `runtime.old/`，新运行时正常启动后才清理。
- 发行包中的符号链接按真实链接条目存储，不再附带 `.update-meta/symlinks.json`，也不再产生
  重复的链接目标文件。
- 源码运行桌面窗口必须显式 `--gui`；冻结桌面包双击仍直接开窗口。
- 单实例锁固定在程序入口目录，不随数据目录移动。
- 更新进程显式继承当前数据目录；CLI / Web 的重启参数会被保留。

### 修复

- Windows 桌面版从命令行执行 `--version` / `--help` / `--print-paths` 时没有控制台输出；
  现在启动器与运行时都会先附着父控制台。
- MCP SSE 在 Starlette 1.7 下因 `BaseHTTPMiddleware` 包装长连接返回 500；改为纯 ASGI Bearer 鉴权。
- MCP 停止状态错误显示默认 `127.0.0.1:8765`；改为使用保存的监听地址。
- 冻结包漏收插件使用的 `xml.etree` 等标准库子模块，导致部分插件加载失败。
- Web / CLI 模式下 `import pystray` 在无 `DISPLAY` 环境崩溃；托盘与 GUI 依赖改为按需导入。
- 插件管理连续点击「禁用」触发重复请求与连续弹窗；同一插件切换期间禁用按钮。

## [1.4.7] - 2026-10-19

### 新增

- **小米 MiMo 插件**：支持按量付费（`sk-`，默认 `api.xiaomimimo.com/v1`）与 Token Plan
  （`tp-` / `ttp-`，中国 / 新加坡 / 阿姆斯特丹专属地址），内置对应 Base URL 预设。验证走
  OpenAI 兼容路径，按 Key 前缀在附加信息标注计费方式；模型列表自动过滤 ASR / TTS 等非对话模型。
- **LiteLLM API 插件**：验证 LiteLLM Proxy 的虚拟 Key，并在验证通过后查询 `/key/info`，展示
  该 Key 的累计消费（`spend`）、预算上限（`max_budget`）与剩余额度；`max_budget` 为 null 时显示
  「无上限」。Base URL 只填域名时自动补 `/v1`，避免命中站点首页造成误判；余额查询失败不影响验证结论。
- **README 顶部添加项目 logo**。

### 变更

- **中转类插件统一命名**：`LiteLLM 中转` → **LiteLLM API**、`New API 中转站` → **New API**、
  `第三方中转` → **兼容接口**。`credential_type` 保持不变，已有凭据无需迁移。

### 修复

- **LiteLLM 插件加载失败**：模块级 `quota_probe` 引用了尚未定义的 `_api_base`，导致插件加载时报
  `NameError`；已调整定义顺序。

## [1.4.6] - 2026-10-18

### 新增

- **端点地址支持「可输入 + 官方预设下拉」**：manifest 新增 `fields[].presets`，Base URL / SMTP 服务器 /
  S3 端点这类字段在凭据表单与「默认设置」对话框中渲染为可自由输入的自动完成框；内置 23 个插件的
  官方端点预设（LLM 国内/国际站与 Token Plan、7 家 SMTP、8 个 AWS S3 区域）。Webhook、通用中转站、
  匿名桶等由用户自行决定的地址保持普通输入。
- **更新准备完成后询问是否重启**：应用内准备（下载 / 构建）成功后弹窗选择「立即重启」或「稍后」。
  选「稍后」不退出程序，准备产物保留 7 天；下次更新先校验版本 / commit 仍匹配，命中就跳过下载与
  构建，检查结果也会标出「本地已有准备完成但未安装的更新」。
- **华为云 MaaS 支持 Token Plan**：新增 `https://api.modelarts-maas.com/plan/v2` 预设。Plan 端点
  不保证提供 `/models`，校验时先试模型列表、失败则用官方套餐模型发最小对话请求，区分 401 / 402 /
  429（额度用尽）/ 81004（未开通或模型不在套餐），并在附加信息显示「套餐: Token Plan」。
- **新应用标识**：程序图标、托盘图标（保留绿/蓝/红/灰状态语义）、解锁页与初始化页统一换成新的
  K+锁标识；`design/icon-source.png` 作为母版，`scripts/make_icon.py` 由它生成全部尺寸。
- **更多插件附加信息**：Firecrawl 显示剩余额度与使用率；Tavily / 阿里云 / 腾讯云显示账户余额；
  高德 / 百度 / 腾讯地图由「验证出口的 IP 归属地」改为凭据自身属性（Key 类型、签名状态）。
- **凭据列表**：列宽按内容自适应并铺满页面；分页支持输入页码跳转；操作列按钮改 2×2 排布并补齐
  图标与文字。
- **关于页**：补充作者与项目主页（交系统浏览器打开）；MCP 服务显示 `host:port`。

### 变更

- **任务页**：「定时验证计划」置顶，「后台任务」下移。
- **端点预设下拉的排版**：URL 为主体（14px 主色），说明文字以小字置于下一行，候选之间留出间距。
- **更新产物有效期**：24 小时 → 7 天（配合「稍后重启」的复用）。

### 修复

- **托盘唤出后窗口缩回普通尺寸**：pywebview 的 `restore()` 会取消最大化（Windows / Qt 均如此），
  改为用窗口事件跟踪最大化/最小化状态，按需 `maximize()` / `restore()`；重复启动的 `SW_RESTORE`
  同样改为只在最小化时使用。
- **解锁 / 初始化页 logo 描边缺上边**：绝对定位描边叠加带 `filter` 的图片时，部分 WebView 内核
  的绘制顺序会裁掉顶部；改为容器自身的 `border`，四边稳定显示。
- **凭据表表头过高**：行高变量误命中表头 `.cell`，表头固定 38px，数据行不受影响。
- **华为云 MaaS「未开通预置服务」只显示「异常」**：欠费探测识别 `ModelArts.81004`，明确显示
  「未开通」及原因，不再落到含糊的异常态。

## [1.4.5] - 2026-10-16

### 新增

- **Linux「GTK 专项包」**：`Keyrealm-<版本>-linux-gtk-<系统>-<架构>.zip`（首批 `ubuntu22.04`）——
  界面后端走系统的 **WebKitGTK**（体积小、不依赖 GL），与既有的 **Qt 通用版**并存。它**只在构建
  它的那个发行版上稳**（gi / glib / WebKit 都来自构建机），故包名带构建系统；矩阵与选档规则见
  [docs/LINUX_GTK_MATRIX.md](docs/LINUX_GTK_MATRIX.md)。
- **CI 构建后冒烟**：Linux 两个档在构建完成后各跑一次 `--print-paths`（xvfb 下），验证冻结包能启动、
  能加载界面后端——把「跨发行版跑不出来」的那部分结论固化进流水线。

### 变更

- **凭据列表的列设置默认隐藏「分组 / 添加时间 / 最后验证」**（首次使用生效；已有配置不受影响）。
- README 的「下载与安装」拆成「预编译包 / 源码」两条线，新增「程序更新」一节；各发行版的 GTK
  系统包与 CentOS 8 的注意事项移到 CONTRIBUTING。

### 修复

- **Linux 程序内「正式版更新」找不到包**：`platform_pkg()` 原先返回 `linux-x64`，与 CI 实际产物名
  （`linux-general-x86_64` / `linux-gtk-<系统>-x86_64`）对不上。改为构建时把 `LINUX_FLAVOR` 烘进包、
  更新时按它拼包名（同档升级）。
- **缺 `libxcb-cursor` 时给出错误指引**：Qt 6.5 起 xcb 平台插件需要该库，缺了窗口起不来，但报错
  文本也含 "Qt"，会被「后端都没装」的判定吞掉、让用户去装后端（装了也没用）。现单独识别并给
  对应安装命令。
- **「添加凭据」弹窗内容超长时「保存」按钮被挤出视口**：弹窗限高 88vh、内容区内部滚动。

## [1.4.4] - 2026-10-16

### 新增

- **Linux 通用版预编译包**：`Keyrealm-<版本>-linux-general-x86_64.zip` —— 界面后端用 **Qt**，
  PyInstaller 把 PySide6 整包收进去 → **自包含**，不依赖宿主机的 GTK/WebKit，解压即用。
  基线 **glibc ≥ 2.35**（构建机 ubuntu-22.04；更老的发行版仍从源码运行）。此前 Linux
  只能从源码跑。
- **Release 流水线新增 Linux runner**（`ubuntu-22.04`）：与 Windows / macOS 一起并行构建；
  **手动触发**（Actions → Run workflow）时产物名回落到应用版本号（`Keyrealm-1.4.4-…` 而非
  `Keyrealm-dev-…`），测试包不必等到打 tag 才认得出是哪个版本。

### 变更

- README：平台标识补上 **Linux**；Linux 段从「暂无预编译包」改为「下载通用版」，
  并写明 glibc 基线与「更老发行版走源码」的分流。

### 修复

- **Linux（Qt 后端）在 WSL / 无 GPU / 虚拟机 / 远程 X 上显示不出主窗口**：Qt 6 的 WebEngine
  内部走 Qt Quick 渲染栈，RHI 建不出 GL context 时报 `QQuickWidget: Attempted to render scene
  with no rhi`（主窗口空白或不出现）；xcb（X11）环境更会因 GLX 探测失败**直接 abort**
  （`Could not initialize GLX` → `IOT instruction`）。现在检测到这类环境（WSL、无 DRM 渲染
  节点、虚拟机、NVIDIA 专有驱动）会自动**退回全软件渲染**：`QT_QUICK_BACKEND=software` +
  `QT_OPENGL=software` + `QT_XCB_GL_INTEGRATION=none`（关掉 xcb 的 GLX 集成）+ 内嵌 Chromium
  `--disable-gpu`。健康环境不受影响，仍走 GPU 加速；想强制走硬件可自行覆盖这几个变量。

## [1.4.3] - 2026-10-15

### 新增

- **检查到新版本时显示「更新内容」**：正式版展示目标版本在远端 `CHANGELOG.md` 里的那一段
  （拿不到就退回该 Release 的说明正文），测试版列出当前 commit → 远端 commit 之间的**全部提交
  标题**。取不到只提示一句，**不影响检查结果本身**。
- **「短信服务商」只保留下拉里能真验证的服务商**：其余没有只读校验接口的一律移出选项，免得选了
  却只能得到「未验证」。

### 变更

- **「更新」卡片挪到「系统设置」最后一栏**（与「网络与代理」交换位置）。
- **邮箱的 TLS 交给框架的「TLS 版本」策略**：邮箱原先自持一套「允许旧版 TLS」开关（插件字段
  `allow_legacy_tls`），与框架重复造轮子；现复用 `plugin_sdk.ssl_context()`。要连只开
  TLS 1.0/1.1 的老邮件服务器，把该凭据的「TLS 版本」固定成 **1.1**（或 1.0）即可——框架在固定
  旧版时会自动放宽 OpenSSL 安全级别。邮箱「不校验证书」的既有行为保持不变。
- **仓库转为公开**：README 增「效果演示」截图小节；「访问令牌」的说明改为**可选**（不填也能检查
  与更新，填了是认证 GitHub API、避开匿名限流；仓库转回私有时才必需）。
- 插件 docstring 与 manifest 提示文案整体精简；五家云厂商签名器的**逐字校准证据**集中到
  `docs/SIGNER_CALIBRATION.md`；README 定稿新结构。

### 修复

- **macOS 版启动一两秒后自己退出**（应用完全不可用）：托盘用的 `pystray` 在 macOS 上会去跑
  Cocoa 的**主事件循环**，而原先把它放进了后台守护线程——主线程的 `webview.start()` 于是拿不到
  循环控制权、立刻返回，应用随即正常收尾退出（Windows / Linux 的 pystray 后端允许脱离主线程，
  所以只在 macOS 上发作）。现改为把共享的 `NSApplication` 交给 `pystray.Icon(...)`、再用
  `run_detached()` 挂到 pywebview 的主循环上；**旧版 pystray 不支持该集成时直接不显示托盘**，
  绝不退回「抢主循环」那条路。
- **备份导入：经表单保存过的凭据一律导入失败**：导入校验把「不在插件 `fields_schema` 里的键」
  判成未知字段，而保留键（`_proxy_mode` / `_proxy_id` / `_tls_version`）本就不由任何 manifest
  声明，于是每条经表单存过的凭据都被整条判失败（导出再导入即复现）。现把保留键从该判定里豁免。

### 数据库

- 结构版本 1.2.1 → **1.2.2**（一跳脚本 `scripts/migrations/m_1.2.1__to_1.2.2.py`，**无表结构
  变动**，可在更新交棒阶段完成）。对应**凭据数据格式变化**：`mail_smtp` 删掉 `allow_legacy_tls`
  字段；数据部分由 `backend/data_upgrades.py` 在**解锁后 / 导入备份时**完成（只删旧键，原先勾过
  的人改在「TLS 版本」里重选）。

## [1.4.2] - 2026-10-15

### 新增

- **首页侧栏品牌名右侧显示版本号**：小字灰色 `v1.4.2`（取自 `get_version` 的 `version`，
  不带 commit 尾巴）；侧栏收起时不显示。

### 变更

- **「百度人脸」换上真实图标**：原先用 emoji `🙂` 占位，现为百度蓝圆角底 + 「AI」字标。
- **「Google API 凭据」改名为「Google API」** —— 只改显示名，`credential_type` 与目录名不动。
- **「短信服务商」从「API 服务」移入「邮箱」类别，该类别改名「邮箱 / 短信」**：
  短信网关 / 接码服务商是**发送通道**，与邮箱同族；「API 服务」那一类装的都是在线服务的密钥
  （Firecrawl / Tavily / 秘塔 / Coze / Dify / FOFA / Google API / 百度人脸）。
- **「Cloudflare」从「域名解析」移入「云服务商」**：它验的是**平台凭据本身**——API Token 打
  `/user/tokens/verify`、Email + Global API Key 打 `/user`，不是 DNS 权限；`credential_type`
  本来就是 `cloud_cloudflare`（当年移入 dns 时留下的名字）。
- 类别计数：API 服务 9 → 8、邮箱 / 短信 1 → 2、域名解析 4 → 3、云服务商 11 → 12
  （插件总数 64、类别数 10 不变）。

### 数据库

- 结构版本保持 **1.2.1** —— 无结构变动，**不需要迁移脚本**。上面几次搬迁只改插件的
  **归属类别**（目录），`credential_type` 一律不变，存量凭据与启用状态都不受影响；
  库里的 `plugin_path` / `category` 由 `upsert_plugin` 在启动时自动同步。

## [1.4.1] - 2026-10-15

### 修复

- **正式版更新装不上**（`✗ 解压失败：[Errno 13] Permission denied: …\Keyrealm.exe`）：交棒进程自己
  就跑在待替换的 exe 上，而 Windows 下**运行中的 exe 不能原地覆盖**（`WinError 32`，Python 报成
  `PermissionError`）——「源码构建」那条路早已先改名腾位，**「解压预编译包」这条路漏了**，于是
  1.4.0 的正式版更新在任何机器上都装不上。现在两条路复用同一套让位逻辑：包里带 exe 时先挪到
  `<exe>.old` 再解压；中途失败挪回来（宁可停在旧版本，也不让程序目录没有 exe）。

### 数据库

- 结构版本保持 **1.2.1** —— 无结构变动，**不需要迁移脚本**。

## [1.4.0] - 2026-10-15

### 新增

- **「对象存储」类别（第 10 个类别）**：
  - **S3 兼容存储**（`storage_s3`）：签名 `ListBuckets` 验证 Access Key（MinIO / 自建 / 任意 S3 兼容），
    并提供桶列表、对象浏览、对象下载。
  - **匿名对象存储（公开桶检测）**（`storage_anon`）：**不需要任何密钥**，判定并浏览可匿名访问的桶
    （只读列举 / 读取 / 打包下载 + 一次匿名写探测），通吃阿里云 OSS / 腾讯 COS / 华为 OBS / AWS S3 /
    百度 BOS / MinIO 及任意 HTTP 桶。
  - 插件总数 61 → **64**，类别 9 → **10**。
- **TLS 版本策略（框架级，走 `make_client()` 的插件全部自动生效，插件无需改动）**：
  - 新增「TLS 版本」下拉：`auto`（默认）/ 固定 `1.0` / `1.1` / `1.2` / `1.3`；按
    **凭据 > 插件预设 > 类别预设 > 全局默认** 逐级继承（与「代理」同一套），系统设置里可改全局默认。
  - `auto` = 先按标准协商；**仅当握手在连接阶段失败**才自动回退 TLS 1.2 重试一次（证书校验照旧）。
  - 连接失败时日志会打印异常链，可直接区分「被重置 / DNS 失败 / 证书失败 / 超时」。
- **MCP 记住开关状态**：点「启动服务」后，下次启动应用会自动恢复；点过「停止服务」则保持关闭。
- **新增插件**：**百度人脸**（`api/baidu_face`）；**高德地图**改为按「Key 类型」分档验证。
- **「数据升级」体系**（`backend/data_upgrades.py`）：插件**数据格式**的变化按「结构变化」处理——
  提升 `SCHEMA_VERSION` 并在 `scripts/migrations/` 留一跳脚本（哪怕表结构没动）；需要解密的那部分
  由本模块在**导入备份**与**更新后解锁**时一次性转换。**插件与框架不再做运行时双格式兼容**。
- **代码比库新时自动补齐结构**：解锁时发现磁盘库的结构版本落后于代码，自动跑一遍逐级迁移；
  **导入备份前**也先补齐。运行器**每跳成功后**才推进 `schema_version`——版本号永不领先于实际结构。
- **数据库结构迁移的详细日志**：状态（已最新 / 演练 / 链断档 / 被拒）、开始横幅（起止 + 跳数 + 库路径）、
  每跳（脚本名 + 快照名 + 盘点 + 耗时）、失败定位、结束总耗时。
- **「上次更新」显示 commit 哈希，并且可关闭**：测试版两版版本号常相同，靠 commit 才能区分变更；
  关掉后换页 / 重启都不再出现，直到出现新的更新结果。
- **「检查更新」改成后台任务**，结果持久化（换页 / 重启后仍在，直到被下次检查替换）。
- **「自动检测更新」开关**（默认开启）：启动后与解锁后各自动查一次。
- **私有仓库支持访问令牌（PAT）**：更新需访问私有 GitHub 仓库时，在设置里填一次即可。
- **「备份」升级为全量**（含 salt，可跨保险库还原）；**更新前的备份复用它**，产物落 `data/backup/`。
- **后台任务列表分页**，列表区可滚动。
- **更新改为「两段式」**：应用内先「准备」（下载 / 拉源码 / 构建，带进度），再交棒「提交」
  （替换 / 迁移 / 重启，此时应用已退出）。

### 变更

- 更新 / 构建不再弹控制台黑窗；交棒阶段全程写日志（去掉黑窗后不能再静默）。
- 测试版拉源码默认**丢弃本地改动**；构建改用 `npm ci`，不再弄脏 `package-lock.json`。
- **MCP Token 移出数据库**：改存 `settings`（`mcp_token_hash` + 前缀），鉴权改为**常量时间比对**；
  删掉从未启用的「Token 级工具范围」。备份不再单列该段，跨库还原后同一个 token 继续可用。
- **`plugins.plugin_path` 改存相对路径**（相对 `plugins/`）——绝对路径会把程序目录钉死。
- 百度文心 `llm_wenxin` 1.0.0 → 1.1.0：凭证拆成 **API Key + Secret Key 两个必填字段**，
  不再要求用户自己拼 `API_KEY|SECRET_KEY`。
- 匿名桶 / S3 的「跳过 TLS 证书校验」统一走框架的 `make_client(verify=…)`；删掉两个签名模块里
  **没人调用**的 httpx 便利入口（签名部分保持零第三方依赖）。
- 设置页与凭据提示文案精简；界面不再把 markdown 的 `**加粗**` 原样显示。

### 修复

- **TLS 握手兼容会改写 ServerHello 的中间设备**：OpenSSL 3 起默认拒绝「对端不支持 RFC 5746 安全重协商」
  的握手，于是经企业网关 / 部分代理客户端的连接一律失败（`UNSAFE_LEGACY_RENEGOTIATION_DISABLED`；
  同机 `curl` 因走 Schannel 而正常，容易误判成「目标不支持」）。现在恢复 OpenSSL 1.1 的默认行为——
  只放宽「允许连接」，**不**开 `ALLOW_UNSAFE_LEGACY_RENEGOTIATION`。
- **更新后自动重启会把「更新代理」漏给新应用**：新进程一直带着 `ALL_PROXY=<更新代理>`，于是
  **全部插件请求**都走了它，而界面上看不出任何设置。现在重启时还原更新前的代理环境变量。
- **更新替换失败**（`WinError 32`）：交棒进程自己就运行在待替换的 exe 上，Windows 下不能覆盖——
  改为**先把旧文件改名腾位**（`Keyrealm.old`）再放新的。
- **重启崩溃**（`Failed to execute script 'pyiboot01_bootstrap'` / `_MEI…\base_library.zip` 不存在）：
  脱离起的子进程会复用父进程的临时解压目录、随父进程退出失效——现在一律带
  `PYINSTALLER_RESET_ENVIRONMENT=1`。
- 备份不再因 WebView 缓存被占用而失败；修 sqlite 连接未关闭导致 Windows 上删不掉快照。
- 打包前的**建表自检**清单跟上删表（否则构建被挡下）。
- 匿名桶插件打到「站点页面 / 网关页」时的提示改为指向**端点与路径**——原先那条**断言「桶名带下划线写错了」，是错的**。

### 数据库

- **结构版本 1.0.0 → 1.2.1**（三跳，各一跳脚本；都不需要主密码，可在更新交棒阶段完成，
  应用解锁时也会自动补齐）：
  - `1.0.0 → 1.1.0`：文心凭证由单字段拆成 `api_key` + `secret_key`（**表结构无变化**，只推进版本号）。
  - `1.1.0 → 1.2.0`：**删除 `mcp_tokens` 表**（Token 搬进 `settings`，用户不必重新生成）；
    `plugins.plugin_path` 由绝对路径**转为相对**。
  - `1.2.0 → 1.2.1`：清掉两条**没人读**的 settings 死键（`data_version`、`data_schema_version`）。
- 本次的 TLS 版本策略与 MCP 开关记忆**无结构变动**——新增的 `settings` 键与凭据 JSON 里的
  `_tls_version` 保留键都带默认值，旧库无需迁移。

## [1.3.0] - 2026-10-13

### 新增

- **「地图」类别新增腾讯地图（腾讯位置服务）插件**（`map_tencent`）。WebService Key 验证走
  **IP 定位**接口（`/ws/location/v1/ip`，无需参数、不消耗配额型服务），并区分「Key 无效」
  （`190` / `311`）与「有效但受限」（配额 `120`/`121`、白名单 `112`、未开 WebService `199`、
  签名未过 `111` 等）。Key 开启**签名校验**时，在凭据里补填 **SK** 即可，插件按
  `md5(path + "?" + 升序参数 + SK)` 自动计算 `sig`。
  另提供 8 个**只读**操作：地理编码 · 逆地址解析 · 地点搜索 · 行政区划 · 距离计算 · IP 定位 ·
  实况天气 · 预报天气。插件总数 60 → **61**（地图类别 2 → 3）。

- **程序内更新（两种渠道）**：「设置 → 更新」里检查并一键更新。
  - **正式版**：比对 GitHub Release 的最新正式版标签，有新版就**下载对应平台的预编译包**替换当前程序、
    逐级迁移数据库、自动重启——**不编译**（源码部署据此切到二进制）。
  - **测试版**：跟 `main` 最新提交（版本号 **或** commit 任一不同即算有更新），**从源码构建**；本机没有源码
    会先 `git init`+`fetch`+`checkout` 把程序目录转成源码部署，再建/补虚拟环境、装依赖、`build.py --frontend`。
  - **更新代理**：跟随全局默认 / 直连 / 指定「代理列表」里的某个代理（`git` 侧经 `-c http.proxy` 注入，
    压过 git 全局配置里的 `http.proxy`；`pip`/`npm` 走环境变量）；也可用 `KEYREALM_UPDATE_PROXY` 临时覆盖。
  - 更新前自动**备份**（可执行文件 + `plugins/` + `data/`，只留一份），完成后**自动重启**。
  - 版本检查 / 更新 / 数据库逐级迁移 / 重启是**四个独立脚本**（`scripts/*.py` + `.sh`/`.bat` 薄引导，
    无交互、缺环境自动建），核心实现在 `backend/updater.py`；应用内交棒经 `main.py --self-update`（打包版也适用）。
- **数据库逐级迁移**：新增 `scripts/migrations/`，脚本命名 `m_<from>__to_<to>.py`（**只提供相邻两版、绝不跨级**），
  运行器把链逐级串起来升、每跳留 SQLite 快照；预编译包里也带一份（`.update-meta/`），让没源码的机器也能迁移。
- **预编译包自动发布**：打 tag（`vX.Y.Z`）触发 `.github/workflows/release.yml`，在 `windows-latest` 与
  `macos-latest` 上并行构建，产出 `Keyrealm-<版本>-<平台>.zip` 并挂到该 tag 的 GitHub Release（也可手动触发）。

### 变更

- **构建产物默认落在仓库根**（`.git` 同级），`scripts/build.py` 新增 `--output` / `-o` 可指定落点
  （`--output release` 即旧行为）；输出=仓库根时会跳过 `plugins/` 的自我复制、并保留 `Keyrealm.old` 供回滚。

### 数据库

- 结构版本保持 **1.0.0** —— 本次无结构变动，**不需要迁移脚本**。

---

## [1.2.0] - 2026-10-11

### 变更

- **项目更名为 Keyrealm（中文名「凭域」）**，原 `Credential Vault`。这是本版唯一的实质内容：
  只改**用户与系统看得见的名字**，凡牵动数据兼容的标识一律保持原样。

  | 跟着改 | 故意不改（理由） |
  |---|---|
  | 显示名、窗口/托盘标题、关于页 | 备份格式串 `"credential-vault-backup"`（改了旧备份全导不进来） |
  | exe 与包名：`Keyrealm.exe` / `Keyrealm.spec` | `vault_*` MCP 工具名、`vault:*` 事件名、`VAULT_*` 环境变量（那是「保险库」这个通用词，不是产品名） |
  | 单实例互斥名、托盘标识 | `data/`、`credentials.db`、`master.key`（改了老库会「消失」） |
  | MCP 客户端配置 key：`credential-vault` → `keyrealm` | 插件 `credential_type`（`llm_openai` 等）——库里的关联键，改名要跑迁移脚本 |
  | 日志文件名：`credential_vault.log` → `keyrealm.log` | `_vault_plugin_*` / `_vault_*_signer` 模块名前缀 |
  | MCP 令牌前缀 `cv_` → `kr_` | |
  | 插件 manifest 的 `author`（60 个） | |

- **旧令牌仍然有效**：鉴权按 SHA-256 哈希比对，前缀只用于展示；且全局只有一个活跃令牌，
  轮换一次即统一为新前缀。
- **开机自启动条目做了一次迁移**（这是改名唯一的真实风险点）：条目是按名字写在系统里的
  （Windows 注册表 `Run` 值名 / Linux `.desktop` 文件名 + 归属标记 / macOS LaunchAgent `Label`），
  旧条目新名字读不到——症状是「开关显示关闭、系统里却仍有旧条目，开机弹一次『找不到文件』，
  再打开开关就变成两条」。现于启动时 `autostart.migrate_legacy()` 迁移一次（幂等）：
  **旧条目存在 == 用户当初就是开着的**，删旧建新保留「开着」的意图；只认三种确实属于本程序的
  证据，对不上就一字节不动。
- `plugins/dev/github` 的 `User-Agent`、`plugins/mail/smtp` 的 RFC 2971 `ID` 声明名、
  `plugins/api/dify` 的 `END_USER`、`scripts/pack_source.py` 的源码归档名等**对外可见标识**
  一并改为新名。

### 文档与仓库（为公开发布整理）

- **README 重写为面向使用者的版本**：定位、功能概览、支持的服务一览（9 类 60 个插件）、
  下载与安装、快速上手、MCP 接入、安全说明、常见问题。**原有面向开发的构建 / 打包 /
  版本规则 / 项目结构等内容整体移入 [CONTRIBUTING.md](CONTRIBUTING.md)**，README 不再
  承载「给开发者看的提示」。
- 新增 **MIT `LICENSE`**（版权持有人 BR），并补第三方商标声明（插件图标为各厂商商标，
  仅用于标识对应服务，与厂商无隶属关系）。
- **清掉示例里的真实网络信息**：文档与开发模式 Mock 里的示例代理地址、出口 IP 一律换成
  RFC 5737 文档专用地址（`192.0.2.0/24` / `198.51.100.0/24` / `203.0.113.0/24`，永不会被
  真实分配），并去掉可定位到个人的省 / 市 / 运营商细粒度。

### 修复

- 无。

### 数据库

- 结构版本保持 **1.0.0** —— 无结构变动，**不需要迁移脚本**。

---

## [1.1.0] - 2026-10-11

### 新增

- **「地图」类别**（新顶层类别）：高德地图（Web 服务 Key）、百度地图（服务端 AK，AK 开启 SN 校验时可补私钥 SK
  自动签名）。校验走 **IP 定位** 接口（无需额外参数、不消耗配额型服务），另提供地理编码 / 逆地理编码 /
  行政区划 / 地点检索 / 天气 / 距离测量等只读查询。
- **即时通讯新增两个微信插件**：`im/wechat_mp`（微信公众号）、`im/wechat_miniprogram`（微信小程序）。
  同为 AppID + AppSecret，校验走 `stable_token`（`force_refresh=false`），并提供取凭据 / 关注者列表 /
  小程序基础信息 / 接口配额等只读操作。两者都声明 `batch_verify: false` —— access_token 是**账号级**的，
  批量并发取 token 会互相作废、还可能打断同账号下其它系统。
- **云服务商新增五家**：京东云、UCloud、百度智能云（BCE）、火山引擎、天翼云。
  各带一份**独立签名器**（`jdcloud_signer.py` / `ucloud_signer.py` / `bce_signer.py` / `volc_signer.py` /
  `eop_signer.py`，经官方 SDK 源码逐字校准并留固定向量），校验一律走**只读**接口，另提供身份 / 地域 /
  可用区 / 云主机 / 存储等只读查询，并实现 `capabilities()` 按权限显隐。
- **凭据目录树顺序可调**：左侧「凭据目录」的**类别**与**插件**两层均可拖拽排序（只做同级排序，
  不支持把插件拖进别的类别），顺序落 `settings.tree_order`（跨机器生效），未排过的项按自然顺序追加到末尾；
  「恢复默认顺序」带二次确认。
- **MCP 工具扩到 20 个**：新增**验证代理管理**六件（列 / 增 / 改 / 删 / 设全局 / 实测连通性）、
  **删除凭据分组**（组内凭据保留、仅解除归属），`vault_batch_verify` 支持按 `credential_ids` **点名**。
  代理类工具开启前需二次确认——**代理决定「凭据的验证流量发到哪」**。
- **后台任务持久化**：任务记录落 `data/tasks.json`（与日志同目录、不进数据库），应用重启后历史仍在；
  重启时仍在跑的一律改判为**「已中断」**（线程随进程消失，既不谎报「进行中」，也不冤枉成失败）。
- **备份导入改为「填充式」**：以当前库（各插件的字段表）为蓝本往备份条目里填，不删不覆盖既有数据；
  插件不存在/被禁用、含当前插件不认识的字段、缺少必填字段的条目**整条判失败、不写库**并逐条列出原因。
  每次导入在 `data/logs/` 留一份**完整导入日志**（敏感值脱敏）与（有失败时）**导入失败日志**
  （保留明文便于对照补录，0600 权限），结果弹窗可**一键打开失败日志**。
- **OpenAI Codex 登录态新增两个可选字段**：`account_id`（`tokens.account_id`，联网头
  `chatgpt-account-id` 的值；留空回落 access_token 的 JWT claim）、`last_refresh`（顶层同名项，
  仅在「登录态详情」展示登录态有多旧，手动刷新成功后写回当次时间）。

### 修复

- **`plugins/cloud/*` 的 5 份同名 `signer.py` 改名**（带厂商前缀）：它们以裸名经 `sys.modules` 加载，
  同名会互相顶掉（拿到别家的实现且一路不报错）；改名前每次启动都打 4 行「辅助模块与已加载的同名模块冲突」警告。
- **飞书改名**：`plugins/im/feishu` 的 `NAME` 仍是「飞书应用」，展示串里一直露着旧名（manifest 上次已改）。
- **PIL 噪声日志刷屏**：`PIL.PngImagePlugin` 每次 `Image.open()` 都刷 `STREAM b'IHDR'` 调试行，
  与 `httpx` / `httpcore` 一并压制到 WARNING。
- 「关于」页删除与品牌区重复的「项目名称」一行。
- **`chatgpt-account-id` 头的文案纠正**：实测（个人 Pro 账号）该头在 `/me`、`/wham/usage`、
  `/codex/models`、`/codex/responses` 四处在「带对 / 带错 / 不带」三种取值下**表现完全一致**，
  即它**不被校验**；其实际用途是多组织 / 工作区账号下指定工作区。文档与界面提示据此改写，
  不再声称「填错会走错账号」。

### 变更

- **开发模式 Mock 的插件目录改为生成产物**：`frontend/src/api/{mockPlugins,pluginIcons}.js` 由新增的
  `scripts/gen_mock_assets.py` 从 `plugins/` 现扫生成（此前是手写样本，已漂得很厉害：漏插件、
  编造不存在的插件、类别放错、`credential_type` 写错）。并附 `pre-commit` 钩子
  （`scripts/install_git_hooks.py` 安装）在提交时自动重新生成并暂存。
- 插件总数 51 → **60**（9 个类别：llm 18 / api 8 / im 10 / cloud 11 / dns 4 / dev 4 / map 2 / exchange 2 / mail 1）。

### 数据库

- 结构版本保持 **1.0.0** —— 本次无结构变动，**不需要迁移脚本**（`tree_order` 是 `settings` 的键，
  任务记录是独立文件，均不涉及建表 / 加列）。

---

## [1.0.1] - 2026-10-09

### 变更

- **注释与文档专业化清理**（全仓 54 个文件，净 −137 行）：去掉日期化实测记录、第一人称叙述、
  排查过程与重复长篇，统一为专业陈述；**保留技术结论与必要的具体值**（错误码 / 阈值 / 版本 / 条数）。
  同步纳入本文件与其版本纪律。

### 修复（内容错误，非风格问题）

- `plugins/api/gateway`：`腾讯 Ultramsg` → `Ultramsg` —— Ultramsg 是独立的 WhatsApp API 服务商，
  非腾讯产品。
- `backend/mcp_server.py`：模块 docstring 的端口说明与实现不符（写「自动降级 8766/8767」，
  实际**端口被占用即直接启动失败**），已与 `start_server()` 及 ARCHITECTURE 对齐。
- 文档里过期的插件计数：`llm 19 → 18`、总数 `52 → 51`（按各类别实际求和核对）。
- `docs/DATABASE.md`：`schema_version` 示例 `"6"` → `"1.0.0"`，并补「1.0 前为整数 0–6」的判定说明。

### 数据库

- 结构版本保持 **1.0.0** —— 本次无结构变动，**不需要迁移脚本**。

---

## [1.0.0] - 2026-10-09

首个正式版本。应用版本与**数据库结构版本**均为 `1.0.0`；界面上显示为 `1.0.0 (<commit>)`。

### 新增

- **LLM 插件体系（18 家）**：统一「简单对话」操作；**模型清单改为运行时获取**，并加 **24h 缓存**
  （`plugins/.model_cache.json`），用户点「刷新模型列表」即穿透缓存重新拉取。
- **火山方舟**插件（原「字节豆包」泛化而来）：方舟是字节的**模型托管平台**，同一把 key 可调
  豆包 / DeepSeek / 智谱 GLM / 阿里 Qwen 等；推理接入点 `ep-xxxxxxxx` 需手输。
- **版本体系**：`backend/version.py` 作为唯一事实来源；构建时注入 commit 短 hash
  （`scripts/build.py` → `backend/_build_info.py`），界面「关于」页显示版本号与构建版本。
- **邮箱插件**新增「**允许旧版 TLS**」开关，兼容只开 TLS 1.0/1.1 的老邮件服务器。
- **MCP**：无权限时返回**可读提示**（含 `reason` 与「去哪里开」），不再只丢一句
  `Error executing tool xxx`。
- 一次性迁移脚本 `scripts/migrate_doubao_to_ark.py`（`llm_doubao` → `llm_ark`）。

### 修复

- **不再写死模型名**：17 个 LLM 插件删除 `CHAT_MODEL` / `PROBE_MODELS` / `CODEX_MODELS`，
  默认模型改为运行时解析（用户指定 → 运行时清单首项 → 拿不到就提示手选）。
- **Codex / ChatGPT 登录态**：目录端点的 `client_version` 改为动态读取本机 codex 版本
  （旧代码写死 `0.157.1`，导致永远看不到 `gpt-6.1-sol`）。
- **火山方舟欠费探测**：候选改自「刷新到的模型清单」并剔除已关停（`status=Shutdown`）的条目，
  不再对着早已作废的模型白发请求。
- **glm**：验证拿不到探测模型时回退到 `/models` 探针，避免坏 key 被误报成「无法确定探测模型」。
- **js_api 桥接层**：同步 `list_*_models` 的新签名与 `get_version`；修复既有 bug
  `update_schedule` 因 `**kwargs` 接不到位置参数而导致定时任务启停/编辑失败。
- **前端**：模型那一行改为「声明了 `model` 字段就常驻」——原先列表拉不回来时整行
  （含刷新按钮）一起消失，用户没有任何自救入口。

### 数据库

- 结构版本 `1.0.0`（`settings.schema_version` 由整数改为语义化字符串）。
- 本次**无需迁移脚本**；`llm_doubao → llm_ark` 属插件类型改名，用上方的 `migrate_*.py` 处理。
