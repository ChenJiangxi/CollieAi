"""有人 @机器人 或私聊机器人：带工具的问答（查单、建单、改单、查经验、日报、群设置、开通多维表）。"""

import json
import logging
import re

from . import (agents, alarms, approvals, bitable, channels, consult, datasources, db, decisions, delegations, digest,
               docs, entities, expertise, feishu, handover, identity, knowledge, learning, links, llm, mentoring, minutes,
               onboarding, patrol, people, prompts, report, roles, signoff, tickets, transfer, warroom)
from . import timeutil as tu
from .cards import STATUS, status_label
from .config import get_settings

log = logging.getLogger(__name__)

MAX_STEPS = 6


def _fn(name: str, desc: str, props: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": required or []}}}


PERSON = {"type": "string", "description": "人名；说「我」就填「我」"}
TOOLS = [
    _fn("list_tickets", "查工单列表", {
        "scope": {"type": "string", "enum": ["this_chat", "mine", "person", "all_chats"],
                  "description": "this_chat 本群；mine 提问人负责或协办的；person 某人负责或协办的；all_chats 所有群"},
        "person": PERSON,
        "status": {"type": "string", "enum": ["active", "overdue", "closed", "all"],
                   "description": "active 未结束（默认）；overdue 处理中且已过截止时间（问超时的单用这个）"},
        "limit": {"type": "integer"}}),
    _fn("get_ticket", "看一张工单的详情和处理记录", {"id": {"type": "integer"}}, ["id"]),
    _fn("create_ticket", "建一张工单（直接进入处理中）", {
        "title": {"type": "string", "description": "15 字以内"}, "detail": {"type": "string"},
        "assignee": PERSON,
        "collaborators": {"type": "array", "items": {"type": "string"}, "description": "协办人的名字（负责人之外一起处理的人）"},
        "due": {"type": "string", "description": "YYYY-MM-DD HH:MM"},
        "priority": {"type": "string", "enum": ["高", "中", "低"]},
        "equipment": {"type": "string"}, "part": {"type": "string"}, "process": {"type": "string"}}, ["title"]),
    _fn("update_ticket", "改工单的截止时间、级别、类别，换跟进的岗位助手，或记一条进展（换负责人用 transfer_ticket）。"
        "改了类别，跟进的岗位助手会按新类别自动换；「#12 交给设备助手跟」用 agent 点名", {
        "id": {"type": "integer"}, "due": {"type": "string", "description": "YYYY-MM-DD HH:MM"},
        "priority": {"type": "string", "enum": ["高", "中", "低"]},
        "category": {"type": "string", "enum": list(tickets.CATEGORIES), "description": "工单类别，确实变了才填"},
        "agent": {"type": "string", "description": "点名由哪个岗位助手跟进，比如「设备助手」；填「Collie」表示不归岗位助手。没说就不填"},
        "note": {"type": "string"}}, ["id"]),
    _fn("transfer_ticket", "把一张工单转给另一个人负责（换负责人）：「#12 转给李明」「这单交给赵磊负责」「#5 以后交给孙浩」。"
        "原来有负责人的，会把这张单到现在的情况写成交接摘要 @ 新负责人。只是加人一起处理用 collaborators；"
        "请假、出差期间让别人临时代管（「我明天到周五请假，单子交给李明」）用 set_delegation，不换负责人", {
        "id": {"type": "integer", "description": "工单号；没说而本群只有一张没结束的单时可以不填"},
        "to": {"type": "string", "description": "新负责人的名字；说「我」就填「我」"},
        "keep_old": {"type": "boolean", "description": "原负责人留下来协办（原话里说了「我继续配合」「我也还跟着」才填 true）"}},
        ["to"]),
    _fn("collaborators", "加或去掉工单的协办人（负责人之外一起处理的人，能记进展、点「处理完了」，到期提醒一起 @，责任仍在负责人）。"
        "「@赵磊 你也一起看下 #12」「#12 加李明协办」「我来配合」「去掉 #12 的协办人李明」。换负责人用 transfer_ticket", {
        "id": {"type": "integer", "description": "工单号；没说而本群只有一张处理中的单时可以不填"},
        "add": {"type": "array", "items": {"type": "string"}, "description": "要加的人名；说「我」就填「我」"},
        "remove": {"type": "array", "items": {"type": "string"}, "description": "要去掉的人名"}}),
    _fn("resolve_ticket", "标记工单处理完（会请提出人验收；命中本群会签规则的，请规则里的角色签字）", {
        "id": {"type": "integer"}, "result": {"type": "string"}, "cause": {"type": "string"}}, ["id"]),
    _fn("drop_ticket", "撤掉一张工单", {"id": {"type": "integer"}, "reason": {"type": "string"}}, ["id"]),
    _fn("accept_ticket", "验收通过一张待验收的工单（提出人、验收人或群负责人才行）；待会签的单就是签字"
        "（「质量这边签了」「#12 我同意结案」，按提问人担任的角色签）", {
        "id": {"type": "integer"}, "comment": {"type": "string", "description": "签字意见（会签时有就填）"}}, ["id"]),
    _fn("reject_ticket", "把一张待验收的工单退回重做；待会签的单就是不同意（会签里的角色才行），退回处理中",
        {"id": {"type": "integer"}, "reason": {"type": "string"}}, ["id"]),
    _fn("search_experience", "查以前类似问题怎么处理的：已批准的标准做法、处理经验，以及采用情况", {"query": {"type": "string"}}, ["query"]),
    _fn("rules", "查规矩：本群在用的规矩，或按关键词查（比如某个批次、某台设备怎么规定的）", {
        "query": {"type": "string", "description": "关键词；不填就列出本群在用的规矩"}}),
    _fn("add_rule", "记一条规矩（有人明确让你记下以后都要照着做的事）", {
        "content": {"type": "string"}, "equipment": {"type": "string"}, "part": {"type": "string"},
        "replaces": {"type": "integer", "description": "替换本群哪条在用的规矩（编号）"}}, ["content"]),
    _fn("end_rule", "停用一条规矩", {"id": {"type": "integer"}}, ["id"]),
    _fn("experts", "谁懂什么：按设备、件号或关键词找处理过的人；或者看某个人处理过哪些问题", {
        "topic": {"type": "string", "description": "设备、件号、关键词，比如 540T"},
        "person": {"type": "string", "description": "人名：看这个人擅长什么"}}),
    _fn("link_ticket", "把一张单同步到另一个内部群（这件事会影响那个团队）", {
        "id": {"type": "integer"}, "chat": {"type": "string", "description": "目标群的名字"},
        "reason": {"type": "string", "description": "对那个团队的影响"}}, ["id", "chat"]),
    _fn("war_room", "给一张处理中的单拉抢修群：新建一个飞书群，把负责人、提出人、协办人和本群的班长、设备拉进来，进展和验收在新群里同步"
        "（「拉个抢修群」「#12 建个群一起处理」）", {
        "id": {"type": "integer", "description": "工单号；没说而本群只有一张处理中的单时可以不填"}}),
    _fn("consult_ticket", "跨领域会商：一张单牵涉好几个岗位（比如开裂既是质量问题，也和模具、交付有关），让相关的岗位助手各给一段本领域分析，"
        "Collie 汇总成会商卡片，列出几个做法由负责人拍板（「#12 会商一下」「让质量和设备一起看看 #12」「#12 要不要停线，大家商量下」）", {
        "id": {"type": "integer", "description": "工单号；没说而本群只有一张没结束的单时可以不填"},
        "agents": {"type": "array", "items": {"type": "string"},
                   "description": "点名要参加的助手，比如 [\"质量助手\", \"设备助手\"]；没点名就不填，按这张单的内容找相关的"},
        "focus": {"type": "string", "description": "想重点商量什么，比如「要不要停线」；没说就不填"}}),
    _fn("decide_consult", "定会商结论（负责人或群负责人）：选会商卡片上的第几个做法，或者直接说定的做法"
        "（「#12 就按做法 2」「#12 会商结论：先换模再复检」）", {
        "id": {"type": "integer", "description": "工单号；没说而本群只有一张没结束的单时可以不填"},
        "option": {"type": "integer", "description": "选卡片上的第几个做法（从 1 起）；自己写结论时不填"},
        "conclusion": {"type": "string", "description": "自己定的做法（不选卡片上的做法时填）"}}),
    _fn("handover", "生成本班到现在的交接班摘要", {}),
    _fn("profile", "看一个设备、件号、客户或项目的档案：历次问题、处理人、标准做法、相关规矩、别名", {
        "name": {"type": "string"}, "kind": {"type": "string", "enum": ["设备", "件号", "客户", "项目", "供应商"]}},
        ["name", "kind"]),
    _fn("same_thing", "告诉系统两个写法是同一个设备或件号（比如「540T」就是「冲压 B 线 540T」），以后统一算", {
        "kind": {"type": "string", "enum": ["设备", "件号", "客户", "项目", "供应商"]},
        "name": {"type": "string", "description": "标准名"}, "alias": {"type": "string", "description": "另一种写法"}},
        ["kind", "name", "alias"]),
    _fn("ask_data", "查业务系统的数据（订单、交期、库存、产量等），用大白话问", {
        "question": {"type": "string"}}, ["question"]),
    _fn("onboarding", "给新人的入门介绍：这个群是做什么的、规矩、标准做法、遇到问题找谁", {}),
    _fn("checkup", "把本周组织体检（各群关键数字、最该关注的 3 件事、等批准的标准做法）私信给提问人（群负责人和管理员才有）", {}),
    _fn("mentor", "安排带教：让某人跟着某人学某类问题（需要群负责人）", {
        "mentor": {"type": "string", "description": "带的人"}, "mentee": {"type": "string", "description": "学的人"},
        "topic": {"type": "string", "description": "学什么，比如 540T"}}, ["mentor", "mentee", "topic"]),
    _fn("daily_report", "生成本群现在的日报", {}),
    _fn("agent_duties", "岗位助手的分工和今天的情况：每个助手管哪些巡检（规矩、复发、关键人、交付风险、库存监控、安全），"
        "整理了多少知识（标准做法、经验），今天在本群跟进和巡检发现了什么（就是它每天小结会说的话）", {
        "agent": {"type": "string", "description": "助手名字，比如「质量助手」；不填列出全部"}}),
    _fn("stats", "统计本群最近几天的工单：新建、结案、平均处理用时、超时率、反复出现的问题", {
        "days": {"type": "integer", "description": "统计最近几天，默认 7"}}),
    _fn("whoami", "查提问人的飞书 open_id、本群 chat_id 和权限（配置管理员、接告警时要用）", {}),
    _fn("roles", "查角色：本群谁是负责人、验收人、班长、质量等；或者某人担任什么角色", {
        "person": {"type": "string", "description": "人名：看这个人担任什么；不填就列出本群全部角色"}}),
    _fn("set_role", "设置或去掉某人在群里的角色（不是工单的负责人，换工单负责人用 transfer_ticket），比如「王强是本群的质量」「超时找张三」（负责人）「验收人 @李四」「去掉李明的验收人」"
        "「何振华是全厂的主管」。负责人：超时找他们、能改群设置；验收人：提出人之外能验收的人；主管、厂长也有管理权限",
        {"person": PERSON,
         "role": {"type": "string", "description": "角色名。内置：" + "、".join(roles.BUILTIN) + "；也可以自定义"},
         "remove": {"type": "boolean", "description": "true 表示去掉这个角色"},
         "scope": {"type": "string", "enum": ["chat", "global"], "description": "chat 本群（默认）；global 全厂所有群通用（只有全局管理员能设）"}},
        ["person", "role"]),
    _fn("update_chat_settings", "改本群设置（需要群主、群负责人或管理员）。负责人、验收人这些用 set_role 设", {
        "role": {"type": "string", "description": "这个群是做什么的，比如「冲压车间夜班协同群」"},
        "chat_name": {"type": "string", "description": "群名，只对企业微信群有效（企业微信的机器人读不到群名），"
                                                       "比如「本群叫冲压二班」→ 冲压二班；还没起过名字的群谁都能起"},
        "report_time": {"type": "string", "description": "日报时间 HH:MM，off 表示不发"},
        "agent_brief": {"type": "string", "description": "岗位助手每天一句话小结的时间 HH:MM；off 表示本群不发；空串恢复默认"},
        "auto_extract": {"type": "boolean", "description": "是否从群聊里自动识别工单"},
        "shifts": {"type": "array", "items": {"type": "string"}, "description": "交班时间 HH:MM 列表，比如 [\"08:00\", \"20:00\"]；空数组表示不倒班"},
        "extract_level": {"type": "string", "enum": ["strict", "normal", "loose"],
                          "description": "自动建单的松紧：strict 少打扰（只建明确要处理的），loose 多记"},
        "knowledge_scope": {"type": "string", "enum": ["shared", "private"],
                            "description": "经验库范围：shared 和其他共享群互通；private 只用本群自己的经验"},
        "war_room": {"type": "string", "enum": ["off", "high", "all"],
                     "description": "自动拉抢修群：off 不自动拉；high（默认）高优先级的设备单和停线单；all 设备单和停线单不论级别"},
        "consult": {"type": "string", "enum": ["off", "high", "all"],
                    "description": "跨领域自动会商：off 不自动（@我 「#12 会商」照样可以）；high（默认）高优先级的单牵涉两个以上岗位时自动会商；all 不论级别"},
        "auto_dispatch": {"type": "string", "enum": ["off", "high", "all"],
                          "description": "设备告警自动派单（告警接口、监控、其他机器人发的告警）：off 不自动派，出待确认卡；"
                                         "high（默认）高优先级的直接派给本群设备；all 不论级别都直接派"},
        "meetings": {"type": "array", "items": {"type": "string"},
                     "description": "会议标题关键字的完整名单，比如 [\"班前会\"]：会开完妙记标题命中的，自动把会上的待办整理进本群；空数组表示不自动整理"},
        "signoff_rules": {"type": "array", "description": "会签规则的完整名单（改之前先看现在的设置，在它的基础上加减；空数组表示不会签）。"
                          "命中的单处理完后不走普通验收，由 roles 里的角色逐个签字，全部签完才结案，任一人不同意退回处理中。"
                          "例：「质量类高优先级的单要质量和班长会签」→ [{\"category\": \"质量\", \"priority\": \"高\", \"roles\": [\"质量\", \"班长\"]}]",
                          "items": {"type": "object", "properties": {
                              "category": {"type": "string", "description": "工单类别：质量、设备、物料、安全、工艺、其他；不填表示不限"},
                              "priority": {"type": "string", "enum": ["高", "中", "低"], "description": "不填表示不限"},
                              "roles": {"type": "array", "items": {"type": "string"},
                                        "description": "要签字的角色，比如 质量、班长；「提出人」表示这张单的提出人"}},
                              "required": ["roles"]}},
        "approval_chains": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "string"}},
                            "description": "审批链的完整名单（改之前先看现在的设置，在它的基础上加减）：类型 -> 逐级审批的角色，"
                                           "例 {\"报废\": [\"质量\", \"主管\"], \"延期\": [\"负责人\"]}。"
                                           "「延期」指工单截止往后推太多时要谁批；去掉某个类型就不写它，空对象表示都由群负责人批、延期不用批"}}),
    _fn("request_approval", "发起审批：报废、停线、放行、采购等要上级批准的事（「申请报废这 20 件」「这批要放行，请质量批」）。"
        "按本群审批链逐级发审批卡、@ 每一级的人。延期不用这个：用 update_ticket 改截止，往后推太多会自动转延期审批", {
        "kind": {"type": "string", "description": "审批类型：报废、停线、放行、采购，或本群审批链里的其他类型；都不是填「其他」"},
        "title": {"type": "string", "description": "一句话写清要批什么，保留对象和数量，如「报废冲压 B 线左门内板 20 件」"},
        "detail": {"type": "string", "description": "原因和已知情况"},
        "id": {"type": "integer", "description": "相关工单号，没有就不填"}}, ["kind", "title"]),
    _fn("decide_approval", "处理一条审批：同意、驳回（当前这一级的审批人才行），或撤回（发起人或群负责人）", {
        "id": {"type": "string", "description": "审批编号，如 A-3；没说而本群只有一条在等提问人审批的可以不填"},
        "action": {"type": "string", "enum": ["approve", "reject", "withdraw"]},
        "comment": {"type": "string", "description": "审批意见或驳回、撤回的理由"}}, ["action"]),
    _fn("list_approvals", "查审批", {
        "scope": {"type": "string", "enum": ["this_chat", "waiting_me", "mine"],
                  "description": "this_chat 本群的；waiting_me 等提问人审批的；mine 提问人发起的"},
        "status": {"type": "string", "enum": ["pending", "all"], "description": "pending 审批中（默认）"}}),
    _fn("set_delegation", "设代理：请假、出差期间把一个人的事临时交给代理人（「我明天到周五请假，单子交给李明」「孙浩下周出差，"
        "本群的事李明代一下」）。代理期内新派给他的单照常派、同时 @ 代理人；他的提醒、验收、会签、审批改找代理人，代理人能替他点；"
        "到期自动交回。不换负责人。本人或群负责人能设", {
        "person": {"type": "string", "description": "请假的人；说「我」就填「我」，不说就是提问人"},
        "to": {"type": "string", "description": "代理人的名字"},
        "start": {"type": "string", "description": "开始：YYYY-MM-DD HH:MM，或只写 YYYY-MM-DD 表示那天 0 点；不填就是现在"},
        "end": {"type": "string", "description": "结束：YYYY-MM-DD HH:MM，或只写 YYYY-MM-DD 表示那天结束（到那天 24 点）。"
                                                "「明天到周五」的结束填周五的日期；原话没说到哪天就先问，别自己定"},
        "scope": {"type": "string", "enum": ["all", "chat"],
                  "description": "all 所有群的事（本人请假默认这个）；chat 只管本群（群负责人给别人设时只能这个）"},
        "reason": {"type": "string", "description": "请假、出差、培训等，没说就空"}}, ["to", "end"]),
    _fn("cancel_delegation", "取消代理（「我提前回来了」「取消孙浩的代理」）。本人、设的人或群负责人能取消", {
        "person": {"type": "string", "description": "请假的人；说「我」就填「我」，不说就是提问人"}}),
    _fn("list_delegations", "查代理：谁在请假、谁替谁跟（本群的，或提问人自己相关的）", {
        "scope": {"type": "string", "enum": ["this_chat", "mine"],
                  "description": "this_chat 本群相关的（默认）；mine 提问人请假的或在替别人代理的"}}),
    _fn("open_bitable", "开通或打开汇总所有工单、经验、标准做法和规矩的多维表，并给提问人开权限（只有全局管理员能用）", {}),
    _fn("link_account", "把提问人在飞书、钉钉、企业微信上的账号打通，算同一个人（「绑定账号」「我钉钉上也是我」「绑定 123456」）。"
        "不带码：给提问人私信一个 6 位绑定码，10 分钟内到另一个平台对 Collie 说「绑定 码」；带码：把这个账号和拿码的账号归为同一个人。"
        "只能绑提问人自己的账号；绑错了找全局管理员在看板人员页拆开", {
            "code": {"type": "string", "description": "在另一个平台拿到的 6 位绑定码；还没有码就不填"}}),
]


