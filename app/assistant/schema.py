"""问答给模型的工具说明（函数名、用途、参数）。处理函数在 *_tools 模块，名字一一对应。"""

from .. import roles, tickets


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
