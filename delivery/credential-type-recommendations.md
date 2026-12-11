# Keyrealm 凭据类型补缺建议（基于本机往期渗透记录）

- 生成日期：2026-12-12
- 方法：4 个子 agent 只读扫描 `~/penetration`、`~/vibecoding`、`~/workspace`、`~/CyberAI`、
  `~/challenge`、`~/Downloads` 等目录中的报告 / 交付物 / 凭据清单（按文件名先筛，再对子集做
  内容检索），另由复核 agent 去重、抽查证据、排除 Keyrealm 已支持的 72 种类型。
- 范围与限制：仅统计**记录中出现过的凭据形态**；未对全量二进制逐字节扫描；`~/mitmcap` 为空。
  所有密钥值在分析中均已打码，本文不含任何真实凭据值。
- **最终是否新增由你裁定**；本文只给证据、建议类型与优先级。

优先级口径：P0 = 高频 + 有稳定只读验证 + 现有类型完全没有；P1 = 高价值/高频但实现或归属需判断；
P2 = 价值高但验证成本高、证据集中或用途偏窄。

---

## 一、总览

| 优先级 | 数量 | 类型 |
|---|---|---|
| P0 | 8 | MySQL、PostgreSQL、Redis、MongoDB、Elasticsearch、GitLab、Gitea、Kubernetes |
| P1 | 13 | MSSQL、Docker Registry、认证代理、Harbor、Jenkins、Nacos、Keycloak、xxl-job、Nexus、ClickHouse、RabbitMQ、腾讯云 STS（扩展现有）、Google 用户态 OAuth |
| P2 | 14 | VPN、JWT 签名密钥、微信支付证书、APNs、Grafana、Langfuse、TDengine、隧道 token、NATS、通用 Web 会话、向量库、Azure SP、Supabase、Anthropic OAuth |

结构性缺口：现有 72 个类型中 **0 个数据库、0 个 K8s、0 个 GitLab/Gitea/Jenkins/Nexus/Harbor、
0 个代理/VPN/消息队列**。记录里最高频的恰是这些。

---

## 二、P0（建议首批实现）

| 类型 | 建议 credential_type | 类别 | 记录出现 | 只读验证 | 字段（! = sensitive） |
|---|---|---|---|---|---|
| MySQL / MariaDB / Doris / TiDB | `db_mysql` | 新增 `db/` | ~90 文件 | 握手后 `SELECT 1` / `SHOW DATABASES`（3306；Doris 9030） | host, port, username, !password, database, charset, tls |
| PostgreSQL | `db_postgresql` | `db/` | ~60 文件 | `SELECT 1` / `current_user`（5432） | host, port, username, !password, database, schema, sslmode |
| Redis / Valkey | `db_redis` | `db/` | ~44 文件 | `AUTH` + `PING/INFO`（6379）；哨兵 `SENTINEL masters` | host, port, username, !password, db, tls, sentinel_master |
| MongoDB / Atlas | `db_mongodb` | `db/` | ~24 文件 | `hello/ping`（27017 或 SRV），只读 | !uri, host, port, username, !password, auth_source, tls |
| Elasticsearch / OpenSearch | `db_elasticsearch` | `db/` | ~40 文件 | `GET /_cluster/health`、`/_cat/indices`（9200） | host, port, scheme, username, !password, !api_key, ca_cert |
| GitLab（自建） | `dev_gitlab` | `dev/` | ~20 文件 | `GET /api/v4/user`（PRIVATE-TOKEN） | base_url, username, !password, !private_token, !runner_registration_token |
| Gitea | `dev_gitea` | `dev/` | ~30 文件 | `GET /api/v1/version` + `/api/v1/user` | base_url, username, !password, !access_token, !runner_registration_token |
| Kubernetes / K3s | `cloud_kubernetes` | `cloud/` | ~20 文件 | `GET /api/v1/namespaces` 或 `/version`（Bearer / client cert） | server, namespace, cluster, !kubeconfig, !token, !client_certificate_data, !client_key_data, certificate_authority_data |