def _leave_time(text: str | None, end: bool = False) -> int | None:
    """代理的起止时间：只写日期的，开始是那天 0 点，结束是那天 24 点（第二天 0 点）。"""
    text = str(text or "").strip()
    if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", text):
        day = tu.parse(text)  # 只给日期时 tu.parse 是当天 18:00
        if not day:
            return None
        start = tu.day_start(day)
        return start + 86400 if end else start
    return tu.parse(text)


class Ctx:
    def __init__(self, chat_id: str, chat_type: str, asker: str, mentions: dict[str, str]):
        self.chat_id = chat_id
        self.chat_type = chat_type
        self.asker = asker
        self.mentions = mentions  # 名字 -> open_id（这条消息里 @ 到的人，不含机器人）
        self.text = ""  # 提问原话：改单时写进「工单更新」卡片的更新依据
        self.message_id = ""  # 提问那条消息：审批卡回在它下面
        self.agent = ""  # 答这个问题的岗位助手（空是 Collie）：查经验时它整理的排在前面、标「本领域」
        self.visible: list[str] | None = []  # 能看哪些群的工单；None 表示全部（全局管理员）
        self.external = False  # 在外部群（有企业外的人）里问的

    async def load(self) -> "Ctx":
        if self.chat_type != "p2p":
            chat = await db.fetchone("SELECT external FROM chats WHERE chat_id=?", (self.chat_id,))
            self.external = bool((chat or {}).get("external"))
        if self.external:
            # 回答发在企业外的人面前：只看本群的单（含同步到本群的），全局管理员、自己负责的别的群的单也一样
            self.visible = [self.chat_id]
            return self
        v = await people.visible_chats(self.asker)
        self.visible = None if v is None else list({*v, self.chat_id})
        return self

    def sees(self, chat_id: str) -> bool:
        return self.visible is None or chat_id in self.visible

    async def sees_ticket(self, t: dict) -> bool:
        if self.sees(t["chat_id"]):
            return True
        # 派给他、他协办、他提的单：哪怕在别的平台的群里（他不在那个群），也能私聊查、私聊操作（外部群里不行）
        if not self.external and identity.among(self.asker, [t.get("assignee_open_id") or "", t.get("reporter_open_id") or "",
                                       *tickets.collaborators_of(t)]):
            return True
        return any(self.sees(r["chat_id"]) for r in await links.linked(t["id"]))

    def scope_sql(self, col: str = "chat_id", own: bool = False) -> tuple[str, list]:
        """限定在他能看的群；own=True（查工单表时）再加上派给他、他协办、他提的单（可能在别的平台的群里）。"""
        if self.visible is None:
            return "", []
        sql, params = f"{col} IN ({','.join('?' * len(self.visible))})", list(self.visible)
        if own and not self.external:
            ids = identity.aliases(self.asker)
            marks = ",".join("?" * len(ids))
            sql += (f" OR assignee_open_id IN ({marks}) OR reporter_open_id IN ({marks}) OR "
                    + " OR ".join(["collaborators LIKE ?"] * len(ids)))
            params += [*ids, *ids, *(f'%"{x}"%' for x in ids)]
        return f" AND ({sql})", params

    async def knowledge_chats(self) -> list[str] | None:
        if self.chat_type != "p2p":
            return await people.knowledge_chats(self.chat_id)
        if self.visible is None:
            return None
        allowed: set[str] = set()
        for c in self.visible:
            allowed.update(await people.knowledge_chats(c))
        return list(allowed)


