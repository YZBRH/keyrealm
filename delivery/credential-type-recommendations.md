# Keyrealm 新插件 / 凭据类型推荐（公共服务优先版）

- 更新日期：2026-12-12
  - 历史快照说明：`pki_wechat_pay`（微信支付商户）与 `pki_apns`（Apple APNs）插件已于 2026-12-15 移除，
    本文相关条目仅保留为历史记录。
- 方法：两轮只读扫描本机往期记录——`~/penetration`（34 条候选）与 `~/vibecoding` 等 code 目录
  （16 条候选），合并去重后按**公共服务优先**重排；自建服务统一降级。
- 范围与限制：只统计记录中出现过的凭据形态，未对全量二进制逐字节扫描；未主动验证的项已标注；
  所有密钥值在分析中均已打码，本文不含真实凭据。
- 优先级口径：
  - **P0** = 公共服务里价值最高、且只读验证或“扩展现有类型”非常明确；
  - **P1** = 真实、易验证的高价值 SaaS / 云 API；
  - **P2** = 价值明确，但证据较少、验证端点易变或验证行为有副作用；
  - **自建服务**（数据库、K8s、GitLab/Gitea、Nexus/Harbor、VPN/隧道等）本轮不占优先级，见第六节。
- 总计：**38 项**（P0 4、P1 8、P2 26）。优先“扩展已有类型”，不要为同一服务重复建类型。

---

## 一、P0（建议第一批）

### 1. Google 用户态 OAuth — `google_oauth_user`（扩展 `google_api_credentials`）

- 字段：`kind, client_id, client_secret!, refresh_token!, access_token!, id_token!, token_uri, scopes, expiry, account_email, notes`
- 只读验证：`GET https://www.googleapis.com/oauth2/v3/userinfo`，`Authorization: Bearer ya29.******`；
  access_token 过期时，仅经用户同意用 refresh_token 换新（`POST https://oauth2.googleapis.com/token`，
  `grant_type=refresh_token`；会轮换 access，refresh 通常保留）。
- 依据：上轮 ~31 文件、本轮 4 文件抽查确认 refresh_token / `ya29.` 真实存在；现有
  `google_api_credentials` 只有 API Key 与 OAuth client secret，缺用户态 refresh/access token 字段。
  属扩展而非新服务；`cloud-platform` scope 可横向，价值最高。
- 代表证据：`~/penetration/dsh/delivery/DSH-2026-11-04-Round2/deepdive/keyrealm-unsupported-2026-11-04.md`

### 2. Anthropic Claude Code 用户态 OAuth — `llm_anthropic_oauth`（扩展 `llm_anthropic`）

- 字段：`auth_mode, api_key!, access_token!, refresh_token!, expires_at, scopes, account_id, base_url, notes`
- 只读验证：`GET https://api.anthropic.com/v1/models`，`Authorization: Bearer sk-ant-oat01-******`，
  `anthropic-beta: oauth-2025-04-20`；部分出口会 403，需要可用出口。
- 依据：上轮 ~10 文件、本轮 11 文件命中 `sk-ant-oat01` / refresh；部分 token 已过期/401，但形态真实。
  `llm_anthropic` 目前只有 api_key，Claude Code 订阅 OAuth 是独立形态，需扩展。
- 代表证据：`~/penetration/dsh/delivery/DSH-2026-11-04-Round2/deepdive/keyrealm-unsupported-2026-11-04.md`

### 3. 微信支付商户 — `pki_wechat_pay` · 已实现（2026-12-12）· 已于 2026-12-15 移除

- 字段：`mch_id!, serial_no, apiclient_key_pem!, apiclient_cert_pem, apiclient_cert_p12, p12_password, api_v3_key, notes`（证书 / P12 / api_v3_key 均可选）
- 只读验证：本地 `openssl x509 -noout -modulus` 与 `openssl rsa -noout -modulus` 比对；
  `openssl pkcs12 -info -noout`（口令=商户号）；**不调用支付 API**。
- 依据：上轮 ~6、本轮 7 套商户号；`apiclient_key.pem` / `.p12` 为完整原文，p12 口令=商户号。
  现有 Keyrealm 无微信支付类型；只做本地证书校验，价值极高。
- 代表证据：`~/penetration/dsh/delivery/DSH-2026-12-01-Round3/08-云存储证书与私钥.md`

