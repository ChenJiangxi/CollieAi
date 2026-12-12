# 飞书应用配置、指令速查与私有化部署

## 权限与数据隔离规则

- **工单权限**：成员只能查询自己所在群的工单（私聊同样受控）；全局管理员（`ADMIN_OPEN_IDS`）可查看全部。
- **经验库共享**：内部群默认互通；外部群（含企业外成员）默认仅限本群读写；群负责人可发「本群经验不共享」随时切换。
- **消息保留**：群聊原文默认保留 90 天（`MESSAGE_RETENTION_DAYS`），工单、经验与 `ticket_events` 操作记录不受影响。

## `@Collie` 常用指令

- **查询**：「我的待办」「张三手上有哪些单」「本群还有哪些超时的」「左门内板开裂以前怎么处理的」
- **手动建单与改单**：「建个单：B 线氮气回路巡检提级，交给李四，明早 8 点前」「#12 改到下午 3 点」「#12 换王五负责」「#12 处理完了，原因是导轨缺油」
- **统计与报表**：「出一下日报」「最近 30 天的统计」（新建/结案数、中位用时、按时率、高频设备/件号）；支持定时群日报与每周一 09:00 周报（`WEEKLY_REPORT_TIME`）
- **群设置**（群主/群负责人/管理员）：「这个群是冲压车间夜班协同群，超时找 @张三，验收人 @李四，日报 08:00」「这个群不用自动识别工单」「本群经验不共享」
- **运维辅助**：「我的ID」（查 `open_id` 与 `chat_id`）、「开通多维表」（全局管理员专用；工单的状态、负责人、截止时间可在表里改，见 [FEATURES.md](FEATURES.md#多维表)）
- **组织记忆**：「这个群有哪些规矩」「B2312 怎么规定的」「西南经销商有什么要求」「谁懂 540T」「李明擅长什么」「540T 的档案」「540T 就是冲压 B 线 540T」（合并写法）
- **主动协调**：「出一下交接班摘要」「交班时间 08:00 和 20:00」「让刘洋跟着赵磊学 540T」「给我发一份本周体检」「这个群少建点单」「我是新来的，这个群要注意什么」
- **业务数据**：「这周哪些订单有交付风险」「左门内板库存还够几天」（需配置数据源）

## 飞书开放平台配置

在 [飞书开放平台](https://open.feishu.cn/app) 创建**企业自建应用**并开启「机器人」能力，按需申请以下权限：

| 用途 | 权限 |
| --- | --- |
| 读取群内消息 | 获取群组中所有消息 `im:message.group_msg`（敏感） |
| 收 @ 与私聊消息 | 接收群聊中 @ 机器人消息事件、读取单聊消息 |
| 发消息与更新卡片 | `im:message`、以应用身份发消息、更新应用发送的消息 |
| 群与成员信息 | 获取群组信息、获取群成员列表 |
| 下载现场照片 | `im:resource` |
| 读取会议妙记 | 查看妙记文件、导出妙记转写文字 |
| 多维表同步与授权 | `bitable:app`、`drive:drive` / `docs:permission.member:create` |
| 读取群里分享的文档 | `docx:document:readonly`、`wiki:wiki:readonly`（文档还要对应用可见） |
| 管理者看板登录 | 获取用户基本信息（网页授权登录用） |
| 私信（早间待办、组织体检） | 以应用身份发消息；对方要在应用的可用范围里 |

**事件与回调配置**（需先本地启动程序再在后台保存长连接）：

- 事件订阅（长连接）：`im.message.receive_v1`、`im.chat.member.bot.added_v1`、`im.chat.member.user.added_v1`（新人进群发入门卡片）
- 回调配置（长连接）：`card.action.trigger`

完成后发布版本并由企业管理员审批，即可拉机器人进群。

## 体检：`python -m app.doctor`

配好之后、正式启动之前先跑一次体检。它逐项检查，每项标 ✓ 正常、✗ 没配好、! 提醒、- 跳过，没配好的项下面用 → 写着去哪里配：

```bash
.venv/bin/python -m app.doctor                        # 配置、数据库、模型、飞书凭据与权限、业务数据
.venv/bin/python -m app.doctor --chat oc_xxx          # 另外查这个群：群信息、成员、能不能读群消息
.venv/bin/python -m app.doctor --chat oc_xxx --send   # 再往这个群发一张测试卡片并更新一次
.venv/bin/python -m app.doctor --dm ou_xxx            # 给这个人发一条测试私信
.venv/bin/python -m app.doctor --no-llm               # 不调模型
```

用 Docker 部署时在容器里跑：`docker compose exec collie python -m app.doctor`。

| 部分 | 查什么 |
| --- | --- |
| 基本配置 | App ID、App Secret、模型密钥有没有设；备用模型、看图模型是不是三项配齐；时区、定时（日报、周报、早间待办、备份）、数字配置能不能识别、在不在范围内；全局管理员 `ADMIN_OPEN_IDS` 像不像 open_id；`SIM_MODE` 是不是误开；告警口令长度；看板登录要加的重定向 URL |
| 数据库 | SQLite 版本支不支持全文检索（要 3.34 以上）、数据文件能不能写、现有群数和单数、磁盘剩余；备份目录能不能写、最近一份备份是什么时候的 |
| 模型接口 | 主模型、备用模型各调两次：一次看能不能按 JSON 输出（识别工单要用），一次看会不会调用工具（@Collie 问答要用）；配了看图模型就发一张纯色图试试 |
| 飞书 | 能不能拿到 tenant_access_token；机器人是否已启用；能不能拿到长连接地址；已开通的权限里有没有「获取群组中所有消息」`im:message.group_msg`、收私聊、以应用身份发消息；有没有申请了还没生效的权限；机器人在哪些群；下载图片、妙记、云文档、知识库、多维表这几类接口缺不缺权限 |
| 指定的群 | 加 `--chat` 后：群信息、成员数、能不能读群消息；再加 `--send` 发一张卡片并更新一次，确认发消息和更新卡片的权限 |
| 业务数据 | 配了 `DATASOURCES_FILE` 时，每个数据源跑一次 `SELECT 1`，监控规则指的数据源和群对不对 |
| 服务 | 本机 `/healthz` 有没有在跑；不正常时原样列出原因（飞书长连接、数据库、提醒轮询） |

几点说明：

- 体检只读：不建库、不改库。只有加了 `--send`、`--dm` 才会真的发消息。模型每家调两次，每次几十个 token。
- 缺权限是用假编号去调接口试出来的：飞书在缺权限时回 99991672，报错里列出要开的权限名和申请链接，体检原样打印出来；回别的错（比如「找不到」）说明权限已开。
- 事件订阅、回调订阅、可用范围没有接口能查，体检最后会列出来，要到飞书后台手动核对。
- 有 ✗ 的项时退出码为 1，可以放进部署脚本里当启动前的检查。标「服务会拒绝启动」的项，和下面「启动时的配置校验」是同一套判断。
- 飞书部分按官方接口文档写，还没在真实企业飞书里跑过。

## 运维：启动校验、每天备份、健康检查

### 启动时的配置校验

`python -m app.main` 启动时先校验配置（`app/preflight.py`），有错就把全部问题一次列出来、退出，不带着写错的配置跑起来。以前有几种写错是不报错的：每天预算写成「50万」会按 0（不限）处理，日报时间写成「18点」日报就一直不发，看图模型漏配一项就悄悄不看图。

| 拒绝启动 | 只在日志里提醒 |
| --- | --- |
| `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、模型密钥没设；`SIM_MODE=1`（演示开关，开着时看板谁都能选人登录） | App ID 不是 `cli_` 开头；`FEISHU_DOMAIN` 不是国内飞书或海外 Lark 的地址 |
| 备用模型、看图模型三项（`*_BASE_URL`、`*_API_KEY`、`*_MODEL`）只配了一部分；单价写法认不出 | `ADMIN_OPEN_IDS` 没设或不像 open_id |
| `TZ_NAME` 认不出；数字配置不是整数或超出范围（比如 `HTTP_PORT` 要在 1–65535）；`DAILY_REPORT_TIME`、`WEEKLY_REPORT_TIME`、`PERSONAL_DIGEST_TIME`、`BACKUP_TIME` 不是 HH:MM 也不是 off | `PUBLIC_BASE_URL` 没设（看板飞书登录用不了） |
| `SESSION_SECRET` 设了但不到 16 位 | `ALARM_TOKEN` 不到 16 位 |
| SQLite 不支持 trigram 全文检索；数据库目录、备份目录不能写 | `DATASOURCES_FILE` 指定的文件不存在 |
| 业务数据配置文件不是合法 JSON | |

校验通过后试拿一次飞书 token 和机器人信息，失败时说清是凭据不对（附错误码的意思）、网络不通还是应用没加机器人能力，然后退出。演示模式 `python -m app.sim` 也跑同一套校验，只是不查飞书相关的项。

### 每天备份

服务每天 `BACKUP_TIME`（默认 `03:30`）把数据库在线备份一份到 `BACKUP_DIR`（默认数据库所在目录下的 `backup/`，也就是 `data/backup/`），文件名是 `collie-年月日-时分.db`，**只留最新一份**。

- 用 SQLite 的备份接口从另一个连接整库复制，库是 WAL 模式，备份期间群里照常收消息、点按钮，备份拿到的是开始那一刻的完整快照。
- 先写成 `.tmp`，跑一遍 `PRAGMA quick_check` 通过后才替换旧备份；任何一步失败，旧备份都不动。磁盘放不下也会直接报失败。
- 失败一小时后重试，当天试满 3 次还不行就私信 `ADMIN_OPEN_IDS` 里的人。服务在备份时间没开着，当天开起来后补一次。
- 备份文件权限是 600（只有运行服务的用户能读），里面是全部数据，复制到别处时同样注意。
- 不想备份就设 `BACKUP_TIME=off`；演示模式默认不备份。

升级、迁移前手动备份一份（服务在跑也可以，同样只留最新一份）：

```bash
.venv/bin/python -m app.backup
docker compose exec collie python -m app.backup   # Docker 部署时
```

恢复：

1. 停掉服务（`docker compose stop`）；
2. 把备份文件复制成 `DB_PATH`（比如 `cp data/backup/collie-20261213-0330.db data/collie.db`）；
3. 删掉旁边的 `data/collie.db-wal`、`data/collie.db-shm`；
4. 启动服务。

只留一份的意思是：如果是数据被改错了，而且错过了当天的备份时间才发现，备份里也是改错之后的样子。要留历史，就在宿主机上定时把 `data/backup/` 复制到别的机器或对象存储。

### 健康检查

`GET /healthz` 三项都正常才回 200，否则回 503，原因写在返回里：

- 飞书长连接在运行（演示模式不查）；
- 数据库能读（5 秒内）；
- 提醒轮询最近 20 分钟内跑完过一轮（一轮里会调模型写交班摘要、组织体检，正常也可能要几分钟）。

Docker 镜像自带 `HEALTHCHECK`：每分钟跑一次 `python -m app.healthcheck`（只用标准库请求本机 `/healthz`），启动后给 60 秒，连续 3 次不正常标为 unhealthy。看状态和最近几次的输出：

```bash
docker compose ps
docker inspect --format '{{json .State.Health}}' $(docker compose ps -q collie)
```

注意 unhealthy 只是一个标记，Docker（包括 compose 的 `restart: unless-stopped`）不会因此重启容器。飞书长连接断了时进程自己会退出，由 `restart` 拉起来；数据库读不了、轮询卡住这两种要人看日志处理，想自动重启可以另外跑一个按健康状态重启容器的工具（比如 autoheal）。不用 Docker 时，可以让监控系统直接请求 `/healthz`。

## 设备告警 Webhook 接入

配置 `ALARM_TOKEN` 后，设备、MES 或巡检系统可直接向本机告警接口推送事件并生成待确认工单卡：

```bash
curl -X POST http://127.0.0.1:8790/api/alarm \
  -H "X-Alarm-Token: $ALARM_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"chat_id":"oc_xxx","title":"540T 滑块温度连续超阈值","detail":"连续三个周期超 65℃","equipment":"冲压 B 线 540T","priority":"高","due_minutes":30}'
```

模型可通过 `LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` 切换至任意 OpenAI 兼容服务（DeepSeek / 通义 / Kimi / 私有模型）。

## 模型用量、估算费用和每天预算

每次调模型都会记一行（表 `llm_usage`，留 120 天）：用途、模型、输入和输出 token、估算费用、成没成功。全局管理员在看板总览最下面的「模型用量」看汇总。

| 配置 | 作用 |
| --- | --- |
| `LLM_PRICE` | 主模型单价，元 / 百万 token，写成「输入,输出」或「输入,输出,缓存命中的输入」，比如 `2,8,0.04`。不填时：主模型是 DeepSeek 按 `2,8,0.04`（pro 按 `9,27,0.3`）估，这是 2026-12-13 查的官网工作日高峰价，闲时半价，估出来偏高；别的模型不填就只记 token |
| `LLM_FALLBACK_PRICE` / `VISION_PRICE` | 备用模型、看图模型的单价，写法同上 |
| `LLM_DAILY_TOKEN_BUDGET` | 每天最多用多少 token（按 `TZ_NAME` 的日期，0 点重算），0 不限。到了预算就暂停群聊自动识别、看图和风险监控摘要，私信 `ADMIN_OPEN_IDS` 里的人一次；@ 问答、妙记整理、新单找以前类似的、结案整理经验、私信摘要照常 |

token 数取模型接口返回的 `usage`（`prompt_tokens`、`completion_tokens`；缓存命中读 DeepSeek 的 `prompt_cache_hit_tokens` 或 OpenAI 的 `prompt_tokens_details.cached_tokens`）。接口没返回 `usage` 的模型服务记成 0，预算也就管不住它。调用失败记一次、token 记 0。体检命令会列出单价和预算的配置情况。

怎么定预算：先不设，跑一周看「平均每天 token」，按它的两到三倍设，留出群里忙的日子。改完重启服务生效。

## 本地演示（不连飞书）

```bash
LLM_API_KEY=你的模型密钥 .venv/bin/python -m app.sim          # 打开 http://127.0.0.1:8791/sim
LLM_API_KEY=你的模型密钥 .venv/bin/python -m app.sim --reset  # 清空演示数据重来
```

网页里模拟了一家整车厂的三个群（冲压夜班群、总装协同群、一个外部供应商群），预置了几条以前的处理经验。可以：
- 切换发言人在群里说话；
- 用右边的剧本一句句发；
- 点卡片上的按钮；
- 用左下角「快进」看到期提醒、超时提醒和日报。

识别工单、整理经验照常调模型。数据存在 `data/sim.db`，和正式库分开；妙记、看图、多维表在演示里不可用。


## 管理者看板的登录

看板用飞书网页授权登录，需要：
- 配置 `PUBLIC_BASE_URL`（看板对外的地址）；
- 在飞书后台「安全设置 → 重定向 URL」里加上 `{PUBLIC_BASE_URL}/admin/callback`；
- 给应用开通获取用户基本信息的权限（以后台为准）。

服务默认只听 `127.0.0.1`，对外要放在反向代理后面。演示模式不走飞书登录，登录页直接选一个人。

## 业务数据与风险监控配置

在 `DATASOURCES_FILE`（默认 `data/datasources.json`）里写数据源和监控规则，格式见 `app/datasources.py` 开头的说明。支持 SQLite、PostgreSQL、MySQL；后两种要另装 `asyncpg` 或 `aiomysql`。带密码的连接串放进环境变量，用 `dsn_env` 指定变量名。外部群（有企业外的人）不在 `"chats": "*"` 的范围里，要查必须把群 ID 单独写进 `chats`；全局管理员在外部群里也一样。

最稳妥的做法是在数据库那边建一个只读账号，只开放需要的视图。Collie 这边也做了限制：只接受一条 SELECT、用只读连接、设超时、限行数。

## 代码模块结构

| 模块 | 职责 |
| --- | --- |
| `app/events.py` | 飞书长连接收消息、卡片回调、进群事件与内容转文本 |
| `app/extractor.py` | 群静默后结合上下文调用模型建单、改单、结单 |
| `app/tickets.py` | 工单状态机、权限校验、审计留痕与撤销 |
| `app/knowledge.py` | 结案经验提取与 SQLite FTS 三字切词检索 |
| `app/assistant.py` | `@Collie` 问答与工具调度（按人/群隔离） |
| `app/minutes.py` | 飞书妙记链接解析为待确认工单 |
| `app/report.py` | 日报、周报与 30 天统计 |
| `app/people.py` | 群成员、群设置与权限边界 |
| `app/worker.py` | 定时提醒、超时升级、日报周报与消息过期清理 |
| `app/bitable.py` | 飞书多维表同步：工单、经验、标准做法、规矩推上去；工单的状态、负责人、截止时间定时拉回 |
| `app/cards.py` | 飞书交互卡片构造 |
| `app/webhook.py` | 健康检查与设备告警接口 |
| `app/learning.py` | 采纳反馈、复发提醒、标准做法起草/修订/批准 |
| `app/decisions.py` | 规矩：识别、理由、客户/项目约定、违反提醒、检索 |
| `app/expertise.py` / `app/entities.py` | 谁懂什么、关键人风险；设备件号客户档案与别名 |
| `app/handover.py` / `app/links.py` | 交接班摘要；跨群同步 |
| `app/review.py` | 旧规矩、旧标准做法定期复查 |
| `app/docs.py` / `app/datasources.py` | 飞书文档读取检索；业务数据只读问数与风险监控 |
| `app/onboarding.py` / `app/mentoring.py` / `app/digest.py` | 新人入门；带教；早间待办与组织体检私信 |
| `app/privacy.py` | 外部群与模型输入脱敏 |
| `app/admin/` | 管理者看板：`auth.py` 飞书登录，`api.py` 总览统计，`pages.py` 工单查询和群设置，`knowledge.py` 经验、标准做法、规矩的管理，`export.py` 工单和知识导出 CSV，`static/` 页面和共用样式 |
| `app/sim/` | 本地演示模式（假飞书、剧本、模拟业务库） |
| `app/doctor.py` | 体检：逐项检查配置、模型、飞书凭据和权限 |
| `app/preflight.py` / `app/backup.py` / `app/healthcheck.py` | 启动时的配置校验（体检也用）；每天在线备份数据库、手动备份；Docker 健康检查 |
| `app/llm.py` / `app/usage.py` | 调模型（主用、备用、看图）；每次调用记用量、估算费用，管每天的 token 预算 |

## 已知边界与试点说明

- 首版尚未在真实企业飞书后台完成全量联调，首次接入需按后台实际权限名微调。
- 现场照片看图需单独配置多模态视觉模型（`VISION_*`）。
- 多维表只有工单的状态、负责人、截止时间能拉回，其余是单向；读写接口（`records/search`、增量更新、`null` 清空格子）按官方文档写，没有在真实飞书里跑过。
- 文档读取、新人进群事件、看板飞书登录、私信，都还没在真实飞书里验证；业务数据只在 SQLite 上跑过，PostgreSQL / MySQL 未实测。
- 当前为单进程 + SQLite（`data/collie.db`），适合几十个群规模试点；更大规模建议迁移 PostgreSQL 并拆分进程。
- Docker 镜像的健康检查、每天备份、启动校验是照 Docker 和 SQLite 的文档写的，还没有构建镜像实际跑过；备份只留最新一份，要留历史得自己定时复制出去。