def _past_due(due: int | None) -> str:
    """截止时间已经过了（「今天下班前」说的时候已经下班了）：不填，让模型问清楚，返回给模型的说明。"""
    if due and due < tu.now() - 300:
        return (f"截止 {tu.fmt_model(due)} 已经过了（现在 {tu.fmt_model(tu.now())}），没填截止；"
                f"回复里问提问人要改到什么时候，别自己定")
    return ""


async def resolve_person(ctx: Ctx, name: str | None) -> str | None:
    if not name:
        return None
    name = name.strip().lstrip("@")
    if name in ("我", "我自己", "本人"):
        return ctx.asker
    if name in ctx.mentions:
        return ctx.mentions[name]
    raw = name.startswith(("ou_", "ding:", "wecom:"))  # 模型直接给了账号编号（工具结果里见过的）
    rows = await db.fetchall("SELECT open_id, name FROM members WHERE chat_id=?", (ctx.chat_id,))
    if raw and any(r["open_id"] == name for r in rows):
        return name
    exact = [] if raw else [r for r in rows if r["name"] == name]
    if len(exact) >= 1:
        return exact[0]["open_id"]
    part = [] if raw else [r for r in rows if name in (r["name"] or "")]
    if len(part) == 1:
        return part[0]["open_id"]
    # 本群（私聊）找不到就到所有群里找同名的人，只有一个才算：派给不在本群的人时，改派会把他拉进群。
    # 外部群里只有本企业的人（在哪个内部群里出现过）能这么找，企业外的人不能借这个打听或拉公司的人
    chat = await db.fetchone("SELECT external FROM chats WHERE chat_id=?", (ctx.chat_id,))
    if chat and chat.get("external") and not await db.fetchone(
            "SELECT 1 FROM members m JOIN chats c ON c.chat_id=m.chat_id WHERE m.open_id=? AND m.left_at=0 AND c.external=0",
            (ctx.asker,)):
        return None
    if raw:  # 不在本群的编号：只认系统里见过的账号
        return name if await db.fetchone("SELECT 1 FROM members WHERE open_id=? LIMIT 1", (name,)) else None
    rows = await db.fetchall("SELECT DISTINCT open_id FROM members WHERE name=?", (name,))
    found = list(identity.group(r["open_id"] for r in rows).values())
    if len(found) == 1:  # 同一个人在几个平台上的账号算一个，用他在本群所在平台的账号
        return identity.local_id(found[0][0], ctx.chat_id)
    return None


async def _people_list(ctx: Ctx, names) -> tuple[list[str], list[str]]:
    """一组人名换成 open_id，返回（找到的, 没找到的名字）。"""
    if isinstance(names, str):
        names = [x for x in re.split(r"[、，,\s]+", names) if x]
    found, unknown = [], []
    for n in names or []:
        oid = await resolve_person(ctx, str(n))
        if oid:
            found.append(oid)
        else:
            unknown.append(str(n))
    return found, unknown


async def _pick_ticket(ctx: Ctx, args: dict) -> tuple[dict | None, str]:
    """工具参数里的工单：没说单号而本群只有一张没结束的单就是它。返回（工单, 错误说明）。"""
    if ctx.chat_type == "p2p" and not args.get("id"):
        return None, "私聊里要说清是哪张单（工单号）"
    tid = int(args.get("id") or 0)
    if not tid:
        rows = await db.fetchall("SELECT id FROM tickets WHERE chat_id=? AND status IN ('draft','open','resolved')",
                                 (ctx.chat_id,))
        if len(rows) != 1:
            return None, "本群有不止一张没结束的单（或者没有），请说工单号"
        tid = rows[0]["id"]
    t = await tickets.get(tid)
    if not t or not await ctx.sees_ticket(t):
        return None, "没有这张单，或者它不在你所在的群里"
    return t, ""


async def _brief(t: dict) -> dict:
    owner = await people.name_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else "未定"
    stand_in = await delegations.delegate_of(t["assignee_open_id"], t["chat_id"]) if t["assignee_open_id"] else ""
    if stand_in and t["status"] in tickets.ACTIVE:
        owner += f"（请假，{await people.name_of(stand_in, t['chat_id'])}代理）"
    return {"id": t["id"], "状态": signoff.model_hint(t) or STATUS[t["status"]][0], "标题": t["title"],
            "负责人": owner, "跟进的助手": agents.name_of(t.get("agent") or "") or get_settings().bot_name,
            "协办": [await people.name_of(x, t["chat_id"]) for x in tickets.collaborators_of(t)],
            "截止": tu.fmt_model(t.get("due_at")),
            "超时": bool(t.get("due_at") and t["status"] == "open" and t["due_at"] < tu.now()),
            "群": (await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (t["chat_id"],)) or {}).get("name", "")}