### 4. Apple Push Notification service (APNs) — `pki_apns` · 已实现（2026-12-12）· 已于 2026-12-15 移除

- 字段：`key_id!, team_id, bundle_id, auth_key_p8!, environment, notes`
- 只读验证：本地 `openssl ec -in AuthKey_<KEYID>.p8 -check -noout`；解析 JWT header 的 `kid/iss`；
  **不发真实推送**。
- 依据：上轮 ~7、本轮 2 个文件名（F45HWHCVJV / XPU4GG6526）内容相同；`.p8` 为真实 ES256 私钥。
  Keyrealm 无推送类型；本地校验即可。
- 代表证据：`~/penetration/dsh/delivery/DSH-2026-12-01-Round3/05-未纳入Keyrealm凭据.md`

---

## 二、P1（建议第二批）

### 5. 火山引擎 STS（原“腾讯云 STS”为误归） — `cloud_volcengine`（已具备 `session_token`）

- 字段现状：`access_key_id!、secret_access_key!、session_token（选填、敏感）、region、notes`
  —— `plugins/cloud/volcengine/manifest.json` 已声明 `session_token`（`required: false`、
  `sensitive: true`），插件的签名与验证也已实际使用，**无需新增字段**。
- 只读验证：带 `session_token` 三元组签名调用 ECS `DescribeRegions`
  （`volc_signer.py` 的 `sign_probe`），验证签名与 token 是否被网关接受；`DescribeRegions`
  无入参、不触碰任何资源、不受地域限制，不调用资源写接口。若未来要确认 STS 身份与有效期，
  可另调 STS `GetCallerIdentity` 作为可选增强——**这不是当前实现**（火山引擎插件中无该调用）。
- 依据（2026-12-12 复核更正）：原先标为“腾讯云 STS”的 4 份证据，实际全部是**火山引擎 ECS 实例角色**
  （AccessKeyId 以 `AKTP` 开头、Role=`ServiceRoleForVolcECS`、SessionToken 真实）。历史上
  `cloud_volcengine` 曾缺 `session_token`，把这类凭据验证成 `invalid`（假阴性）；现已补齐该字段。
- 仍待补：真实 STS 样本与该路径的验证记录。
- 腾讯云 STS 本身：**未找到真实 SecretId/SecretKey/SessionToken 三元组**；如要做，需重新采集。

### 6. Stripe — `saas_stripe`

- 字段：`secret_key!, publishable_key, account_id, mode, notes`
- 只读验证：`GET https://api.stripe.com/v1/balance`，`Authorization: Bearer sk_live_******`；
  **禁止创建/扣款**。
- 依据：3 文件同源（同一公开凭据汇总页），live secret + live publishable 同现；未主动验证。
  支付 live key 价值高，建议优先入库但默认不自动扣款/创建。

### 7. 住宅代理服务商（Bright Data / IPWO / Decodo / FOXYIP） — `saas_proxy_pool`

- 字段：`provider, host, port, protocol, username!, password!, sticky_session!, region, notes`
- 只读验证：`curl -x http://<user>:<pass>@<host>:<port> https://api.ipify.org`，核对出口 IP/地区；
  不访问目标业务。
- 依据：上轮 ~13、本轮 5 文件；四家服务商的 host/port/user/pass 齐全，报告中有实测可用。
  Keyrealm 无代理账号类型，需保留 sticky session/region 字段。

### 8. Langfuse — `api_langfuse` · 已实现（2026-12-12）

- 字段：`host, public_key!, secret_key!, notes`
- 只读验证：`GET {host}/api/public/projects`，Basic `base64(public_key:secret_key)`；或
  `GET {host}/api/public/health`。
- 依据：上轮 ~5、本轮 05 文档与 workflow 证据命中 `pk-lf`/`sk-lf`；同时存在 Langfuse Cloud 与自建实例。
  **自建实例降级**，`cloud.langfuse.com` 按公共服务推荐。

### 9. 百度智能云千帆 v2（bce-v3） — `api_baidu_ai`（bce_v3 模式） · 已实现（2026-12-12）

- 字段：`auth_mode, base_url, bce_v3_token!, notes`（另含 `api_key!` / `secret_key!` / `access_token!` 三个模式字段）
- 只读验证：`GET https://qianfan.baidubce.com/v2/models`，`Authorization: Bearer bce-v3/ALTAK-******`；
  `verify_live.log` 已有 200 记录。