代表证据（均为抽查过的真实文件）：
- MySQL：`~/penetration/西部超导/delivery/12_5062_PAE_IMS/03_凭据/credential_inventory.md`
- PostgreSQL：`~/penetration/北控集团/子工作/delivery/…/凭据清单.md`
- Redis：`~/penetration/dsh/delivery/DSH-2026-12-01-Round3/05-未纳入Keyrealm凭据.md`
- MongoDB：`~/penetration/dsh/delivery/nz-starkredit-20261004/CREDENTIALS_MASTER.md`
- ES：`~/penetration/北控集团/子工作/delivery/…/Keyrealm入库建议.md`
- GitLab：`~/penetration/dsh/delivery/nz-starkredit-20261004/CREDENTIALS_MASTER.md`
- Gitea：`~/penetration/xaut/delivery/xautoj_gitea_凭据清单_20261009.md`
- K8s：`~/workspace/ret2shell/deploy/config/kubeconfig.yaml`

**实现提示（依赖成本）**
- 纯 HTTP/标准库可零新依赖：ES、GitLab、Gitea、K8s、ClickHouse(REST)、TDengine(REST)、
  Nexus/Harbor/Jenkins/Nacos/Keycloak/xxl-job/Grafana、Docker Registry、代理、RabbitMQ 管理 API。
- 原生协议需要新依赖：MySQL（PyMySQL 纯 Python）、PostgreSQL（pg8000 纯 Python / psycopg2-binary）、
  Redis（redis-py 纯 Python）、MongoDB（pymongo，含 C 扩展但可纯 Python 回退）、MSSQL（pymssql/pyodbc，
  均有二进制依赖）。建议优先选纯 Python 客户端，或在 P0 首批只做「HTTP 可验证」的 GitLab/Gitea/K8s/ES，
  DB 族放第二小批集中加依赖。

---

## 三、P1（第二批补缺）

| 类型 | credential_type | 类别 | 出现 | 验证 | 备注 |
|---|---|---|---|---|---|
| MSSQL | `db_sqlserver` | db | ~14 | TDS `SELECT 1`/`@@VERSION`（1433） | 西部超导出现 `sa` 明文与 5 个业务库 |
| Docker Registry / Harbor(通用) | `dev_docker_registry` | dev | ~35 | `GET /v2/`（Basic）；`/v2/_catalog` | 私有 registry 可拉源码/密钥 |
| 认证 SOCKS5/HTTP 代理 | `net_proxy` | 新增 `net/` | ~13 | 经代理请求 IP 回显接口，校验出口 IP | Bright Data / IPWO 等账号 |
| Harbor（独立管理 API） | `dev_harbor` | dev | ~6 | `GET /api/v2.0/users/current` | 系统管理员口令已实测 200 |
| Jenkins | `dev_jenkins` | dev | ~10 | `GET /me/api/json` | 记录多为未授权文件读，管理员口令较少 |
| Nacos | `dev_nacos` | dev | ~7 | `/nacos/v1/auth/login` 取 token 后只读 | 常托管全部微服务配置 |
| Keycloak | `dev_keycloak` | dev | ~18 | `/realms/{realm}/…/token` | 统一身份入口 |
| xxl-job | `dev_xxljob` | dev | ~15 | 登录/`/beat` 只读，**禁止 /run** | 默认口令 + GLUE RCE 风险 |
| Nexus | `dev_nexus` | dev | ~15 | `/service/rest/v1/status`、`/repositories` | 可投毒依赖/拉私有包 |
| ClickHouse | `db_clickhouse` | db | ~6–10 | HTTP 8123 `SELECT 1` | Smartbi 数据源解密口令 |
| RabbitMQ / AMQP | `mq_rabbitmq` | 新增 `mq/` | 2（形态完整） | 15672 `/api/overview`；AMQP 只读握手 | 阿里云 AMQP base64 用户名/口令 |
| 腾讯云 STS | **扩展现有 `cloud_tencentcloud`** | cloud | ~7 | `X-TC-Token` 调 STS GetCallerIdentity | 现有类型只有 AK/SK，无 session_token |
| Google 用户态 OAuth | `google_oauth_user`（或扩展 google_api_credentials） | cloud | ~31 | `tokeninfo`/`userinfo`；refresh 会轮换需谨慎 | `google_api_credentials` 只覆盖 API Key/GOCSPX |