async def run_tool(ctx: Ctx, name: str, args: dict) -> dict:
    if name == "list_tickets":
        status = args.get("status") or "active"
        cond = {"active": "status IN ('draft','open','resolved')", "closed": "status='closed'",
                "all": "status!='dropped'", "overdue": "status='open' AND due_at>0 AND due_at<?"
                }.get(status, "status IN ('draft','open','resolved')")
        scope = args.get("scope") or "this_chat"  # mine / person 包括协办的单
        params: list = [tu.now()] if status == "overdue" else []
        if scope == "this_chat":  # 本群的，加上从别的群同步过来的
            cond += " AND (chat_id=? OR id IN (SELECT ticket_id FROM ticket_links WHERE chat_id=?))"
            params += [ctx.chat_id, ctx.chat_id]
        elif scope in ("mine", "person"):
            oid = ctx.asker if scope == "mine" else await resolve_person(ctx, args.get("person"))
            if not oid:
                return {"error": f"没找到「{args.get('person')}」这个人"}
            ids = identity.aliases(oid)  # 按人：他在各个平台上的账号负责、协办的单
            cond += (f" AND (assignee_open_id IN ({','.join('?' * len(ids))}) OR "
                     + " OR ".join(["collaborators LIKE ?"] * len(ids)) + ")")
            params += [*ids, *(f'%"{x}"%' for x in ids)]
        if scope != "this_chat" and (scope != "mine" or ctx.external):  # 自己的单不受群范围限制（可能在别的平台的群里，他不在那个群）；外部群里也受
            extra, extra_params = ctx.scope_sql(own=True)
            cond += extra
            params += extra_params
        limit = max(1, min(int(args.get("limit") or 20), 50))
        # 超时的按超时最久的在前，其余按新到旧
        order = "due_at" if status == "overdue" else "id DESC"
        rows = await db.fetchall(f"SELECT * FROM tickets WHERE {cond} ORDER BY {order} LIMIT {limit}", params)
        return {"tickets": [await _brief(t) for t in rows]}

    if name in ("get_ticket", "update_ticket", "resolve_ticket", "drop_ticket", "accept_ticket", "reject_ticket"):
        t = await tickets.get(int(args.get("id") or 0))
        if not t or not await ctx.sees_ticket(t):
            return {"error": "没有这张单，或者它不在你所在的群里"}

    if name == "get_ticket":
        evs = await db.fetchall("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (t["id"],))
        history = []
        for e in evs:
            who = await tickets.actor_name(e["actor"], t["chat_id"])
            history.append(f"{tu.fmt_model(e['created_at'])} {who} {e['kind']} {e['detail'][:200]}")
        d = await _brief(t)
        d.update({"描述": t["detail"], "设备": t["equipment"], "件号": t["part"], "工序": t["process"],
                  "提出人": await people.name_of(t["reporter_open_id"], t["chat_id"]) if t["reporter_open_id"] else "",
                  "处理结果": t["result"], "原因": t["cause"], "进展": json.loads(t["notes"] or "[]"),
                  "以前类似的": t["similar"], "记录": history[-30:]})
        if (cs := await consult.brief(t["id"])):
            d["会商"] = cs
        return d

    if name == "create_ticket":
        if ctx.chat_type == "p2p":
            return {"error": "私聊里不能建单：卡片、提醒都要发在群里。请到对应的群里 @我 建单"}
        assignee = await resolve_person(ctx, args.get("assignee")) or ""
        collabs, unknown = await _people_list(ctx, args.get("collaborators"))
        due = tu.parse(args.get("due"))
        late = _past_due(due)
        t = await tickets.create(
            ctx.chat_id, title=str(args.get("title") or "")[:40], detail=str(args.get("detail") or ""),
            priority=str(args.get("priority") or "中"), equipment=str(args.get("equipment") or ""),
            part=str(args.get("part") or ""), process=str(args.get("process") or ""), assignee=assignee,
            reporter=ctx.asker, due_at=None if late else due, status="open", source="ask", actor=ctx.asker,
            collaborators=collabs)
        missing = [x for x, v in (("负责人", assignee), ("截止时间", t.get("due_at"))) if not v]
        return {"ok": True, "id": t["id"], "缺": missing,
                "说明": "卡片已经发到群里" + (f"；{t['pulled']}" if t.get("pulled") else "")
                + ("" if not args.get("assignee") or assignee else f"；没找到「{args['assignee']}」")
                + (f"；没找到协办人「{'、'.join(unknown)}」" if unknown else "") + (f"；{late}" if late else "")}

    if name in ("collaborators", "transfer_ticket"):
        t, err = await _pick_ticket(ctx, args)
        if err:
            return {"error": err}
        tid = t["id"]

    if name == "transfer_ticket":
        if t["status"] not in tickets.ACTIVE:
            return {"error": f"#{tid} 已经是「{STATUS[t['status']][0]}」，不能转了"}
        oid = await resolve_person(ctx, args.get("to"))
        if not oid:
            return {"error": f"没找到「{args.get('to')}」"}
        old = t.get("assignee_open_id") or ""
        if oid == old:
            return {"error": f"#{tid} 本来就是 {await people.name_of(oid, t['chat_id'])} 负责"}
        quote = f"{await people.name_of(ctx.asker, ctx.chat_id)}：{ctx.text[:120]}" if ctx.text else ""
        eid = await tickets.update(tid, {"assignee_open_id": oid}, ctx.asker, notify=True, quote=quote)
        if not eid:
            return {"error": "没改成，单子可能刚结束"}
        out = {"ok": True, "工单": tid, "新负责人": await people.name_of(oid, t["chat_id"])}
        if t["status"] == "draft":
            out["说明"] = "单子还在待确认，确认建单时会通知新负责人"
        elif transfer.wants(t, old, oid):
            out["说明"] = "工单更新卡片已发；交接摘要正在写，写好会在工单下 @ 新负责人，回复里不用再复述摘要"
        else:
            out["说明"] = "工单更新卡片已发，已 @ 新负责人"
        if args.get("keep_old") and old:
            ok, msg = await tickets.set_collaborators(tid, [old], [], ctx.asker, quote=quote, notify=False)
            out["原负责人"] = msg
        return out

    if name == "collaborators":
        add, unknown = await _people_list(ctx, args.get("add"))
        remove, unknown2 = await _people_list(ctx, args.get("remove"))
        unknown += unknown2
        if not add and not remove:
            return {"error": f"没找到「{'、'.join(unknown)}」" if unknown else "没说要加或去掉谁"}
        quote = f"{await people.name_of(ctx.asker, ctx.chat_id)}：{ctx.text[:120]}" if ctx.text else ""
        ok, msg = await tickets.set_collaborators(tid, add, remove, ctx.asker, quote=quote)
        out = {"ok": ok, "工单": tid, "说明": msg}
        if unknown:
            out["没找到"] = unknown
        return out

    if name == "update_ticket":
        tid = int(args["id"])
        t = await tickets.get(tid)
        if not t:
            return {"error": "没有这张单"}
        changes: dict = {}
        if args.get("assignee"):
            oid = await resolve_person(ctx, args["assignee"])
            if not oid:
                return {"error": f"没找到「{args['assignee']}」"}
            changes["assignee_open_id"] = oid
        late = ""
        if args.get("due"):
            due = tu.parse(args["due"])
            if not due:
                return {"error": "时间格式不对，要 YYYY-MM-DD HH:MM"}
            late = _past_due(due)
            if not late:
                changes["due_at"] = due
        if args.get("priority"):
            changes["priority"] = args["priority"]
        if args.get("category"):
            if args["category"] not in tickets.CATEGORIES:
                return {"error": "类别只能是：" + "、".join(tickets.CATEGORIES)}
            changes["category"] = args["category"]
        want = str(args.get("agent") or "").strip()
        agent_key = None  # None 表示没点名
        if want:
            if want.lower() in ("collie", get_settings().bot_name.lower()):
                agent_key = ""
            else:
                hit = [a for a in agents.enabled() if a["name"] == want or want in a["name"] or a["name"] in want]
                if len(hit) != 1:
                    return {"error": f"没有在用的「{want}」，现在的岗位助手：" + "、".join(a["name"] for a in agents.enabled())}
                agent_key = hit[0]["key"]
        quote = f"{await people.name_of(ctx.asker, ctx.chat_id)}：{ctx.text[:120]}" if ctx.text else ""
        held = ""
        if changes.get("due_at"):  # 截止往后推太多：转延期审批，批准后才改
            held = await approvals.gate_due(t, changes["due_at"], ctx.asker, quote=quote,
                                            message_id=ctx.message_id, post_chat=ctx.chat_id)
            if held:
                changes.pop("due_at")
        eid = await tickets.update(tid, changes, ctx.asker, notify=True, quote=quote, gate=False) if changes else None
        moved = ""
        if agent_key is not None:  # 点名在改类别之后：点名的为准
            ok, moved = await tickets.set_agent(tid, agent_key, ctx.asker)
            if not ok:
                return {"error": moved}
        if args.get("note"):
            await tickets.add_note(tid, str(args["note"]), ctx.asker)
        out = {"ok": True, "改动": bool(eid) or bool(args.get("note")) or bool(held) or bool(moved)}
        now_agent = agents.name_of((await tickets.get(tid) or {}).get("agent") or "")
        if (eid and "category" in changes) or moved:
            out["跟进的助手"] = now_agent or get_settings().bot_name
        if late or held or moved:
            out["说明"] = "；".join(x for x in (late, held, moved) if x)
        return out

    if name == "resolve_ticket":
        ok, msg = await tickets.resolve(int(args["id"]), ctx.asker, str(args.get("result") or ""),
                                        str(args.get("cause") or ""))
        return {"ok": ok, "说明": msg}

    if name == "accept_ticket":
        ok, msg = await tickets.accept(int(args["id"]), ctx.asker, str(args.get("comment") or ""))
        return {"ok": ok, "说明": msg}

    if name == "reject_ticket":
        ok, msg = await tickets.reject(int(args["id"]), ctx.asker, str(args.get("reason") or ""))
        return {"ok": ok, "说明": msg}

    if name == "drop_ticket":
        ok, msg = await tickets.drop(int(args["id"]), ctx.asker, str(args.get("reason") or ""))
        return {"ok": ok, "说明": msg}

    if name == "search_experience":
        q = str(args.get("query") or "")
        kc = await ctx.knowledge_chats()
        rows = await knowledge.search(q, 6, kc)
        stds = await learning.search_standards(q, kc, 3)
        if ctx.agent:  # 答题的助手自己整理的排在前面
            rows.sort(key=lambda e: e.get("agent") != ctx.agent)
            stds.sort(key=lambda x: x.get("agent") != ctx.agent)
        e_stats = await learning.use_stats("experience", [e["id"] for e in rows])
        s_stats = await learning.use_stats("standard", [x["id"] for x in stds])
        bot = get_settings().bot_name

        def by(x: dict) -> dict:  # 知识署名：谁整理的；是答题助手自己整理的标「本领域」
            return {"整理": agents.name_of(x.get("agent") or "") or bot,
                    **({"本领域": True} if ctx.agent and x.get("agent") == ctx.agent else {})}

        return {
            "标准做法（已批准，优先参考）": [{"编号": f"S-{x['id']}", "版本": x["version"], "标题": x["title"], "适用": x["applies"],
                                       "步骤": json.loads(x["steps"] or "[]"), "确认": json.loads(x["checks"] or "[]"),
                                       "注意": json.loads(x["cautions"] or "[]"), "采用情况": s_stats.get(x["id"], {}),
                                       **by(x)} for x in stds],
            "经验": [{"编号": f"E-{e['id']}", "来源工单": e["ticket_id"], "问题": e["title"], "现象": e["symptom"],
                      "原因": e["cause"], "处理": e["action"], "设备": e["equipment"], "件号": e["part"],
                      "用时": tu.duration(e.get("duration_seconds")), "日期": tu.fmt_model(e["created_at"])[:10],
                      "采用情况": e_stats.get(e["id"], {}), **by(e)} for e in rows],
            "文档里的相关段落（引用时说明出自哪篇）": [{"文档": d["title"], "段落": d["text"][:500]}
                                             for d in await docs.search(q, kc, 4)]}

    if name == "profile":
        prof = await entities.profile(str(args.get("kind") or "设备"), str(args.get("name") or ""), await ctx.knowledge_chats())
        return prof or {"error": "没有找到"}

    if name == "same_thing":
        if ctx.chat_type == "p2p" or not await people.is_manager(ctx.chat_id, ctx.asker):
            return {"error": "群主、群负责人或管理员才能合并写法"}
        if ctx.external and not people.is_admin(ctx.asker):  # 合并会改所有群的记录，外部群的群主可能是企业外的人
            return {"error": "外部群里只有全局管理员能合并写法"}
        ok, msg = await entities.merge(str(args["kind"]), str(args["name"]), str(args["alias"]))
        return {"ok": ok, "说明": msg}

    if name == "ask_data":
        out = await datasources.ask(str(args.get("question") or ""), ctx.chat_id, ctx.asker)
        return out

    if name == "checkup":
        ok = await digest.send_manager_digest(ctx.asker)
        return {"ok": ok, "说明": "已经私信给你了，回复里简单说一句就好" if ok else "你不是任何群的负责人，或者私信发不出去"}

    if name == "onboarding":
        if ctx.chat_type == "p2p":
            return {"error": "要在群里问，我才知道是哪个群"}
        await channels.send_card(ctx.chat_id, await onboarding.card_for(ctx.chat_id, await people.name_of(ctx.asker, ctx.chat_id)))
        return {"ok": True, "说明": "入门卡片已经发到群里了，回复里不用重复内容，简单说一句就好"}

    if name == "mentor":
        if ctx.chat_type == "p2p":
            return {"error": "带教要在对应的群里安排"}
        mentor = await resolve_person(ctx, args.get("mentor"))
        mentee = await resolve_person(ctx, args.get("mentee"))
        if not (mentor and mentee):
            return {"error": "没找到这两个人"}
        ok, msg = await mentoring.add(ctx.chat_id, mentor, mentee, str(args.get("topic") or ""), ctx.asker)
        return {"ok": ok, "说明": msg}

    if name == "rules":
        q = str(args.get("query") or "").strip()
        rows = await decisions.search(q, await ctx.knowledge_chats()) if q else await decisions.active_in_chat(ctx.chat_id)
        return {"规矩": [await decisions.line(d) for d in rows] or ["没有找到"]}

    if name == "add_rule":
        if ctx.chat_type == "p2p":
            return {"error": "规矩要记在对应的群里"}
        dup = await decisions.duplicate_of(ctx.chat_id, str(args.get("content") or ""))
        if dup:
            return {"ok": False, "说明": f"已经记过了：D-{dup['id']} {dup['content']}"}
        replaces = decisions.parse_id(args.get("replaces"))
        if replaces:  # 替换别人定的规矩，和撤销一样要有权限
            old = await decisions.get(replaces)
            if not old or old["chat_id"] != ctx.chat_id or old["status"] != "active":
                return {"error": f"本群没有在用的规矩 D-{replaces}"}
            if not await decisions.can_change(old, ctx.asker):
                return {"error": f"D-{replaces} 不是你定的，要定这条规矩的人、群负责人或管理员来改"}
        d = await decisions.record(ctx.chat_id, str(args.get("content") or ""), ctx.asker, str(args.get("equipment") or ""),
                                   str(args.get("part") or ""), "", [], replaces)
        return {"ok": bool(d), "编号": f"D-{d['id']}" if d else "", "说明": "卡片已发到群里" if d else "这条已经记过了"}

    if name == "end_rule":
        ok, msg = await decisions.end(decisions.parse_id(args.get("id")) or 0, ctx.asker, "stopped")
        return {"ok": ok, "说明": msg}

    if name == "experts":
        kc = await ctx.knowledge_chats()
        if args.get("person"):
            oid = await resolve_person(ctx, args["person"])
            if not oid:
                return {"error": f"没找到「{args['person']}」"}
            prof = await expertise.profile(oid, kc)
            prof["用时中位"] = tu.duration(prof.pop("median_seconds"))
            return {"人": await people.name_of(oid, ctx.chat_id), **prof}
        found = await expertise.find(str(args.get("topic") or ""), kc)
        return {"处理过的人": [{"人": await people.name_of(p["open_id"], ctx.chat_id), "次数": p["count"],
                               "例子": p["examples"]} for p in found[:5]] or ["没找到处理过的人"]}

    if name == "link_ticket":
        target = await db.fetchone("SELECT chat_id FROM chats WHERE name=?", (str(args.get("chat") or ""),))
        if not target:
            rows = await db.fetchall("SELECT chat_id, name FROM chats WHERE name LIKE ?", (f"%{args.get('chat') or ''}%",))
            target = rows[0] if len(rows) == 1 else None
        if not target:
            return {"error": f"没找到群「{args.get('chat')}」，要写群名"}
        t = await tickets.get(int(args.get("id") or 0))
        if not t or not ctx.sees(t["chat_id"]):
            return {"error": "没有这张单，或者它不在你所在的群里"}
        ok, msg = await links.link(t["id"], target["chat_id"], str(args.get("reason") or ""), ctx.asker)
        return {"ok": ok, "说明": msg}

    if name == "war_room":
        if ctx.chat_type == "p2p":
            return {"error": "要在工单所在的群里说"}
        tid = int(args.get("id") or 0)
        if not tid:
            rows = await db.fetchall("SELECT id FROM tickets WHERE chat_id=? AND status='open' ORDER BY id DESC",
                                     (ctx.chat_id,))
            if len(rows) != 1:
                return {"error": "要说是哪张单，比如「#12 拉个抢修群」" if rows else "本群没有处理中的单"}
            tid = rows[0]["id"]
        t = await tickets.get(tid)
        if not t or not await ctx.sees_ticket(t):
            return {"error": "没有这张单，或者它不在你所在的群里"}
        ok, msg = await warroom.open_for(tid, ctx.asker, f"{await people.name_of(ctx.asker, ctx.chat_id)} 要求拉群",
                                         tell_origin=False)
        return {"ok": ok, "说明": msg + ("。新群里已经发了说明和工单卡片，回复里简单说一句就好，拉了谁照这里写的说，别添人"
                                       if ok else "")}

    if name == "consult_ticket":
        t, err = await _pick_ticket(ctx, args)
        if not t:
            return {"error": err}
        if t["status"] not in tickets.ACTIVE:
            return {"error": f"#{t['id']} 已经是「{status_label(t)}」了，不用再会商"}
        if not agents.enabled():
            return {"error": "岗位助手都停用了，没法会商"}
        keys, unknown = consult.participants(t, [str(x) for x in args.get("agents") or []],
                                             await consult.watch_agents(t))
        if len(keys) < 2:
            names = "、".join(a["name"] for a in agents.enabled())
            only = agents.name_of(keys[0]) if keys else ""
            return {"error": (f"#{t['id']} 只沾{only}的领域" if only else f"#{t['id']} 和哪个助手都不沾边")
                    + f"。要会商请点名拉哪几个助手（在用的有：{names}），比如「#{t['id']} 让质量助手和设备助手会商」"
                    + (f"；不认识「{'、'.join(unknown)}」" if unknown else "")}
        ok, msg, _ = await consult.start(t, keys, ctx.asker, "ask", str(args.get("focus") or "").strip())
        if not ok:
            return {"error": msg}
        return {"ok": True, "说明": f"已发起会商：{msg}。各助手分析完，Collie 会在工单卡片下面发会商卡片（一般一分钟内），"
                                   "负责人在卡片上定做法。回复里简单说一句就好，不要自己先分析"
                                   + (f"；不认识「{'、'.join(unknown)}」，没拉进来" if unknown else "")}

    if name == "decide_consult":
        t, err = await _pick_ticket(ctx, args)
        if not t:
            return {"error": err}
        c = await consult.latest_open(t["id"])
        if not c:
            last = await consult.brief(t["id"])
            return {"error": f"#{t['id']} 没有等拍板的会商" + (f"（最近一次：{last['状态']}）" if last else "")}
        opt = int(args.get("option") or 0)
        ok, msg = await consult.decide(c["id"], ctx.asker, opt - 1 if opt > 0 else -1, str(args.get("conclusion") or ""))
        if not ok:
            return {"error": msg}
        return {"ok": True, "说明": msg + "。卡片已改成「已定」，负责人和协办人已经 @ 过，回复里简单确认一句"}

    if name == "handover":
        if ctx.chat_type == "p2p":
            return {"error": "交接班摘要要在群里看"}
        chat = await people.ensure_chat(ctx.chat_id)
        shifts = people.settings_of(chat).get("shifts") or []
        b = handover.boundaries(shifts, tu.now()) if shifts else None
        since = b[0] if b else tu.day_start()
        text, has = await handover.build(ctx.chat_id, since, tu.now())
        return {"交接班摘要": re.sub(r"<[^>]+>", "", text) if has else "这一班还没有可交接的内容"}

    if name == "agent_duties":
        want = str(args.get("agent") or "").strip()
        rows = [a for a in agents.enabled() if not want or want in a["name"] or a["name"] in want]
        if not rows:
            return {"说明": f"没有在用的「{want}」" if want else "岗位助手都停用了，巡检和小结都没有在跑"}
        chat = await people.ensure_chat(ctx.chat_id) if ctx.chat_type != "p2p" else None
        out = []
        kc = await ctx.knowledge_chats()
        for a in rows:
            item = {"助手": a["name"], "巡检": "、".join(agents.duty_names(a)) or "没有分巡检"}
            d = await knowledge.domain(a["key"], kc, 3)
            item["整理的知识"] = (f"在用的标准做法 {d['standard_count']} 份"
                             + (f"（{'、'.join('S-' + str(x['id']) for x in d['standards'])}"
                                f"{'等' if d['standard_count'] > len(d['standards']) else ''}）" if d["standards"] else "")
                             + (f"，草稿 {d['drafts']} 份等批准" if d["drafts"] else "")
                             + f"，经验 {d['experiences']} 条")
            if chat:
                item["今天在本群"] = await patrol.brief_now(a["key"], ctx.chat_id) or "今天没什么要说的"
            out.append(item)
        when = patrol.brief_time(chat) if chat else ""
        return {"岗位助手": out, "小结时间": ("本群不发" if when == "off" else f"每天 {when}") if chat else "在群里问才有"}

    if name == "daily_report":
        text, has = await report.build(ctx.chat_id)
        return {"日报": re.sub(r"<[^>]+>", "", text) if has else "本群还没有工单"}

    if name == "update_chat_settings":
        if ctx.chat_type == "p2p":
            return {"error": "群设置要在那个群里 @我 改"}
        if "chat_name" in args:  # 企业微信群读不到群名，在群里起一个（看板、私信、跨群查询里显示）
            new = str(args.pop("chat_name") or "").strip()[:40]
            if channels.platform_of(ctx.chat_id) != "wecom":
                return {"error": "飞书、钉钉的群名在群设置里改，我会自动读到"}
            if not new:
                return {"error": "群名不能是空的"}
            row = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (ctx.chat_id,))
            unnamed = not (row or {}).get("name") or str(row["name"]).startswith("企业微信群 ")
            if not unnamed and not await people.is_manager(ctx.chat_id, ctx.asker):
                return {"error": "这个群已经有名字了，改名要群负责人或管理员"}
            await db.execute("UPDATE chats SET name=? WHERE chat_id=?", (new, ctx.chat_id))
            if not args:
                return {"ok": True, "群名": new}
        if not await people.is_manager(ctx.chat_id, ctx.asker):
            return {"error": "只有群主、群负责人或管理员能改群设置"}
        changes: dict = {}
        if "role" in args:
            changes["role"] = str(args["role"])[:300]
        if "report_time" in args:
            rt = str(args["report_time"]).strip()
            if rt != "off" and not re.fullmatch(r"\d{1,2}:\d{2}", rt):
                return {"error": "日报时间要 HH:MM 或 off"}
            changes["report_time"] = rt
        if "agent_brief" in args:
            ab = str(args["agent_brief"] or "").strip()
            if ab and ab != "off" and not re.fullmatch(r"\d{1,2}:\d{2}", ab):
                return {"error": "岗位助手小结时间要 HH:MM 或 off"}
            changes["agent_brief"] = ab
        if "auto_extract" in args:
            changes["auto_extract"] = bool(args["auto_extract"])
        if args.get("knowledge_scope") in ("shared", "private"):
            chat = await people.ensure_chat(ctx.chat_id)
            if args["knowledge_scope"] == "shared" and chat.get("external") and not people.is_admin(ctx.asker):
                return {"error": "外部群里有企业外的人，改成和内部群互通要全局管理员来改"}
            changes["knowledge_scope"] = args["knowledge_scope"]
        if args.get("extract_level") in ("strict", "normal", "loose"):
            changes["extract_level"] = args["extract_level"]
        if args.get("war_room") in warroom.MODES:
            changes["war_room"] = args["war_room"]
        if args.get("auto_dispatch") in alarms.MODES:
            changes["auto_dispatch"] = args["auto_dispatch"]
        if args.get("consult") in consult.MODES:
            changes["consult"] = args["consult"]
        if "shifts" in args:
            shifts = [str(x).strip() for x in (args["shifts"] or [])]
            ok = [re.fullmatch(r"(\d{1,2}):(\d{2})", x) for x in shifts]
            if any(not m or int(m[1]) > 23 or int(m[2]) > 59 for m in ok):  # 「24:00」要写成 00:00，和看板一样
                return {"error": "交班时间要 HH:MM（00:00–23:59，半夜十二点写 00:00）"}
            changes["shifts"] = [f"{int(m[1]):02d}:{m[2]}" for m in ok]
        if "meetings" in args:
            kws = minutes.clean_keywords(args["meetings"] or [])
            if kws is None:
                return {"error": f"会议关键字最多 {minutes.MAX_KEYWORDS} 个，每个 2–{minutes.KEYWORD_LEN} 个字"}
            changes["meetings"] = kws
        if "signoff_rules" in args:
            rules, err = signoff.clean_rules(args["signoff_rules"] or [])
            if rules is None:
                return {"error": err}
            changes["signoff_rules"] = rules
        if "approval_chains" in args:
            chains, err = approvals.clean_chains(args["approval_chains"] or {})
            if chains is None:
                return {"error": err}
            changes["approval_chains"] = chains
        s = await people.update_settings(ctx.chat_id, changes)
        out = {"ok": True, "现在的设置": s, "本群角色": await roles.describe(ctx.chat_id) or ["还没设"]}
        if "approval_chains" in args:
            out["审批链"] = approvals.describe_chains(approvals.chains_of({"settings": json.dumps(s)})) or ["没设，都由群负责人批"]
        if s.get("signoff_rules"):
            out["会签规则"] = [signoff.describe_rule(r) for r in s["signoff_rules"]]
            have = {r for line in out["本群角色"] for r in [line.split("：")[0].replace("（全厂）", "")]}
            unset = [r for rule in s["signoff_rules"] for r in rule["roles"] if r not in have and r != signoff.REPORTER]
            if unset:
                out["提醒"] = f"本群和全厂都没设 {'、'.join(dict.fromkeys(unset))}，这些角色的字由群负责人代签；要指定人用 set_role"
        return out

    if name == "request_approval":
        if ctx.chat_type == "p2p":
            return {"error": "审批要在群里发起：审批卡和 @ 都发在群里。请到对应的群里 @我"}
        kind = approvals.normalize_kind(str(args.get("kind") or "")) or approvals.OTHER
        if kind == approvals.EXTEND:
            return {"error": "延期用 update_ticket 改截止：往后推太多会自动转延期审批"}
        tid = int(args.get("id") or 0) or None
        if tid:
            t = await tickets.get(tid)
            if not t or not await ctx.sees_ticket(t):
                return {"error": "没有这张单，或者它不在你所在的群里"}
            if t["status"] not in tickets.ACTIVE:
                return {"error": f"#{tid} 已经是「{status_label(t)}」，不能再挂审批；要批的事不关联工单单独申请"}
        a, msg = await approvals.request(ctx.chat_id, kind, str(args.get("title") or ""), ctx.asker,
                                         detail=str(args.get("detail") or ""), ticket_id=tid, source="ask",
                                         message_id=ctx.message_id, post_chat=ctx.chat_id)
        if not a:
            return {"error": msg}
        return {"ok": True, "审批": await approvals.brief(a), "说明": msg + "；审批卡已经发到群里，回复里不用再列审批人"}

    if name == "decide_approval":
        aid = approvals.parse_id(args.get("id"))
        if not aid:  # 没说编号：本群只有一条在等提问人批的就是它
            mine = [a for a, _ in (await approvals.waiting_on()).get(ctx.asker, [])
                    if ctx.chat_id in (a["chat_id"], a.get("post_chat"))]
            if args.get("action") == "withdraw":
                mine = await db.fetchall("SELECT * FROM approvals WHERE requester=? AND status='pending' AND "
                                         "(chat_id=? OR post_chat=?)", (ctx.asker, ctx.chat_id, ctx.chat_id))
            if len(mine) != 1:
                return {"error": "要说清是哪条审批（编号，如 A-3）"}
            aid = mine[0]["id"]
        a = await approvals.get(aid)
        if not a or not (ctx.sees(a["chat_id"]) or ctx.sees(a.get("post_chat") or "")):
            return {"error": "没有这条审批，或者它不在你所在的群里"}
        comment = str(args.get("comment") or "")
        if args.get("action") == "withdraw":
            ok, msg = await approvals.cancel(aid, ctx.asker, comment)
        else:
            ok, msg = await approvals.decide(aid, ctx.asker, args.get("action") == "approve", comment)
        return {"ok": ok, "说明": msg, "审批": await approvals.brief(await approvals.get(aid))}

    if name == "list_approvals":
        scope = args.get("scope") or "this_chat"
        pending_only = (args.get("status") or "pending") == "pending"
        if scope == "waiting_me":
            rows = [a for a, _ in (await approvals.waiting_on()).get(ctx.asker, [])]
        elif scope == "mine":
            rows = await db.fetchall("SELECT * FROM approvals WHERE requester=?" +
                                     (" AND status='pending'" if pending_only else "") + " ORDER BY id DESC LIMIT 20",
                                     (ctx.asker,))
        else:
            rows = await db.fetchall("SELECT * FROM approvals WHERE (chat_id=? OR post_chat=?)" +
                                     (" AND status='pending'" if pending_only else "") + " ORDER BY id DESC LIMIT 20",
                                     (ctx.chat_id, ctx.chat_id))
        rows = [a for a in rows if ctx.sees(a["chat_id"]) or ctx.sees(a.get("post_chat") or "")]
        out = {"approvals": [await approvals.brief(a) for a in rows[:20]]}
        if scope == "this_chat" and ctx.chat_type != "p2p":
            chat = await db.fetchone("SELECT settings FROM chats WHERE chat_id=?", (ctx.chat_id,))
            out["本群审批链"] = approvals.describe_chains(approvals.chains_of(chat)) or ["没设，都由群负责人批"]
        return out

    if name == "roles":
        if args.get("person"):
            oid = await resolve_person(ctx, args["person"])
            if not oid:
                return {"error": f"没找到「{args['person']}」"}
            mine = await roles.roles_of(oid, ctx.chat_id) if ctx.chat_type != "p2p" else \
                [f"{r}（全厂）" for r in await roles.roles_of(oid, roles.GLOBAL)]
            return {"人": await people.name_of(oid, ctx.chat_id), "角色": mine or ["没有设角色"]}
        if ctx.chat_type == "p2p":
            return {"全厂通用的角色": [f"{r}：{'、'.join([await people.name_of(x) for x in ids])}"
                                  for r, ids in (await roles.in_chat(roles.GLOBAL)).items()] or ["没有设"]}
        return {"本群角色": await roles.describe(ctx.chat_id) or ["还没设任何角色。没设负责人时，超时找群主"]}

    if name == "set_role":
        glob = args.get("scope") == "global"
        role = roles.clean(str(args.get("role") or ""))
        if not role:
            return {"error": "角色名不能为空"}
        if glob:
            if not people.is_admin(ctx.asker):
                return {"error": "全厂通用的角色只有全局管理员能设"}
        elif ctx.chat_type == "p2p":
            return {"error": "本群的角色要在那个群里 @我 设；全厂通用的说「全厂」"}
        elif not await people.is_manager(ctx.chat_id, ctx.asker):
            return {"error": "只有群主、群负责人或管理员能设角色"}
        oid = await resolve_person(ctx, args.get("person"))
        if not oid:
            return {"error": f"没找到「{args.get('person')}」，可以 @ 他"}
        where = roles.GLOBAL if glob else ctx.chat_id
        who = await people.name_of(oid, ctx.chat_id)
        if args.get("remove"):
            if not glob and oid == ctx.asker and role in roles.MANAGER_ROLES and not people.is_admin(ctx.asker):
                chat = await people.ensure_chat(ctx.chat_id)
                left = [x for x in (await roles.in_chat(ctx.chat_id)).get(role, []) if x != oid]
                if (chat or {}).get("owner_open_id") != oid and not await roles.would_keep_manager(ctx.chat_id, oid, {role: left}):
                    return {"error": "去掉以后你就管不了这个群了，请让群主或管理员来改"}
            ok = await roles.unassign(where, role, oid)
            return {"ok": ok, "说明": f"已去掉{who}的{role}" if ok else f"{who}本来就不是{'全厂' if glob else '本群'}的{role}"}
        ok = await roles.assign(where, role, oid, ctx.asker)
        note = "" if role in roles.BUILTIN else f"（「{role}」是自定义角色）"
        return {"ok": True, "说明": (f"{who}现在是{'全厂' if glob else '本群'}的{role}" if ok else f"{who}已经是{role}了") + note}

    if name == "set_delegation":
        who = await resolve_person(ctx, args.get("person") or "我")
        if not who:
            return {"error": f"没找到「{args.get('person')}」"}
        to = await resolve_person(ctx, args.get("to"))
        if not to:
            return {"error": f"没找到代理人「{args.get('to')}」，可以 @ 他"}
        start = _leave_time(args.get("start")) if args.get("start") else tu.now()
        end = _leave_time(args.get("end"), end=True)
        if not start or not end:
            return {"error": "起止时间没说清：要 YYYY-MM-DD 或 YYYY-MM-DD HH:MM；没说到哪天就问提问人"}
        scope = args.get("scope") or ("all" if who == ctx.asker else "chat")
        if ctx.chat_type == "p2p":
            scope = "all"  # 私聊里只能设所有群的
        where = delegations.GLOBAL if scope == "all" else ctx.chat_id
        err = await delegations.check_permission(ctx.asker, who, where)
        if err and scope == "all" and who != ctx.asker and ctx.chat_type != "p2p" \
                and not await delegations.check_permission(ctx.asker, who, ctx.chat_id):
            where, err = ctx.chat_id, ""  # 群负责人给别人设：只管本群
        if err:
            return {"error": err}
        d, msg = await delegations.create(who, to, start, end, where, ctx.asker,
                                          created_in="" if ctx.chat_type == "p2p" else ctx.chat_id,
                                          reason=str(args.get("reason") or ""))
        if not d:
            return {"error": msg}
        told = "已私信代理人说明交接了哪些事" if ctx.chat_type == "p2p" else "已在群里 @ 代理人说明交接了哪些事"
        return {"ok": True, "说明": f"{msg}。{told}，回复里简单确认就好，不用再列单子"}

    if name == "cancel_delegation":
        who = await resolve_person(ctx, args.get("person") or "我")
        if not who:
            return {"error": f"没找到「{args.get('person')}」"}
        rows = await delegations.in_effect(None if ctx.chat_type == "p2p" else ctx.chat_id)
        rows = [d for d in rows if d["open_id"] == who]
        if not rows:
            return {"error": f"{await people.name_of(who, ctx.chat_id)}现在没有代理"}
        done, refused = [], []
        for d in rows:
            if await delegations.can_cancel(ctx.asker, d):
                if await delegations.cancel(d, ctx.asker):
                    done.append(await delegations.describe(d, ctx.chat_id))
            else:
                refused.append(await delegations.describe(d, ctx.chat_id))
        out = {"ok": bool(done), "已取消": done}
        if refused:
            out["没权限取消"] = refused
            out["说明"] = "本人、设的人或群负责人才能取消"
        return out

    if name == "list_delegations":
        if (args.get("scope") or "this_chat") == "mine" or ctx.chat_type == "p2p":
            rows = await delegations.in_effect(open_id=ctx.asker)
        else:
            rows = await delegations.in_effect(ctx.chat_id)
            here = {r["open_id"] for r in await people.members(ctx.chat_id)}
            rows = [d for d in rows if d["chat_id"] == ctx.chat_id or d["open_id"] in here or d["delegate"] in here]
        return {"代理": [await delegations.describe(d, ctx.chat_id) for d in rows[:20]] or ["没有人请假"]}

    if name == "open_bitable":
        if not get_settings().admin_open_ids:
            return {"error": "还没配置全局管理员。先用「我的ID」查到 open_id，写进 ADMIN_OPEN_IDS 后重启"}
        if not people.is_admin(ctx.asker):
            return {"error": "多维表汇总了所有群的工单和经验，只有全局管理员能开通和查看"}
        info = await bitable.ensure(f"{get_settings().bot_name} · 工单与经验库")
        try:
            await feishu.grant(info["app_token"], "bitable", ctx.asker, "full_access")
        except channels.ChannelError as e:
            return {"ok": True, "链接": info.get("url"), "说明": f"表已建好，但给你开权限失败：{e}"}
        return {"ok": True, "链接": info.get("url"), "权限": "可管理",
                "说明": "工单表里的状态、负责人、截止时间可以直接改，几分钟内同步回群里；其他列和其他表改了不会同步回来"}

    if name == "stats":
        days = max(1, min(int(args.get("days") or 7), 90))
        text, has = await report.build_stats(ctx.chat_id, days)
        return {"统计": re.sub(r"<[^>]+>", "", text) if has else f"最近 {days} 天本群没有工单"}

    if name == "link_account":
        code = re.sub(r"\D", "", str(args.get("code") or ""))
        if code:
            ok, msg = await identity.redeem(code, ctx.asker)
            return {"ok": ok, "说明": msg}
        sent = await _send_bind_code(ctx)
        return {"ok": bool(sent), "说明": sent or "私信发不出去：请他直接私聊我说「绑定账号」",
                "注意": "回复里不要写绑定码"}

    if name == "whoami":
        others = [f"{a['label']}（{a['how'] or '同一个人'}）" for a in await identity.accounts(ctx.asker)
                  if a["user_id"] != ctx.asker]
        return {"open_id": ctx.asker, "本群 chat_id": ctx.chat_id, "全局管理员": people.is_admin(ctx.asker),
                "打通的其他平台账号": others or "没有（在另一个平台对我说「绑定账号」可以打通）",
                "本群管理权限": await people.is_manager(ctx.chat_id, ctx.asker) if ctx.chat_type != "p2p" else False,
                "本群角色": await roles.roles_of(ctx.asker, ctx.chat_id) if ctx.chat_type != "p2p" else []}

    return {"error": f"没有工具 {name}"}