- 依据：上轮/本轮 ~10 文件；其中一枚 bce-v3/ALTAK Bearer 返回 200。现有 `baidu_ai` 的 access_token
  模式面向 `aip.baidubce.com`，千帆 v2 需 qianfan 基址 + bce-v3 形态。

### 10. ngrok — `saas_ngrok`

- 字段：`authtoken!, region, config_path, notes`
- 只读验证：**没有完全无副作用的校验接口**。手上两枚都是 `ngrok.yml` 里的 **agent authtoken**，
  不是 Dashboard API Key；`GET /api/ngrok.com/credentials` 对 agent authtoken 是否适用存疑。
  如要实测，只能短暂启动一条隧道（会外联，需授权）。
- 依据：6 文件、两套不同 authtoken（北控与 nz），均无 200/401 验证记录；公共 SaaS 隧道，非自建 VPN。

### 11. 360 Quake — `saas_quake`

- 字段：`api_key!, base_url, notes`
- 只读验证：`GET https://quake.360.net/api/v3/user/info`，`X-QuakeToken: <key>`；不检索资产。
- 依据：3 个 Claude 配置备份中含真实 `QUAKE_KEY`（UUID）；FOFA 已有插件、Quake 没有。
  `user/info` 不消耗检索配额。

### 12. 微信开放平台（第三方平台/组件） — `im_wechat_open_platform`

- 字段：`component_appid, component_secret!, component_token!, component_verify_ticket!, encoding_aes_key!, notes`
- 只读验证：`POST https://api.weixin.qq.com/cgi-bin/component/api_component_token`，body 含
  `component_appid` / `component_appsecret`；或 `stable_token`；不代公众号操作。
- 依据：3 文件确认 `componentAppId` / `componentSecret` / `componentToken`；但**缺
  `component_verify_ticket` / `encoding_aes_key`**，无法构造 `api_component_token`，手上只能做字段级测试。
  现有 `im_wechat_mp` 是公众号 AppSecret；此前按它验证得到的 40125/61024 是**插件类型不匹配**，
  不能据此判定组件密钥无效。应新增开放平台组件类型，并补采 verify_ticket 才能在线验证。

---

## 三、P2（长尾，按需做）

