<div align="center">

<img src="docs/media/workflow.jpg" alt="CollieAI 飞书群工单闭环示意：自动建单、对话改单、验收结案与经验库沉淀" width="100%">

# CollieAI

**住在飞书群里的工单与经验库助手，机器人在群里叫 Collie。**<br>
不改变现场人员在群里聊天的习惯：群里提到异常自动弹出待确认工单卡，照常说话即可更新负责人与进度，到期分级催办，结案后自动沉淀成团队可复用的故障经验库。

[工单流转](#一张工单怎么走) &nbsp;·&nbsp; [核心能力](#核心能力) &nbsp;·&nbsp; [快速启动](#快速启动) &nbsp;·&nbsp; [组织能力详解](docs/FEATURES.md) &nbsp;·&nbsp; [飞书配置与部署](docs/SETUP.md)

<sub>A Feishu (Lark) group ticket & knowledge-base agent for manufacturing and ops teams: auto-extracts tickets from chat, meeting minutes, field photos, and equipment alarms via WebSocket long connection.</sub>

</div>

---

## 一张工单怎么走

1. **安静建单 + 经验先给**：群里出现问题（例如「左门内板连续开裂，批次 B2312，2160 件在制品」），静默 20 秒后Collie 自动回复**待确认**卡片，附标题、级别、提出人与历史相似处理办法。
2. **确认指派**：点击「确认建单」后转为**处理中**并 @ 负责人；未定人时提醒认领。
3. **照常聊天，同步改单**：群内说「模修班王工接了，30 分钟内到」，卡片自动同步负责人与截止时间，并附带「撤销」按钮；全流程留痕写入 `ticket_events`。
4. **到期与超时分级提醒**：截止前 30 分钟提醒负责人，到期再提醒一次，超时 1 小时升级找群负责人；卡片支持一键「延后 1 小时 / 延到明早 9 点」。
5. **提出人闭环验收**：说「间隙调了 +0.05 mm，首件复检通过」或点「处理完了」后转为**待验收**并 @ 提出人；验收通过即结案，不通过则退回重做。
6. **自动沉淀经验库**：结案后由模型整理为结构化经验（现象、原因、处理办法、设备、件号、工序、用时），下次同类问题出现时自动前置推荐。

## 核心能力

| 维度 | 能力说明 |
| --- | --- |
| **多源输入** | 支持普通群聊、**飞书会议妙记链接**逐项拆待办、**现场照片视觉识别**（配 `VISION_*`）及 **MES / 设备告警 Webhook** |
| **经验库隔离** | 内部群默认互通（跨车间复用历史做法）；含外部人员的供应商群默认完全隔离，也可按群开关 |
| **自然语言指令** | `@Collie` 支持查待办、查超时、问历史处理办法、直接建单/改单、生成群日报/周报及 30 天统计 |
| **经验检验与提炼** | 推荐过的老办法记录用没用上、管不管用；同类经验攒够 3 条自动起草**标准做法**，群负责人批准后优先推荐；同一设备 30 天内第 3 次出问题提醒根治 |
| **组织记忆** | 群里定下的**规矩**（带理由，可挂在客户/项目上）、**谁懂什么**、设备件号**档案与别名**、群里分享的**飞书文档**都进记忆，按群权限检索 |
| **主动协调** | 交接班摘要、跨群同步、每人早间待办私信、管理者每周组织体检、高优先级加速升级、「按以往用时可能来不及」预警、没照规矩做的提醒 |
| **业务数据** | 只读接入 ERP / MES / CRM 数据库，大白话问订单交期、库存；风险监控定时跑，有风险发预警卡片 |
| **管理者看板** | `/admin` 飞书登录：积压、用时、按时率、识别准确率、反复出问题、关键人风险、带教进展、Collie 帮了多少忙 |
| **多维表汇总** | 全局管理员可一键开通飞书多维表，汇总全部群的工单、经验、标准做法与规矩；工单的状态、负责人、截止时间可直接在表里改，几分钟内同步回群里 |
| **零公网长连接** | 走飞书 WebSocket 长连接收事件与卡片回调，内网/本机即可运行；模型兼容 DeepSeek、通义、Kimi 或私有部署 |

## 快速启动

```bash
git clone https://github.com/ChenJiangxi/CollieAi.git
cd CollieAi
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env   # 配置 FEISHU_APP_ID、FEISHU_APP_SECRET 与模型密钥
.venv/bin/python -m app.doctor   # 体检：逐项检查配置、模型和飞书权限，告诉你哪项没配好
.venv/bin/python -m app.main
```

不连飞书也能先看效果——本地演示模式用网页模拟三个工作群（冲压夜班、总装协同、外部供应商群），带剧本、快进时间和管理者看板：

```bash
LLM_API_KEY=你的模型密钥 .venv/bin/python -m app.sim   # 打开 http://127.0.0.1:8791/sim ，看板在 /admin
```

或使用 Docker Compose 私有化部署：

```bash
cp .env.example .env
docker compose up -d --build
```

飞书开放平台权限清单、长连接事件/回调配置、体检命令、`@Collie` 完整指令、设备告警 Webhook 接口与代码模块说明见 [`docs/SETUP.md`](docs/SETUP.md)。