BIND = re.compile(r"^(?:@\S+\s*)*(?:绑定|bind)\s*(?:账号|帐号)?\s*[:：]?\s*(\d{6})?\s*[。.!！]?$", re.I)


def _others(uid: str) -> str:
    here = channels.platform_of(uid)
    return "或".join(label for p, (label, _) in channels.PLATFORMS.items() if p != here)


def _bind_text(uid: str, code: str) -> str:
    return (f"你的绑定码：{code}（10 分钟内有效）。到{_others(uid)}里私聊 Collie，或在群里 @Collie 说「绑定 {code}」，"
            "两个账号就算同一个人。码不要发给别人。")


async def _send_bind_code(ctx: Ctx) -> str:
    """私信给提问人一个绑定码。返回给他看的说明（码不在里面）；私信发不出去返回空串。"""
    code = await identity.issue_code(ctx.asker)
    try:
        await channels.send_text_to_user(ctx.asker, _bind_text(ctx.asker, code))
    except channels.ChannelError as e:
        log.info("私信绑定码失败：%s", e)
        return ""
    return f"绑定码已经私信发你了，10 分钟内到{_others(ctx.asker)}里对我说「绑定 码」。"


async def _quick_bind(ctx: Ctx, text: str) -> str | None:
    """「绑定账号」「绑定 123456」不用过模型，直接办。不是这两句返回 None。"""
    m = BIND.match(text.strip())
    if not m:
        return None
    if m[1]:
        return (await identity.redeem(m[1], ctx.asker))[1]
    if ctx.chat_type == "p2p":  # 私聊里直接回码
        return _bind_text(ctx.asker, await identity.issue_code(ctx.asker))
    return await _send_bind_code(ctx) or "私信发不出去。直接私聊我说「绑定账号」，我把绑定码回在私聊里。"