---

## 四、P2（价值高/用途窄/验证成本高）

- **`net_vpn`**：WireGuard/OpenVPN/IPsec/mTLS（配置解析 + 拨测；需授权）
- **`app_jwt_secret`**：JWT_SECRET/SESSION_SECRET（离线签发自检；出现 40+ 文件）
- **`pki_wechat_pay`**：微信支付商户证书（API v3 签名只读查单；金融级）
- **`pki_apns`**：Apple APNs `.p8`（生成 JWT 做只读校验）
- **`dev_grafana`**：`/api/health` + `/api/user`（记录含离线哈希）
- **`dev_langfuse`**：`pk-lf/sk-lf`，`/api/public/projects` 只读
- **`db_tdengine`**：REST 6041 `SHOW DATABASES`（root/taosdata 默认口令）
- **`net_tunnel`**：FRP / Cloudflare Tunnel / x-ui（配置解析 + 端口连通）
- **`mq_nats`**：CONNECT+PING（4222）
- **`web_session`**：通用 Web 登录/Cookie/Bearer/.netrc/HTTP Basic（覆盖面最广，需逐站适配）
- **`db_vector`**：Weaviate/Milvus/DashVector（协议碎片化）
- **`cloud_azure_sp`**：Azure Service Principal（记录里只有 fixture，证据不足）
- **`supabase`**：anon / service_role key（anon 价值有限）
- **`llm_anthropic_oauth`**：Claude Code 用户令牌（sk-ant-oat/ort，时效短）

---

## 五、明确不建议/不单列

- **已支持**：GitHub/HuggingFace/W&B/npm、Google API Key/GOCSPX、OpenAI ChatGPT OAuth、
  S3/MinIO/COS、IM（企微/钉钉/飞书/Telegram/微信）、各云 AK/SK、SMTP/FTP/SSH/RDP/Telnet、
  地图 Key、Firebase Admin。
- **证据不足**：LDAP/AD 绑定账号（仅 Grafana bind_password）、Kerberos keytab（fixture）、
  Wi-Fi PSK（fixture）、GPG/age（fixture）、Linux shadow/htpasswd 哈希（离线哈希，建议作为
  “哈希存档”解析器而非在线凭据类型）、Terraform state/VSCode state.vscdb（凭据容器，不是服务）。
- **仅有痕迹**：Kafka、SMB、VNC（只有端口/爆破/JDBC 痕迹，无可验证凭据）；
  Oracle（仅 JDBC URL 与 fixture 级 cwallet，未拿到可验证账号）。
- **不建议单列的通用类型**：`.netrc`/HTTP Basic/浏览器 Cookie 已并入 `web_session`。

---

## 六、请裁定

可按批次勾选（示例）：
1. **第一批（HTTP 零依赖）**：`dev_gitlab`、`dev_gitea`、`cloud_kubernetes`、`db_elasticsearch`
2. **第二批（数据库 + 纯 Python 客户端）**：`db_mysql`、`db_postgresql`、`db_redis`、`db_mongodb`
3. **现有类型扩展**：`cloud_tencentcloud` 加 `session_token`；`google_api_credentials` 增加用户
   `refresh_token`（或新增 `google_oauth_user`）
4. **第三批（开发平台/中间件）**：Harbor、Jenkins、Nacos、Keycloak、xxl-job、Nexus、RabbitMQ
5. **按需再做**：P2 中的证书/密钥类与通用 web_session

> 备注：数据库类验证会引入新依赖（纯 Python 优先），会增加安装包体积；若更倾向“Keyrealm 只管
> 存、验证交给 dbx/MDUT”，也可以只加存储字段、不实现在线验证——需要你明确取舍。