| 服务 | credential_type | 字段（! = sensitive） | 只读验证 | 证据/状态 |
|---|---|---|---|---|
| Supabase | `saas_supabase` | `project_url, project_ref, anon_key!, service_role_key!, notes` | `GET {url}/rest/v1/?apikey=...` 或 `/auth/v1/health`；service_role 勿越权读取 | anon/publishable 真实；未发现 service_role |
| DashVector（阿里云向量库） | `saas_dashvector` | `endpoint, auth_token!, collection, notes` | `GET /v1/collections`，Header `dashvector-auth-token` | 3 文件，北控源码确认 |
| Cloudflare Tunnel | `cloudflare_tunnel`（扩展 `cloudflare`） | `auth_mode, tunnel_token!, account_id, tunnel_id, notes` | 本地 base64 解 JWT，核对 `a/t/s/exp`；不要运行 cloudflared | 4 文件，TUNNEL_TOKEN 真实 |
| Discord（OAuth 应用） | `im_discord_oauth`（扩展 `im_discord`） | `auth_mode, webhook_url!, client_id, client_secret!, bot_token!, guild_id, notes` | `POST /api/v10/oauth2/token`（client_credentials）或 `/oauth2/applications/@me` | 3 文件；无 discord.com 锚点，归属 medium |
| Meta / Facebook Graph | `saas_meta_graph` | `access_token!, app_id, app_secret!, token_type, expires_at, notes` | `GET graph.facebook.com/v21.0/me`；避免高频风控 | 3 文件，`EAA` 长令牌，未验证 |
| 抖音开放平台 / 抖店 | `saas_douyin_open` | `app_key, app_secret!, shop_id, access_token!, refresh_token!, notes` | `POST /oauth/client_token/`（client_credential） | 2 文件，appKey/appSecret 真实 |
| 推送厂商（OPPO/魅族/小米/个推/华为/荣耀） | `saas_push_vendor` | `vendor, app_id, app_key, app_secret!, master_secret!, notes` | 按厂商鉴权接口换 token；不发送推送 | 2 文件（APK Manifest）；OPPO 服务端密钥高敏 |
| 腾讯云 TCR / TencentHub | `saas_tencent_tcr` | `registry, username, password!, auth!, expires_at, notes` | `GET /v2/` 或 `/v2/_catalog`，Basic username:JWT | 3 文件；JWT exp≈2030 |
| Mapbox | `saas_mapbox` | `access_token!, token_type, username, notes` | `GET /tokens/v2?access_token=...` | 1 文件、5 站点；sk. secret scope |
| LangSmith（LangChain） | `saas_langsmith` | `api_key!, endpoint, project, notes` | `GET /api/v1/sessions`，`x-api-key` | 3 文件，`lsv2_pt_` |
| X / Twitter API | `saas_x_api` | `consumer_key!, consumer_secret!, bearer_token!, access_token!, access_token_secret!, notes` | `POST /oauth2/token`（client_credentials） | 3 文件，Postiz 容器 |
| Figma | `saas_figma` | `access_token!, notes` | `GET /v1/me`，`X-Figma-Token` | 3 文件，两枚 `figd_` |
| Resend | `saas_resend` | `api_key!, base_url, notes` | `GET /domains`，Bearer `re_...` | 3 文件 |
| Brave Search API | `saas_brave_search` | `api_key!, base_url, notes` | `GET /res/v1/web/search`，`X-Subscription-Token` | 3 文件 |
| Composio | `saas_composio` | `api_key!, base_url, notes` | `GET /api/v1/apps`，`x-api-key` | 4 文件，未验证；端点版本可能变 |
| Vercel | `saas_vercel` | `token!, team_id, notes` | `GET /v2/user`，Bearer | 3 文件，未验证 |
| Glama | `saas_glama` | `api_key!, base_url, notes` | `GET /api/gateway/v1/models` | 3 文件，未验证；按官方文档确认 |
| BrowserUse | `saas_browseruse` | `api_key!, base_url, notes` | `GET /api/v1/me`（以官方为准） | 3 文件，未验证 |
| Artificial Analysis | `saas_artificial_analysis` | `api_key!, base_url, notes` | `GET /api/v2/data/llms/models`，`x-api-key` | 3 文件，未验证 |
| TikHub | `api_tikhub` | `base_url, api_key!, notes` | `GET /api/v1/tikhub/user/get_user_info` | 4 文件，报告称已验证可用；已实现（2026-12-12） |
| PhonePe（印度支付） | `saas_phonepe` | `bearer_token!, app_id, merchant_id, org_id, dg_g!, notes` | **默认不自动验证**；只做本地留档 | 4 文件，高影响第三方支付 |
| Factory.ai（Droid） | `oauth_factory_droid` | `auth_v2_file!, auth_v2_key!, access_token!, refresh_token!, email, expires_at, notes` | 本地用 `auth.v2.key` 解密 `auth.v2.file`；不要主动 refresh | 7 文件；refresh 会轮换并使目标会话失效 |
| 奇安信 Hunter | `saas_hunter` | `api_key!, base_url, notes` | `GET /openApi/search`；消耗 1 条配额 | 3 文件，`HUNTER_KEY` 真实 |
| Microsoft Azure（AD 应用/服务主体） | `cloud_azure_sp` | `tenant_id, client_id, client_secret!, subscription_id, notes` | 仅换 token：`/oauth2/v2.0/token`（client_credentials） | fixture，无真实样本 |
| Hetzner Cloud / Object Storage | `cloud_hetzner` | `auth_mode, api_token!, access_key_id!, secret_access_key!, endpoint, notes` | `GET /v1/servers`；S3 用 SigV4 ListBuckets | fixture；S3 部分可复用现有插件 |
| Bitwarden CLI | `saas_bitwarden` | `access_token!, refresh_token!, email, user_id, base_url, kdf_iterations, notes` | `GET /accounts/profile`，Bearer | fixture，未见真实样本 |

> P2 的验证端点可能随服务版本变化；实现前按当前官方文档复核。高影响/生产支付类（PhonePe 等）
> 建议只加密留档，默认不自动验证。

---

## 四、优先“扩展现有类型”，不要重复建类型

以下服务已有插件，缺的是字段或用例，应在原插件上扩展：