def _done_line(name: str, out) -> str:
    """问答里已经办成的一件事。模型随后出错时把这些告诉提问人，免得他以为没办、再说一遍办重了。查询类工具返回空。"""
    if not isinstance(out, dict) or out.get("error") or not out.get("ok"):
        return ""
    if name == "create_ticket" and out.get("id"):
        return f"建了 #{out['id']}"
    if name == "transfer_ticket" and out.get("工单"):
        return f"#{out['工单']} 换了负责人"
    if name == "update_ticket":
        return "改了工单" if out.get("改动") else ""
    if out.get("说明"):
        return str(out["说明"]).split("；")[0].split("。")[0][:60]
    return ""


def _clean(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"^#{1,6}(?!\d)\s*", "", text, flags=re.M)  # 去掉标题符号，但行首的工单号「#18」要留着
    return text.strip()


async def _who_answers(ctx: Ctx, named: str) -> dict | None:
    """该哪个岗位助手答（agents.route_question）：点名的 > 问题里提到的工单归谁 > 关键字；都不是由 Collie 答。"""
    ids = [int(x) for x in re.findall(r"#(\d{1,6})", ctx.text)][:5]
    owners = []
    for tid in ids:
        t = await tickets.get(tid)
        if t and await ctx.sees_ticket(t):
            owners.append(t.get("agent") or "")
    return agents.get(agents.route_question(ctx.text, owners, named))


