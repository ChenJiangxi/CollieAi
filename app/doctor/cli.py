"""体检命令入口：python -m app.doctor。"""

import argparse
import asyncio
import sys

from .. import feishu
from .. import timeutil as tu
from ..config import get_settings
from .report import Report, SKIP
from .feishu_check import check_feishu
from .basic import check_config, check_datasources, check_db, check_identity, check_service
from .llm_check import check_llm
from .ding_check import check_dingtalk
from .wecom_check import check_wecom
from .agents_check import check_agents


async def amain(args: argparse.Namespace) -> int:
    r = Report()
    print(f"Collie 体检 · {tu.local().strftime('%Y-%m-%d %H:%M')}")
    from .. import setup
    check_config(r, setup.load_readonly())  # 配置向导存在库里的凭据也叠上（环境变量优先），和服务启动时看到的一样
    check_db(r)
    if args.no_llm:
        r.head("模型接口")
        r.add(SKIP, "模型", "加了 --no-llm，没调")
    else:
        await check_llm(r)
    ding, wecom, other = ("ding:",), ("wecom:",), ("ding:", "wecom:")
    try:
        await check_feishu(r, "" if args.chat.startswith(other) else args.chat, args.send,
                           "" if args.dm.startswith(other) else args.dm)
        await check_dingtalk(r, args.chat if args.chat.startswith(ding) else "", args.send,
                             args.dm if args.dm.startswith(ding) else "")
        await check_wecom(r, args.chat if args.chat.startswith(wecom) else "", args.send,
                          args.dm if args.dm.startswith(wecom) else "")
        await check_agents(r)
        await check_identity(r)
    finally:
        await feishu.close()
    await check_datasources(r)
    await check_service(r)
    print("\n体检查不到、要到飞书后台手动核对的：")
    print("  · 事件订阅选「长连接」，订阅 im.message.receive_v1、im.chat.member.bot.added_v1、im.chat.member.user.added_v1")
    print("  · 要会开完自动整理待办：事件订阅再加 minutes.minute.generated_v1（妙记生成），群设置里写会议标题关键字；"
          "妙记要对应用可见")
    print("  · 设备监控等其他机器人发进群的告警要自动派单：开通「获取群组中用户和机器人消息」，并把那个机器人和 Collie "
          "拉进同一个群；自定义机器人（Webhook）发的能不能收到没实测，收不到就改用 POST /api/alarm")
    print("  · 回调订阅选「长连接」，订阅 card.action.trigger")
    print("  · 「可用范围」包含要用 Collie 的人（私信、看板登录都要求在范围内）")
    print("  · 岗位助手用自己的机器人发言的：它的应用也要加机器人能力、回调订阅选长连接并订阅 card.action.trigger、"
          "可用范围和通讯录权限范围包含群里的人，并把它的机器人拉进要它说话的群（不在群里的会自动改用主机器人发）")
    print("  · 改过权限、事件之后，创建版本并发布，等企业管理员审批")
    if get_settings().dingtalk_client_id:
        print("  · 钉钉：应用加「机器人」能力、消息接收模式选「Stream 模式」并发布；把机器人加进要用的群"
              "（群设置 → 机器人 → 添加机器人，选企业内部机器人）；可见范围包含要私信的人")
    s = get_settings()
    if s.wecom_bot_id or s.wecom_token:
        print("  · 企业微信：智能机器人开「API 模式」（长连接，或回调地址填 PUBLIC_BASE_URL/wecom/callback），机器人名字和 "
              f"BOT_NAME（{s.bot_name}）一样；把机器人拉进要用的群，并在群里先 @它 说一句（企业微信要求有人先给机器人发过消息，"
              "它才能往这个会话主动发提醒）；要私信谁，那个人先在单聊里给机器人发一句")
    print("\n" + r.summary())
    return 1 if r.failed() else 0


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m app.doctor", description="Collie 体检：查配置、模型、飞书凭据和权限")
    p.add_argument("--chat", default="", help="另外检查这个群（飞书 oc_ 开头，钉钉 ding:cid 开头，企业微信 wecom: 开头）：群信息、成员、能不能读消息")
    p.add_argument("--send", action="store_true", help="配合 --chat：往群里发一张测试卡片并更新一次")
    p.add_argument("--dm", default="", help="给这个人发一条测试私信（飞书 ou_ 开头，钉钉 ding: 加 userid，企业微信 wecom: 加 userid）")
    p.add_argument("--no-llm", action="store_true", help="不调模型")
    args = p.parse_args()
    if args.send and not args.chat:
        p.error("--send 要和 --chat 一起用")
    sys.exit(asyncio.run(amain(args)))