| 现有类型 | 扩展内容 | 说明 |
|---|---|---|
| `google_api_credentials` | 用户态 OAuth：`refresh_token/access_token/id_token/scopes` | 现有只有 API Key / OAuth client secret |
| `llm_anthropic` | Claude Code OAuth：`auth_mode + access/refresh token` | 现有只有 api_key |
| `cloud_tencentcloud` | STS `session_token/token_expiration` | 现有只有 SecretId/SecretKey |
| `baidu_ai` | 千帆 v2 `bce-v3` Bearer + qianfan 基址 | 现有 access_token 模式面向 aip.baidubce.com |
| `cloudflare` | Tunnel Token（JWT，a/t/s） | 现有只有 API Token / Global Key |
| `im_discord` | OAuth 应用 / Bot 字段 | 现有只有 webhook |
| `s3`（可选） | Hetzner S3 的 accessKey/secretKey | Cloud API token 仍需新类型 |

已确认无需新增（仓库已有）：OpenAI Codex/ChatGPT OAuth、Firecrawl、FOFA、NVIDIA NIM、OpenRouter、
GitHub PAT、Dify、百度网盘、Discord Webhook、Tavily、SMS 网关等。

---

## 五、自建服务（本轮降级，后续再做）

这些类型在往期记录里频率不低，但按“公共服务优先”暂不排进前三批：

- 自建 Harbor / SenseCore 私有镜像仓库（报告实测 200，但属自建）
- 自建 Docker / OCI Registry（Docker Hub 公共侧证据不足）
- 自建 Langfuse（Cloud 版仍按 P1 推荐）
- 自建 Weaviate / Zilliz 等向量库（云托管 DashVector 已单列）
- 自建数据库：MySQL / PostgreSQL / Redis / MongoDB / ES / MSSQL / ClickHouse / TDengine
- 自建开发/中间件：GitLab / Gitea / Jenkins / Nacos / Keycloak / xxl-job / Nexus
- Kubernetes / RabbitMQ / NATS / VPN / frp/WireGuard 隧道
- JWT 签名密钥、Grafana（上轮已列，本轮不重复）

这些不是“不做”，而是等公共服务类型落地后，按实际项目需要再补。

---

## 六、已排除 / 证据不足

- **已支持**：OpenAI Codex OAuth、Firecrawl、FOFA、NVIDIA NIM、OpenRouter、GitHub PAT、
  Dify、百度网盘、Discord Webhook、Tavily、SMS 网关等。
- **证据不足**：Docker Hub（无公开只读校验；现有多为 Harbor/SenseCore 自建）、
  GitHub Copilot oauth_token（仅采集规则路径）、Qwen Code CLI OAuth（无样本）、
  Datadog client token / Cloudinary secret（仅变量名）、聚合数据（形态弱）、vivo 推送（仅 SDK 类名）。
- **未发现真实凭据**：Twilio / SendGrid / Mailgun / Notion / Airtable / Slack / Atlassian /
  Linear / Shopify / PayPal / Sentry DSN（仅模板/占位符）。
- **Supabase service_role**：仅见 anon/publishable，未见 service_role；字段保留，不作为本轮证据。

---

## 七、建议批次与裁定

1. **第一批（P0，公共服务核心）**：Google 用户态 OAuth、Anthropic Claude Code OAuth、
   微信支付商户证书、APNs `.p8`（后两项对应的 `pki_wechat_pay` / `pki_apns` 已于 2026-12-15 移除）。
2. **第二批（P1，真实且易验证）**：火山引擎 STS 扩展（原腾讯云 STS 误归）、Stripe、住宅代理账号、Langfuse、
   百度千帆 bce-v3、ngrok、360 Quake、微信开放平台组件。
3. **第三批（P2，长尾）**：Supabase、DashVector、Cloudflare Tunnel、Discord OAuth、Meta Graph、
   X API、抖音开放平台、推送厂商、TCR、Mapbox、LangSmith、Figma、Resend、Brave、Composio、
   Vercel、Glama、BrowserUse、Artificial Analysis、TikHub、PhonePe、Factory.ai、Hunter、
   Azure SP、Hetzner、Bitwarden。

> 备注：新增数据库类（如后续要做自建 MySQL/PostgreSQL/Redis/MongoDB）会引入纯 Python 客户端依赖、
> 增加安装包体积；若更倾向“Keyrealm 只管存、验证交给 dbx/MDUT”，也可以只加字段、不实现在线验证——
> 需要单独取舍。