async def handle(message: dict, mentions: dict[str, str], named: str = "") -> None:
    """message 是 messages 表里的一行。named：群里 @ 了哪个岗位助手自己的机器人。"""
    chat_id, chat_type, asker = message["chat_id"], message["chat_type"], message["sender_open_id"]
    ctx = await Ctx(chat_id, chat_type, asker, mentions).load()
    ctx.text = (message.get("text") or "").strip()
    ctx.message_id = message.get("message_id") or ""
    quick = await _quick_bind(ctx, ctx.text)
    if quick is not None:  # 绑定账号：码只走私信，不过模型
        try:
            await channels.reply_text(message["message_id"], quick)
        except channels.ChannelError as e:
            log.error("回复消息失败：%s", e)
        return
    if not llm.enabled():  # 没配模型：答不了、也不能按话办事，说清楚卡片按钮照常能用
        try:
            await channels.reply_text(message["message_id"], llm.NO_MODEL_REPLY)
        except channels.ChannelError as e:
            log.error("回复消息失败：%s", e)
        return
    agent = await _who_answers(ctx, named)
    ctx.agent = agent["key"] if agent else ""
    if ctx.agent and message.get("id"):  # 记下由哪个助手答，看板岗位助手页数「被问了几次」
        await db.execute("UPDATE messages SET agent=? WHERE id=?", (ctx.agent, message["id"]))
    persona = agents.persona_prompt(agent)
    if agent:  # 它这个领域整理过哪些知识（看得到的群范围内）
        own = knowledge.domain_prompt(await knowledge.domain(agent["key"], await ctx.knowledge_chats()))
        persona += ("\n" + own) if own else ""
    chat = await people.ensure_chat(chat_id) if chat_type != "p2p" else None
    s = people.settings_of(chat)
    members = ""
    if chat_type == "p2p":  # 私聊：他手上没结束的单（可能在他不在的群、别的平台的群里），说「那张单处理完了」时直接用
        ids = identity.aliases(asker)
        marks = ",".join("?" * len(ids))
        mine = await db.fetchall(
            f"SELECT * FROM tickets WHERE status IN ('draft','open','resolved') AND (assignee_open_id IN ({marks}) OR "
            + " OR ".join(["collaborators LIKE ?"] * len(ids)) + ") ORDER BY id DESC LIMIT 10",
            [*ids, *(f'%"{x}"%' for x in ids)])
        if mine:
            lines = []
            for t in mine:
                where = await db.fetchone("SELECT name FROM chats WHERE chat_id=?", (t["chat_id"],))
                role = "负责" if identity.same(t.get("assignee_open_id") or "", asker) else "协办"
                lines.append(f"#{t['id']} [{status_label(t)}] {t['title']}｜你{role}｜在「{(where or {}).get('name') or ''}」"
                             f"（{channels.label_of(t['chat_id'])}）｜截止 {tu.fmt(t.get('due_at'))}")
            members = "私聊对象手上没结束的单：\n" + "\n".join(lines)
    if chat_type != "p2p":
        rows = await people.members(chat_id)
        if rows and len(rows) <= 80:
            members = "群成员：" + "、".join(r["name"] for r in rows if r["name"])
        role_lines = await roles.describe(chat_id)
        if role_lines:
            members += ("\n" if members else "") + "本群角色：" + "；".join(role_lines)
        here = {r["open_id"] for r in rows}
        away = [d for d in await delegations.in_effect(chat_id) if d["open_id"] in here or d["chat_id"] == chat_id]
        if away:  # 谁在请假、谁代理：问「孙浩呢」「这单谁在跟」时用得上
            members += "\n请假和代理：" + "；".join([await delegations.describe(d, chat_id) for d in away[:10]])
        active = await tickets.active_in_chat(chat_id)
        # 从别的群同步过来的单（抢修群里就是拉它的那张单）也算本群在跟的
        active += await db.fetchall("SELECT t.* FROM ticket_links l JOIN tickets t ON t.id=l.ticket_id WHERE l.chat_id=? "
                                    "AND t.status IN ('draft','open','resolved') ORDER BY t.id", (chat_id,))
        if active:  # 让它知道本群已经有哪些单，免得重复建议建单
            lines = []
            for t in active[-15:]:
                who = await people.name_of(t["assignee_open_id"], chat_id) if t["assignee_open_id"] else "未定"
                lines.append(f"#{t['id']} [{status_label(t)}] {t['title']}｜负责人 {who}｜截止 {tu.fmt(t.get('due_at'))}")
            members += "\n本群未结束的工单：\n" + "\n".join(lines)
        pending_ap = await approvals.pending_in_chat(chat_id)
        if pending_ap:
            members += "\n本群审批中的：\n" + "\n".join(approvals.model_line(a) for a in pending_ap)
    system = prompts.ASSISTANT_SYSTEM.format(
        bot=agent["name"] if agent else get_settings().bot_name, agent=persona, now=tu.now_for_model(),
        where=f"你在群「{(chat or {}).get('name') or ''}」里。" if chat_type != "p2p" else "这是私聊。",
        role=f"群说明：{s['role']}" if s.get("role") else "",
        asker=await people.name_of(asker, chat_id) if chat_type != "p2p" else "私聊对象", members=members)
    # 之前 @ 我的消息不放进来：我自己的回复不在记录里，放进来模型会以为那些问题还没回答
    history = await db.fetchall(
        "SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND id<? AND created_at>? AND mentions_bot=0 "
        "ORDER BY id DESC LIMIT 12) ORDER BY id", (chat_id, message["id"], tu.now() - 6 * 3600))
    ctx_lines = []
    for m in history:
        who = await people.name_of(m["sender_open_id"], chat_id) if m["sender_type"] == "user" else "机器人"
        ctx_lines.append(f"{tu.fmt(m['created_at'], with_date=False)} {who}：{(m['text'] or '')[:300]}")
    user = ("最近的消息（参考）：\n" + "\n".join(ctx_lines) + "\n\n" if ctx_lines else "") + \
        f"现在问你的：{message['text']}"
    if mentions:
        user += "\n（这条消息里 @ 到的人：" + "、".join(mentions) + "）"
    msgs: list[dict] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    allowed = set((agent or {}).get("tools") or [])  # 助手设了能用的工具就只给这些，没设给全部
    tools = [x for x in TOOLS if x["function"]["name"] in allowed] if allowed else TOOLS

    answer = ""
    done: list[str] = []  # 已经办成的事（模型中途出错时告诉提问人）
    try:
        for _ in range(MAX_STEPS):
            res = await llm.chat(msgs, tools=tools, purpose="ask")
            calls = res["tool_calls"]
            if not calls:
                answer = res["content"]
                break
            msgs.append({"role": "assistant", "content": res["content"] or "", "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                try:
                    out = await run_tool(ctx, fn.get("name", ""), args)
                except Exception as e:
                    log.exception("工具 %s 出错", fn.get("name"))
                    out = {"error": f"出错了：{e}"}
                # 模型调了什么、工具回了错没有：问答没办成时（「步骤有点多」）靠这行查
                log.info("问答 %s 调 %s %s%s", ctx.chat_id, fn.get("name"), json.dumps(args, ensure_ascii=False)[:160],
                         f" -> {out['error']}" if isinstance(out, dict) and out.get("error") else "")
                if line := _done_line(fn.get("name", ""), out):
                    done.append(line)
                msgs.append({"role": "tool", "tool_call_id": c.get("id", ""),
                             "content": json.dumps(out, ensure_ascii=False)[:6000]})
        else:
            answer = "这件事步骤有点多，我没处理完。" + (f"已经办了：{'；'.join(dict.fromkeys(done))}。" if done else "") + \
                "可以拆开一件一件跟我说。"
    except llm.LLMError as e:
        log.error("回答出错：%s", e)
        answer = (f"已经办了：{'；'.join(dict.fromkeys(done))}。后面模型服务连不上，回复没写完，"
                  "请看群里的卡片确认，不用再说一遍。") if done else "模型服务暂时连不上，稍后再试。"
    answer = _clean(answer) or "好的。"
    if chat and chat.get("external"):  # 外部群里的回复一律脱敏
        from . import privacy
        answer = privacy.mask(answer)
    try:
        with channels.speaking_as(agent["key"] if agent else ""):  # 由答这个问题的岗位助手回复
            await channels.reply_text(message["message_id"], answer[:3000])
    except channels.ChannelError as e:
        log.error("回复消息失败：%s", e)
