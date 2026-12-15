"""体检：逐项检查配置、数据库、模型接口、飞书凭据和权限，打印哪项没配好、去哪里配。

  .venv/bin/python -m app.doctor                          # 配置、数据库、模型、飞书凭据与权限、业务数据
  .venv/bin/python -m app.doctor --chat oc_xxx            # 另外查这个群：群信息、成员、能不能读群消息
  .venv/bin/python -m app.doctor --chat oc_xxx --send     # 再往这个群发一张测试卡片，并更新一次
  .venv/bin/python -m app.doctor --dm ou_xxx              # 给这个人发一条测试私信（早间待办、组织体检要用）
  .venv/bin/python -m app.doctor --chat ding:cidxxx --send  # 钉钉的群（ding: 加 openConversationId），--dm ding:userid 同理
  .venv/bin/python -m app.doctor --chat wecom:chatid --send # 企业微信的群（服务没在跑时临时连长连接发），--dm wecom:userid 同理
  .venv/bin/python -m app.doctor --no-llm                 # 不调模型

岗位助手配了自己飞书应用的（AGENT_QUALITY_APP_ID 这类环境变量有值），另外查它的凭据、机器人、长连接和权限，
以及主机器人读通讯录换 user_id 的权限（助手用自己的机器人 @ 人、收按钮回调时要换算）。
统一身份（IDENTITY_MATCH）要按手机号邮箱归并时，查飞书读手机号、邮箱的权限，以及库里已经打通了几个人。
配了钉钉（DINGTALK_CLIENT_ID）的，另外查钉钉凭据、Stream 连接地址和各接口的权限（假编号试探，钉钉缺权限回 403 并列出
权限点）；--chat、--dm 给 ding: 开头的编号时查钉钉的群、发钉钉的测试卡片和私信。
配了企业微信（WECOM_BOT_ID 或 WECOM_TOKEN 等）的，另外查企业微信：配置配齐没有；长连接模式下服务在跑就看服务报的连接状态
（同一个机器人同时只能有一个长连接，体检另连会把服务顶掉），没在跑才临时订阅一下；回调模式下按企业微信保存回调地址的样子
造一个校验请求去访问 PUBLIC_BASE_URL/wecom/callback，看地址通不通、加解密对不对得上；配了自建应用的查查人名的权限。

密钥照常从环境变量读（比如 secret exec FEISHU_APP_ID FEISHU_APP_SECRET DEEPSEEK_API_KEY -- ...）。
只读：不建库、不改库；只有加了 --send、--dm 才会真的发消息。模型每家调两次，每次几十个 token。
有「没配好」的项退出码为 1，只有提醒时为 0。

飞书接口按官方文档写（权限列表 application/v6/scopes、机器人信息 bot/v3/info、长连接地址 /callback/ws/endpoint），
还没在真实企业飞书里跑过。权限是用假编号去调接口试出来的：飞书在缺权限时回 99991672 并列出要开的权限名，
回别的错（比如「找不到」）说明权限已开。
"""

from .cli import amain, main
from .report import FAIL, OK, SKIP, WARN, Item, Report

__all__ = ["amain", "main", "Report", "Item", "OK", "WARN", "FAIL", "SKIP"]