---

## 八、本机测试凭据可用性（2026-12-12 只读盘点）

> 只读核对历史记录与验证日志，未主动发起网络请求，不输出完整密钥。凭据来自往期授权项目；
> 复用于插件测试前需确认授权范围。支付/推送/会话类默认只做本地校验或只读接口。

### 8.1 已验证可用（或本地结构校验通过）

| 类型 | 手上凭据 | 状态 | 可做的测试 |
|---|---|---|---|
| 百度千帆 v2 bce-v3 | 多枚单 Bearer（其中 1 枚有 200 记录） | **valid** | `GET /v2/models` 只读 |
| Langfuse Cloud | 1 套 pk-lf/sk-lf | **valid**（projects 200） | `GET /api/public/projects` |
| TikHub | 1 枚 Bearer | **valid**（接口 200） | 用户信息/视频查询（会耗配额） |
| 住宅代理 | Bright Data ×2、IPWO ×4、Decodo ×1 | **实测出口有效**（部分需印度出口） | 经代理解析 IP 回显；FOXYIP 当前拒连 |
| 微信支付商户证书（已于 2026-12-15 移除） | 7 套 `apiclient_key.pem` + 部分 p12 | **本地可验**（p12 可解；1 张证书 2026-01-11 过期） | `openssl` 模数比对 / p12 解密；不调用支付 API |
| APNs `.p8`（已于 2026-12-15 移除） | 2 个同名不同 key_id，内容相同 | **本地结构有效**（ES256） | `openssl ec -check`；缺 team_id/bundle_id，无法组 JWT 在线校验 |

### 8.2 有真实值、可只读验证，但尚未实测

| 类型 | 测试方式 | 风险/注意 |
|---|---|---|
| Stripe | `GET /v1/balance` | live secret；**禁止创建/扣款** |
| 360 Quake | `GET /api/v3/user/info` | 不消耗检索配额 |
| 腾讯云 TCR | `GET /v2/` / `_catalog` | JWT exp≈2030 |
| Supabase | `/auth/v1/health` 或 REST OpenAPI | anon 键公开，风险取决于 RLS |
| DashVector | `GET /v1/collections` | 只读 |
| Mapbox | `/tokens/v2` 或 geocoding | sk. 权限高于 pk. |
| LangSmith / Figma / Resend / Brave / Composio / Vercel | 各自 `/me`、`/domains`、search 等只读接口 | 端点可能随版本变化 |
| Meta Graph | `GET /me` | 可能触发账户风控 |
| 抖音开放平台 / 推送厂商 | 换 client_token / 厂商鉴权 | 不发业务请求、不发推送 |
| 奇安信 Hunter | `GET /openApi/search` | 消耗 1 条配额 |
| Glama / BrowserUse / Artificial Analysis | 各自只读接口 | 来源为公开泄漏聚合页/真实主机配置，置信度中 |

### 8.3 不适合直接在线测试

| 类型 | 原因 |
|---|---|
| Google 用户态 OAuth | access_token 已过期；refresh 会轮换并可能影响原主会话，默认不自动刷新 |
| Anthropic Claude Code OAuth | 两枚可靠出口实测 401 invalid，refresh 为空；其余仅 403，无法判定 |
| Factory.ai | access 已过期；refresh 会使目标 Droid 会话失效，禁止执行 |
| PhonePe | 第三方生产支付，验证接口有业务副作用，只加密留档 |
| Cloudflare Tunnel | 无安全在线只读端点；只能本地解 JWT |
| ngrok | 手上是 agent authtoken，不是 API Key；只能短暂起隧道（需授权） |
| 微信开放平台组件 | 缺 `component_verify_ticket`/`encoding_aes_key`，只能做字段级测试 |
| Discord OAuth | 无 `discord.com` 锚点，服务归属仅按 ID 形态推断（medium），先确认再测 |

### 8.4 没有真实样本 / 已失效

- **腾讯云 STS**：没有腾讯云三元组；现有证据实为**火山引擎 ECS STS**（AKTP + SessionToken），
  可用于 `cloud_volcengine` 扩展测试。
- **Azure 服务主体、Hetzner Cloud/S3、Bitwarden CLI**：只有 fixture/占位符，不可测。
- 其余 P0/P1 未列出的项：有真实形态但无验证记录，按 8.2 处理。
