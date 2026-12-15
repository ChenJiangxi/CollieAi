"""演示数据：一家整车厂的五个群（三个飞书群，焊装车间用钉钉，物流仓储用企业微信）、十几个人、几条以前的处理经验，
以及几段可以一句句发的「剧本」。"""

import json

from .. import db, fulltext, identity, people, roles
from .. import timeutil as tu

STAMPING = "oc_sim_stamping"
ASSEMBLY = "oc_sim_assembly"
SUPPLIER = "oc_sim_supplier"
WELD = "ding:cidsimweld"            # 焊装车间用钉钉（演示里的钉钉群，平台接口见 platforms.py）
WAREHOUSE = "wecom:wrsimwarehouse"  # 物流仓储用企业微信

PEOPLE = {
    "ou_sim_zhang": ("张建国", "冲压班长"),
    "ou_sim_liu": ("刘洋", "冲压操作工"),
    "ou_sim_li": ("李明", "模修"),
    "ou_sim_wang": ("王强", "质量工程师"),
    "ou_sim_zhao": ("赵磊", "设备维修"),
    "ou_sim_chen": ("陈静", "生产计划"),
    "ou_sim_zhou": ("周伟", "总装班长"),
    "ou_sim_sun": ("孙浩", "物料"),
    "ou_sim_wu": ("吴经理", "供应商"),
    "ou_sim_xiaowang": ("小王", "新进操作工"),
    "ou_sim_he": ("何振华", "生产主管"),
    # 钉钉上的人（焊装车间）：李明、陈静在飞书上也有账号，通讯录手机号相同，自动归为一个人
    "ding:sim_gao": ("高峰", "焊装班长"),
    "ding:sim_ma": ("马丽", "焊装质量"),
    "ding:sim_li": ("李明", "模修"),
    "ding:sim_chen": ("陈静", "生产计划"),
    # 企业微信上的人（物流仓储）：赵磊在飞书上也有账号，但企业微信读不到手机号，要本人绑定或管理员合并
    "wecom:sim_qian": ("钱多多", "仓库主管"),
    "wecom:sim_lin": ("林芳", "物流调度"),
    "wecom:sim_zhao": ("赵磊", "设备维修"),
}

# 通讯录里的手机号（演示的飞书、钉钉通讯录接口按它返回）：接了两个以上平台时 Collie 读群成员顺带读手机号，
# 只存哈希，手机号相同的账号归为一个人。企业微信的智能机器人读不到手机号，不在这里
CONTACTS = {
    "ou_sim_li": "13800000101", "ding:sim_li": "+86 138 0000 0101",
    "ou_sim_chen": "13800000106", "ding:sim_chen": "13800000106",
    "ou_sim_zhang": "13800000102", "ding:sim_gao": "13800000201", "ding:sim_ma": "13800000202",
}

# 演示的飞书通讯录（配置向导「导入通讯录」读的，模拟的接口见 backend.call）：(部门编号, 部门名) -> 人。
# 唐晓（安全员）不在任何演示群里，导入通讯录后才登记上；外部供应商吴经理不在通讯录里
DIRECTORY = {
    ("od-sim-stamping", "冲压车间"): ["ou_sim_zhang", "ou_sim_liu", "ou_sim_li", "ou_sim_xiaowang"],
    ("od-sim-assembly", "总装车间"): ["ou_sim_zhou", "ou_sim_sun"],
    ("od-sim-quality", "质量部"): ["ou_sim_wang"],
    ("od-sim-equipment", "设备部"): ["ou_sim_zhao"],
    ("od-sim-office", "生产管理部"): ["ou_sim_chen", "ou_sim_he", "ou_sim_tang"],
}
DIRECTORY_EXTRA = {"ou_sim_tang": ("唐晓", "安全员")}

CHATS = [
    (STAMPING, "冲压 B 线夜班群", "ou_sim_zhang", 0,
     ["ou_sim_zhang", "ou_sim_liu", "ou_sim_li", "ou_sim_wang", "ou_sim_zhao", "ou_sim_xiaowang", "ou_sim_he"],
     {"role": "冲压车间 B 线夜班协同：开裂、起皱等质量问题，模具和设备异常都在这里说", "shifts": ["08:00", "20:00"],
      "meetings": ["班前会"],
      # 会签：高优先级的质量单处理完，要质量（全厂的王强）和班长（张建国）都签字才结案
      "signoff_rules": [{"category": "质量", "priority": "高", "roles": ["质量", "班长"]}]}),
    (ASSEMBLY, "总装生产协同群", "ou_sim_chen", 0,
     ["ou_sim_chen", "ou_sim_zhou", "ou_sim_zhao", "ou_sim_sun", "ou_sim_wang", "ou_sim_he"],
     {"role": "总装车间生产协同：工位异常、备件、换型排产"}),
    (SUPPLIER, "螺栓供应商对接群（外部）", "ou_sim_sun", 1,
     ["ou_sim_sun", "ou_sim_wu", "ou_sim_chen"],
     {"role": "和外部螺栓供应商对接交货和来料质量"}),
    # 钉钉群、企业微信群：机器人只收得到 @ 它的消息，不自动识别聊天，@Collie 建单、问答、卡片按钮流转
    (WELD, "焊装车间协同群", "ding:sim_gao", 0,
     ["ding:sim_gao", "ding:sim_ma", "ding:sim_li", "ding:sim_chen"],
     {"role": "焊装车间协同：焊装夹具、焊点质量、冲压来件缺件"}),
    (WAREHOUSE, "物流仓储群", "wecom:sim_qian", 0,
     ["wecom:sim_qian", "wecom:sim_lin", "wecom:sim_zhao"],
     {"role": "物流仓储：立体库、AGV、线边配送"}),
]

# 这些群模拟「仅群主和管理员可添加群成员」：Collie 不是群主，改派给群外的人时拉不进，改成私信通知
OWNER_ONLY_ADD = {SUPPLIER}

# 角色：(群, 角色, 人)；群写 "*" 是全厂通用（质量、设备各群都找同一个人，群里自己设了就用群里的）
ROLES = [
    (STAMPING, "班长", "ou_sim_zhang"),
    (STAMPING, "验收人", "ou_sim_wang"),
    (STAMPING, "主管", "ou_sim_he"),
    (ASSEMBLY, "班长", "ou_sim_zhou"),
    (ASSEMBLY, "主管", "ou_sim_he"),
    (ASSEMBLY, "计划", "ou_sim_chen"),
    (ASSEMBLY, "物料", "ou_sim_sun"),
    (SUPPLIER, "物料", "ou_sim_sun"),
    (roles.GLOBAL, "质量", "ou_sim_wang"),
    (roles.GLOBAL, "设备", "ou_sim_zhao"),
    (WELD, "负责人", "ding:sim_gao"),
    (WELD, "班长", "ding:sim_gao"),
    (WELD, "质量", "ding:sim_ma"),
    (WAREHOUSE, "负责人", "wecom:sim_qian"),
    (WAREHOUSE, "主管", "wecom:sim_qian"),
]

# 统一身份：李明在钉钉上的账号和飞书账号手机号相同，自动归为一个人（陈静的两个账号由读通讯录自动归并，见 CONTACTS）；
# 赵磊在企业微信上的账号没读到手机号，看板人员页提示「可能是同一个人」，由管理员合并或本人用绑定码绑
IDENTITIES = [
    ("ou_sim_li", "李明", "13800000101"),
    ("ding:sim_li", "李明", "+86 138 0000 0101"),
    ("wecom:sim_zhao", "赵磊", ""),
]

# 以前的处理经验（演示「以前类似的」）
EXPERIENCES = [
    (STAMPING, "左门内板 R 角开裂", "左门内板 R 角处连续开裂，一个批次 30 多件",
     "模具拉延间隙偏小，加上这批料延伸率偏低", "模具间隙 +0.05 mm，R 角抛光，首件复检合格后恢复生产；这批料单独隔离",
     "冲压 B 线", "左门内板", "拉延", "开裂 R角 间隙 首件", 42 * 86400, 25 * 60, "ou_sim_li"),
    (STAMPING, "左门内板 R 角开裂（B2207 批次）", "左门内板 R 角开裂，连续 8 件",
     "这批料延伸率偏低，模具间隙也偏小", "模具间隙 +0.03 mm，R 角抛光，换延伸率合格的料后首件复检通过",
     "冲压 B 线", "左门内板", "拉延", "开裂 R角 间隙 延伸率", 70 * 86400, 35 * 60, "ou_sim_li"),
    (STAMPING, "540T 滑块导轨温度高", "滑块导轨温度连续三个周期超过 65℃",
     "导轨润滑油路堵塞，润滑不足", "疏通油路，补加润滑脂，空运行 20 分钟温度回落到 50℃ 以下再生产",
     "冲压 B 线 540T", "", "设备", "滑块 导轨 温度 润滑", 20 * 86400, 80 * 60, "ou_sim_zhao"),
    (ASSEMBLY, "3 号工位扭矩扳手扭矩不稳", "电动扭矩扳手拧紧扭矩忽高忽低，报警",
     "扭矩传感器老化", "先换设备库的备用扳手保生产，原扳手送计量室校准，校准不过就报废",
     "总装 3 号工位", "电动扭矩扳手", "拧紧", "扭矩 扳手 报警 备件", 15 * 86400, 40 * 60, "ou_sim_zhao"),
    (SUPPLIER, "M8 螺栓来料镀层脱落", "来料抽检发现 M8 螺栓镀层起皮",
     "供应商电镀线前处理不到位", "整批退货，供应商加严前处理并附检验报告", "", "M8 螺栓", "来料检验",
     "镀层 螺栓 来料", 30 * 86400, 3 * 86400, "ou_sim_sun"),
]

SCRIPTS = [
    {"title": "冲压夜班：内板开裂", "chat_id": STAMPING, "lines": [
        ("ou_sim_liu", "张班，左门内板又开裂了，连着 5 件都在 R 角，批次 B2312"),
        ("ou_sim_zhang", "先停 B 线。@李明 你过来看下模具，在制品 2160 件先隔离"),
        ("ou_sim_li", "收到，我来，30 分钟内到现场"),
        ("ou_sim_zhang", "2160 件隔离了，总装那边左门内板今天可能要缺件，得让他们提前调排产"),
        ("ou_sim_li", "间隙调了 +0.05 mm，R 角抛了一下，首件复检通过"),
        ("ou_sim_wang", "首件我看过了，没问题，可以恢复生产"),
        ("ou_sim_zhang", "以后 B2312 这个批次的料，先抽检 5 件再上线"),
    ]},
    {"title": "冲压：540T 又报警", "chat_id": STAMPING, "lines": [
        ("ou_sim_liu", "540T 滑块温度又报警了，68 度，先停机了"),
        ("ou_sim_zhao", "我去看，20 分钟到"),
        ("ou_sim_zhang", "@Collie 谁懂 540T"),
        ("ou_sim_zhang", "@Collie 这个群有哪些规矩"),
    ]},
    {"title": "冲压：档案、带教、文档、规矩", "chat_id": STAMPING, "lines": [
        ("ou_sim_zhang", "@Collie 540T 的档案"),
        ("ou_sim_zhang", "@Collie 让刘洋跟着赵磊学 540T"),
        ("ou_sim_liu", "540T 滑块又有点异响，温度 62 度"),
        ("ou_sim_zhao", "我来看，半小时内到"),
        ("ou_sim_zhang", "@Collie 氮气弹簧多久要检查一次"),
        ("ou_sim_liu", "B2312 那批料没抽检，先上了 20 件"),
        ("ou_sim_xiaowang", "@Collie 我是新来的，这个群要注意什么"),
    ]},
    # 停线的单确认后自动拉抢修群（群设置 war_room 默认 high），左栏多出「…抢修组」
    {"title": "冲压：540T 停线抢修", "chat_id": STAMPING, "lines": [
        ("ou_sim_liu", "540T 主电机过载跳闸，B 线整线停了，滑块卡在下死点"),
        ("ou_sim_zhang", "@赵磊 马上过来，一个小时内要恢复，停一个小时少三百件"),
    ]},
    {"title": "冲压：分工和角色", "chat_id": STAMPING, "lines": [
        ("ou_sim_zhang", "@Collie 本群谁负责什么"),
        ("ou_sim_zhang", "@Collie 李明是本群的模具"),
        ("ou_sim_zhang", "@Collie 超时找何振华"),
        ("ou_sim_liu", "@Collie 我是质量"),
    ]},
    # 多人协作四段：协办和转交、请假代理、会签和报废审批、延期审批（审批都用 @Collie 批，自动播放不用切人点卡片）
    {"title": "总装：协办和转交", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_zhou", "6 号工位后门玻璃升降器异响，今天下线的 12 台都有，像是这批升降器来料的问题"),
        ("ou_sim_chen", "@孙浩 你查下这批升降器的来料批次，两个小时内给结论。@王强 你也一起看下"),
        ("ou_sim_wang", "我来配合，先抽 5 台拆检"),
        ("ou_sim_wang", "拆了 5 台，3 台是升降器导轨和玻璃托架没对正，来料本身没问题"),
        ("ou_sim_sun", "@Collie 升降器那张单转给赵磊，是装配调整的问题，我继续配合"),
    ]},
    # 孙浩请假交给周伟：新派给孙浩的单同时 @ 周伟；种子里那条等厂长的加急采购由群主陈静代批，批完通知发起人孙浩（请假，周伟代）
    {"title": "总装：请假代理", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_sun", "@Collie 我今天到后天去供应商现场，单子交给周伟"),
        ("ou_sim_chen", "@孙浩 左后视镜库存只剩 240 件，跟供应商催一下，明天中午前要到货"),
        ("ou_sim_chen", "@Collie 现在谁在请假，单子谁在跟"),
        ("ou_sim_chen", "@Collie M8 螺母加急采购我同意，厂长不在我先批"),
    ]},
    # 高优先级质量单处理完要质量和班长会签；报废审批先质量后主管，何振华请假由张建国代批
    {"title": "冲压：会签和报废审批", "chat_id": STAMPING, "lines": [
        ("ou_sim_wang", "右门外板修边毛刺又超差了，抽检 5 件有 3 件超差，客户上个月刚为这个投诉过，这批 300 件先扣着，加急处理"),
        ("ou_sim_zhang", "@李明 你马上看下修边刀口，一个小时内处理好"),
        ("ou_sim_li", "刀口刃磨好了，首件毛刺在公差内"),
        ("ou_sim_wang", "首件我复检过了，质量这边签字"),
        ("ou_sim_li", "扣着的 300 件里有 40 件毛刺太大修不了，申请报废"),
        ("ou_sim_wang", "@Collie 右门外板 40 件报废我同意，确实修不了"),
        ("ou_sim_zhang", "@Collie 右门外板 40 件报废我同意，替何主管批了"),
        ("ou_sim_zhang", "修边毛刺那张单我看过了，班长这边签字"),
    ]},
    # 截止往后推超过 24 小时转延期审批；冲压群没设负责人，由群主张建国批，批了才改截止
    {"title": "冲压：延期审批", "chat_id": STAMPING, "lines": [
        ("ou_sim_zhao", "@Collie 送料机异响那张单截止改到后天下午五点，轴承要等厂家寄过来"),
        ("ou_sim_zhang", "@Collie 送料机延期我同意，轴承到了马上换"),
    ]},
    # 岗位助手两段（演示里五个助手各用自己的机器人发言、各有头像）。
    # 开裂牵涉质量、模具和来料：确认建单后高优先级的单自动会商，质量助手主责，设备助手看模具，物料助手拿
    # 「低于安全库存的物料」监控的数说隔离以后左门内板还能撑多久，Collie 汇总成会商卡片，群主张建国拍板
    {"title": "冲压：开裂会商（岗位助手）", "chat_id": STAMPING, "lines": [
        ("ou_sim_liu", "左门内板 R 角又开裂了，连着 12 件，这次用的是新供应商的 B2401 批次来料"),
        ("ou_sim_zhang", "B 线先停，加急处理。@李明 你看下拉延模，上周刚保养过，间隙按理不该变。在制品 2160 件全部隔离"),
        ("ou_sim_wang", "我去抽 B2401 的料测延伸率，半小时出结果"),
        ("ou_sim_zhang", "@Collie 开裂这张单的会商，就按第 1 个做法定"),
    ]},
    # 物料助手：启动时它已经在总装群发过「低于安全库存的物料」预警；线边缺料的单归它跟（卡片由它发），
    # 群里 @物料助手 问库存，它查模拟 MES 回答还能撑几天、影响哪些订单
    {"title": "总装：物料助手报库存风险", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_zhou", "左后视镜线边只剩两箱了，供应商说下午那批要晚到，S5 下午可能要停线"),
        ("ou_sim_chen", "@物料助手 左后视镜和左门内板现在的库存还能撑几天？会影响哪些订单"),
        ("ou_sim_chen", "@孙浩 左后视镜你跟一下，今天下班前要有准确的到货时间"),
    ]},
    {"title": "总装：问业务数据", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_chen", "@Collie 这周哪些订单有交付风险"),
        ("ou_sim_chen", "@Collie 左门内板库存还够几天"),
    ]},
    {"title": "客户约定、体检、少打扰", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_chen", "西南那边的车，以后每批都要附出厂检验报告，他们上个月因为缺报告拒收过一次"),
        ("ou_sim_chen", "@Collie 西南经销商有什么要求"),
        ("ou_sim_chen", "@Collie 给我发一份本周体检"),
        ("ou_sim_chen", "@Collie 这个群少建点单，小事不用建"),
    ]},
    {"title": "总装：备件和改派", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_zhou", "3 号工位扭矩扳手又报扭矩不稳了，下一班换型要用，备件还没到"),
        ("ou_sim_chen", "@孙浩 备件今天能到吗？两个小时内要用"),
        ("ou_sim_sun", "物流说要明天上午"),
        ("ou_sim_zhao", "设备库还有一把备用的，我十分钟后过去换，一个小时内能好"),
        ("ou_sim_zhao", "换好了，扭矩试了 20 次都正常，旧的送计量室了"),
    ]},
    {"title": "总装：改派拉人进群", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_zhou", "5 号工位左前门装不上，铰链安装孔偏了 2 mm 左右，看着像冲压件的问题，今天这批都这样"),
        ("ou_sim_chen", "@Collie 这张单转给李明，让模修查一下冲压件的孔位，今天下班前给结论"),
    ]},
    {"title": "外部群：拉不进群改私信", "chat_id": SUPPLIER, "lines": [
        ("ou_sim_sun", "@Collie 建个单：M10 螺栓这批来料扭矩衰减偏大，让王强做一次质量复核，明天中午前"),
    ]},
    {"title": "问 Collie", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_zhou", "@Collie 扭矩扳手以前怎么处理的"),
        ("ou_sim_chen", "@Collie 本群还有哪些没结的单"),
        ("ou_sim_chen", "@Collie 最近 30 天的统计"),
    ]},
    {"title": "外部群：经验不外流", "chat_id": SUPPLIER, "lines": [
        ("ou_sim_wu", "@Collie 你们以前左门内板开裂是怎么处理的？"),
        ("ou_sim_sun", "吴经理，这批 M8 螺栓镀层又有起皮的，明天能补一批吗"),
    ]},
    # 跨平台五段。钉钉群、企业微信群里机器人只收得到 @Collie 的消息（没 @ 的那句 Collie 收不到，也不会建单）；
    # 卡片是钉钉、企业微信自己的样子，按钮能点，也能 @Collie 回复编号
    {"title": "钉钉：焊装夹具（@Collie 建单）", "chat_id": WELD, "lines": [
        ("ding:sim_gao", "@Collie 建个单：3 号焊装夹具定位销磨损，左前门总成焊点偏了 1.5 mm，让李明今天下班前换掉定位销"),
        ("ding:sim_ma", "这两个小时焊的 40 件左前门我先扣着，等夹具修好复测"),
        ("ding:sim_li", "@Collie 定位销换好了，复测 5 件焊点位置都在公差内"),
        ("ding:sim_gao", "@Collie 夹具那张单验收通过"),
    ]},
    {"title": "企业微信：AGV 充电桩", "chat_id": WAREHOUSE, "lines": [
        ("wecom:sim_lin", "@Collie 建个单：2 号 AGV 充电桩不充电，AGV 电量只剩 20%，下午总装线边配送要用，让赵磊两个小时内修好"),
        ("wecom:sim_zhao", "@Collie 充电桩接触器烧了，换好了，AGV 已经在充电"),
        ("wecom:sim_lin", "@Collie 充电桩那张单验收通过"),
    ]},
    # 飞书冲压群的单同步到钉钉焊装群：同步卡片由钉钉发，「来自」写明飞书；冲压群里处理完，钉钉那张跟着更新
    {"title": "跨平台：冲压缺件同步到焊装（钉钉）", "chat_id": STAMPING, "lines": [
        ("ou_sim_zhang", "@Collie 建个单：左门内板 B2405 批次 R 角开裂，在制品 600 件隔离，李明负责，两个小时内修好模具"),
        ("ou_sim_zhang", "@Collie 这张单同步到焊装车间协同群，焊装那边今天的左门总成可能缺件"),
        ("ou_sim_li", "模具间隙调好了，首件复检合格，B 线恢复生产"),
    ]},
    # 钱多多只在企业微信上：飞书群里的单派给她，工单卡片和「交给你了」私信发到她的企业微信（看「私信（演示）」）
    {"title": "跨平台：派给只在企业微信上的钱多多", "chat_id": ASSEMBLY, "lines": [
        ("ou_sim_chen", "@Collie 建个单：左后视镜线边只剩两箱，让钱多多从立体库调 200 件到总装线边，一个小时内"),
    ]},
    {"title": "私信：钱多多在企业微信里回复", "chat_id": "oc_sim_dm", "lines": [
        ("wecom:sim_qian", "左后视镜那张单处理完了，200 件已经送到总装线边"),
    ]},
]

# 「模拟班前会结束」：一场刚开完的冲压班前会（妙记标题前面会加上当天日期，命中冲压群设置的会议关键字「班前会」）。
# 逐字稿照飞书妙记导出的纯文本写（说话人 时间点，时间点从会议开始算）；送料机异响是种子里那张还没结的单，用来演示关联。
MEETING = {
    "title": "冲压 B 线班前会", "owner": "ou_sim_zhang", "minutes_ago": 8, "duration_minutes": 6,
    "summary": "夜班情况回顾：540T 滑块后半夜温度偏高，要查导轨油路；B2312 批次剩余料上线前抽检；送料机异响今天换轴承；"
               "新人小王本周跟刘洋学送料和首件检查。夜班人手下周再议。",
    "todos": [("检查 540T 导轨油路并补油", ["赵磊"]), ("B2312 剩余料上线前抽检 5 件", ["王强"]),
              ("送料机更换轴承", ["赵磊"]), ("带小王过一遍点检表", ["刘洋"])],
    "transcript": """张建国 00:00:03
开班前会了。先说昨晚，B 线整体还行，就是 540T 滑块后半夜温度又到了 63 度。赵磊，你今天先把导轨油路查一遍，补点油，两个小时内弄完，弄完在群里说一声。

赵磊 00:00:41
行，我等会儿第一件事就去弄，顺便把温度传感器也校一下。

张建国 00:01:20
第二个，B2312 那批料还剩 600 多件，按规矩上线前先抽检 5 件。王强你安排一下，一个小时内给结论，没结论不上线。

王强 00:01:52
好，抽检完我把结果发群里。

张建国 00:02:30
送料机那个异响拖了快一天了，怎么说？

赵磊 00:02:44
轴承备件下午到，到了我就换，换完试运行。

张建国 00:03:41
那就这么定：送料机四个小时内换完轴承，换完试运行半小时没异响，再交给王强确认。

张建国 00:04:10
还有，小王这周跟着刘洋学送料和首件检查。刘洋，你明天下班前带他把点检表过一遍。

刘洋 00:04:35
没问题。

何振华 00:05:02
夜班人手的事我再想想，下周再说。

张建国 00:05:30
好，散会，大家注意安全。
""",
}

# 演示里的其他机器人（不是群成员，发消息时 sender_type 是 bot）：设备监控平台往冲压群里推告警
APPS = {"ou_sim_monitor": "设备监控平台"}

# 「模拟设备告警」：设备监控系统调告警接口（POST /api/alarm）推来的一条，Collie 先说摘要再发维修工单。
# 540T 以前处理过几次滑块温度高（种子里的经验和历史单），处置要求会参考它们；再点一次演示「又报警」
ALARM = {"chat_id": STAMPING, "equipment": "540T 压力机", "title": "540T 滑块温度连续超阈值", "priority": "高",
         "summary": "540T 压力机滑块温度 63.2℃，连续 3 个周期超过阈值 60℃",
         "detail": "测点：滑块导轨温度；当前 63.2℃；阈值 60℃；连续 3 个采集周期"}

# 「监控机器人报警」：设备监控平台的机器人直接在群里发的一条告警，Collie 认出来后把维修工单回在它下面
ALARM_BOT = {"chat_id": STAMPING, "sender": "ou_sim_monitor",
             "text": "【设备告警】冲压 B 线 拆垛机\n告警项：端拾器真空负压不足\n当前值：-42 kPa（下限 -60 kPa）\n"
                     "持续 5 分钟，设备已自动停机\n告警编号：ALM-0412"}

# 过去两个月的工单（已结案），给「谁懂什么」「反复出问题」「看板」提供历史
# (群, 标题, 设备, 件号, 工序, 类别, 处理人, 提出人, 几天前, 处理分钟, 截止分钟, 处理结果)
HISTORY = [
    (STAMPING, "540T 润滑泵故障", "冲压 B 线 540T", "", "设备", "设备", "ou_sim_zhao", "ou_sim_liu", 55, 90, 120, "换润滑泵电机"),
    (STAMPING, "540T 滑块温度高", "冲压 B 线 540T", "", "设备", "设备", "ou_sim_zhao", "ou_sim_liu", 26, 80, 120, "疏通油路，补润滑脂"),
    (STAMPING, "540T 滑块温度报警", "冲压 B 线 540T", "", "设备", "设备", "ou_sim_zhao", "ou_sim_zhang", 12, 95, 60, "导轨重新调隙，补润滑脂"),
    (STAMPING, "540T 液压压力波动", "冲压 B 线 540T", "", "设备", "设备", "ou_sim_zhao", "ou_sim_liu", 5, 50, 60, "更换液压阀密封圈"),
    (STAMPING, "左门内板拉延起皱", "冲压 B 线", "左门内板", "拉延", "质量", "ou_sim_li", "ou_sim_wang", 64, 45, 60, "调整压边力"),
    (STAMPING, "左门内板 R 角开裂", "冲压 B 线", "左门内板", "拉延", "质量", "ou_sim_li", "ou_sim_liu", 42, 25, 30, "模具间隙 +0.05 mm，R 角抛光"),
    (STAMPING, "氮气弹簧漏气", "冲压 B 线", "", "模具", "设备", "ou_sim_li", "ou_sim_zhang", 18, 40, 60, "更换氮气弹簧"),
    (STAMPING, "送料机卡料", "冲压 B 线 送料机", "", "送料", "设备", "ou_sim_zhao", "ou_sim_liu", 9, 30, 30, "清理导轨异物"),
    (STAMPING, "右门外板修边毛刺超差", "冲压 B 线", "右门外板", "修边", "质量", "ou_sim_li", "ou_sim_wang", 3, 35, 60, "修边刀口刃磨"),
    (ASSEMBLY, "3 号工位扭矩扳手扭矩不稳", "总装 3 号工位", "电动扭矩扳手", "拧紧", "设备", "ou_sim_zhao", "ou_sim_zhou", 15, 40, 60, "换备用扳手，原扳手送校准"),
    (ASSEMBLY, "前门密封条错装", "", "前门密封条", "装配", "质量", "ou_sim_zhou", "ou_sim_wang", 20, 30, 60, "返工 12 台，工位加防错标识"),
    (ASSEMBLY, "仪表线束插头漏插", "", "仪表线束", "装配", "质量", "ou_sim_zhou", "ou_sim_wang", 8, 20, 15, "补插并全检当班车辆"),
    (ASSEMBLY, "座椅 M10 螺栓短缺", "", "M10 螺栓", "物料", "物料", "ou_sim_sun", "ou_sim_zhou", 11, 180, 240, "从二号库调拨"),
    (ASSEMBLY, "左后视镜缺件", "", "左后视镜", "物料", "物料", "ou_sim_sun", "ou_sim_chen", 4, 240, 120, "供应商加急送货"),
    (ASSEMBLY, "涂胶机断胶", "总装涂胶机", "", "涂胶", "设备", "ou_sim_zhao", "ou_sim_zhou", 2, 45, 60, "清理胶嘴，更换胶桶"),
]


DOC_TEXT = """一、适用范围
本规范适用于冲压车间 B 线全部模具和压力机。

二、模具保养
1. 模具每生产 5 万冲次，或每月一次（以先到者为准），做一次全面保养：清理型面、检查刃口、检查导柱导套磨损。
2. 修模后必须首件复检合格才能恢复生产。

三、氮气弹簧
1. 氮气弹簧每周检查一次压力和泄漏，压力低于标称值 90% 的要更换。
2. 漏气的氮气弹簧不得继续使用，更换后在模具履历卡登记。

四、540T 压力机点检
1. 每班开机前检查滑块导轨润滑，油位低于下限要补油。
2. 滑块导轨温度超过 65℃ 必须停机，查润滑油路；连续两次超温要报设备科。
3. 液压系统压力波动超过 ±5% 要停机检查密封件。
"""


def prepare_files() -> None:
    """演示用的业务数据库（模拟 MES）和数据源配置。每次启动都检查一遍，缺了就生成。"""
    import sqlite3
    from datetime import date, timedelta

    from ..config import ROOT

    data = ROOT / "data"
    data.mkdir(exist_ok=True)
    mes = data / "sim_mes.db"
    if not mes.exists():
        today = date.today()
        d = lambda n: (today + timedelta(days=n)).isoformat()
        conn = sqlite3.connect(mes)
        conn.executescript("""
CREATE TABLE orders (order_no TEXT, customer TEXT, model TEXT, qty INTEGER, done_qty INTEGER, due_date TEXT, status TEXT);
CREATE TABLE inventory (part TEXT, part_name TEXT, on_hand INTEGER, safety_stock INTEGER, daily_use INTEGER, unit TEXT);
CREATE TABLE production (day TEXT, line TEXT, model TEXT, planned INTEGER, actual INTEGER);
CREATE TABLE bom (model TEXT, part TEXT, part_name TEXT, qty_per INTEGER);
""")
        conn.executemany("INSERT INTO orders VALUES (?,?,?,?,?,?,?)", [
            ("SO-24117", "华东经销商", "A3 轿车", 600, 560, d(2), "在产"),
            ("SO-24121", "西南经销商", "A3 轿车", 800, 410, d(3), "在产"),
            ("SO-24130", "出口-中东", "S5 SUV", 300, 120, d(5), "在产"),
            ("SO-24133", "华北经销商", "S5 SUV", 450, 430, d(6), "在产"),
            ("SO-24140", "华南经销商", "A3 轿车", 500, 0, d(12), "在产"),
            ("SO-24102", "华东经销商", "A3 轿车", 400, 400, d(-3), "已完成"),
        ])
        conn.executemany("INSERT INTO inventory VALUES (?,?,?,?,?,?)", [
            ("P-LDI-01", "左门内板", 380, 1200, 420, "件"),
            ("P-RDO-02", "右门外板", 2600, 1200, 400, "件"),
            ("P-M10", "M10 螺栓", 18000, 10000, 3000, "个"),
            ("P-LRM-01", "左后视镜", 240, 300, 150, "件"),
        ])
        conn.executemany("INSERT INTO bom VALUES (?,?,?,?)", [  # 哪个车型用哪些件：物料助手据此说缺料影响哪些订单
            ("A3 轿车", "P-LDI-01", "左门内板", 1), ("A3 轿车", "P-RDO-02", "右门外板", 1),
            ("A3 轿车", "P-LRM-01", "左后视镜", 1), ("A3 轿车", "P-M10", "M10 螺栓", 24),
            ("S5 SUV", "P-LRM-01", "左后视镜", 1), ("S5 SUV", "P-M10", "M10 螺栓", 30),
        ])
        conn.executemany("INSERT INTO production VALUES (?,?,?,?,?)", [
            (d(-i), line, model, 420, 420 - (i * 13 % 90)) for i in range(1, 8)
            for line, model in (("冲压 B 线", "A3 轿车"), ("总装一线", "S5 SUV"))])
        conn.commit()
        conn.close()
    cfg = {
        "sources": [{
            "name": "mes", "label": "生产系统（MES，演示数据）", "type": "sqlite", "dsn": "data/sim_mes.db", "chats": "*",
            "max_rows": 200,
            "tables": {
                "orders": "订单：order_no 订单号, customer 客户, model 车型, qty 订单数量, done_qty 已完成数量, "
                          "due_date 交期(YYYY-MM-DD 文本), status 状态(在产/已完成)",
                "inventory": "库存：part 物料号, part_name 物料名称, on_hand 现有库存, safety_stock 安全库存, "
                             "daily_use 每天用量, unit 单位",
                "production": "每日产量：day 日期(YYYY-MM-DD), line 产线, model 车型, planned 计划产量, actual 实际产量",
                "bom": "物料清单：model 车型, part 物料号, part_name 物料名称, qty_per 每台用量",
            }}],
        "watches": [{
            "name": "本周交付风险", "source": "mes", "chat": ASSEMBLY, "every_minutes": 240,
            "hint": "7 天内到期、完成不到八成的在产订单",
            "sql": "SELECT order_no AS 订单号, customer AS 客户, model AS 车型, qty AS 数量, done_qty AS 已完成, "
                   "due_date AS 交期 FROM orders WHERE status='在产' AND due_date <= date('now', '+7 day') "
                   "AND done_qty * 1.0 / qty < 0.8 ORDER BY due_date",
            "agent": "plan"}, {
            # 物料助手的库存监控（不写 agent 也会按名字归给物料助手，这里写明给配置的人看）
            "name": "低于安全库存的物料", "source": "mes", "chat": ASSEMBLY, "every_minutes": 240,
            "hint": "现有库存低于安全库存的物料，按还能用几天排",
            "sql": "SELECT part AS 物料号, part_name AS 物料, on_hand AS 现有库存, safety_stock AS 安全库存, "
                   "daily_use AS 每天用量, ROUND(on_hand * 1.0 / daily_use, 1) AS 还能用天数 FROM inventory "
                   "WHERE on_hand < safety_stock ORDER BY on_hand * 1.0 / daily_use",
            "agent": "material"}],
    }
    (data / "sim_datasources.json").write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


async def run() -> None:
    """只在空库时灌一次。"""
    if await db.fetchone("SELECT 1 FROM sim_chats LIMIT 1"):
        return
    await db.execute("INSERT INTO sim_chats(chat_id, name, owner_open_id, external, sort) VALUES('oc_sim_dm', '私信（演示）', '', 0, 99)")
    for i, (chat_id, name, owner, external, members, settings) in enumerate(CHATS):
        await db.execute("INSERT INTO sim_chats(chat_id, name, owner_open_id, external, sort) VALUES(?,?,?,?,?)",
                         (chat_id, name, owner, external, i))
        for oid in members:
            n, title = PEOPLE[oid]
            await db.execute("INSERT INTO sim_members(chat_id, open_id, name, title) VALUES(?,?,?,?)",
                             (chat_id, oid, n, title))
        if chat_id.startswith("wecom:"):
            # 企业微信的机器人读不到群名和成员：当作有人 @Collie「本群叫物流仓储群」、大家都说过话（members 里有人）
            await db.execute("INSERT OR IGNORE INTO chats(chat_id, platform, name, created_at) VALUES(?, 'wecom', ?, ?)",
                             (chat_id, name, tu.now()))
            for oid in members:
                await people.remember_name(chat_id, oid, PEOPLE[oid][0])
        await people.ensure_chat(chat_id, force=True)
        await people.update_settings(chat_id, settings)
    for chat_id, role, oid in ROLES:
        await roles.assign(chat_id, role, oid, "seed")
    for uid, name, mobile in IDENTITIES:
        await identity.observe(uid, name, mobile)
    now = tu.now()
    for (chat_id, title, symptom, cause, action, equipment, part, process, keywords, ago, spent, handler) in EXPERIENCES:
        eid = await db.execute(
            "INSERT INTO experiences(chat_id, title, symptom, cause, action, equipment, part, process, keywords,"
            " duration_seconds, handler_open_id, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (chat_id, title, symptom, cause, action, equipment, part, process, keywords, spent, handler, now - ago))
        body = " ".join([title, symptom, cause, action, equipment, part, process, keywords])
        await fulltext.put("e", eid, body)

    for (chat_id, title, equipment, part, process, category, handler, reporter, ago, spent, due_in, result) in HISTORY:
        created = now - ago * 86400
        confirmed = created + 300
        resolved = confirmed + spent * 60
        closed = resolved + 1800
        await db.execute(
            "INSERT INTO tickets(chat_id, status, source, title, priority, category, equipment, part, process,"
            " assignee_open_id, reporter_open_id, due_at, result, created_at, confirmed_at, resolved_at, closed_at,"
            " updated_at, remind_state) VALUES(?, 'closed', 'chat', ?, '中', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 3)",
            (chat_id, title, category, equipment, part, process, handler, reporter, confirmed + due_in * 60, result,
             created, confirmed, resolved, closed, closed))
    # 一张超时还没结的单
    await db.execute(
        "INSERT INTO tickets(chat_id, status, source, title, detail, priority, category, equipment, assignee_open_id,"
        " reporter_open_id, due_at, created_at, confirmed_at, updated_at, remind_state)"
        " VALUES(?, 'open', 'chat', 'B 线送料机异响', '送料机运行时有异响，怀疑轴承磨损', '中', '设备', '冲压 B 线 送料机',"
        " 'ou_sim_zhao', 'ou_sim_liu', ?, ?, ?, ?, 3)",
        (STAMPING, now - 18 * 3600, now - 26 * 3600, now - 26 * 3600, now - 18 * 3600))
    # 以前给出的做法有没有被采用
    t_torque = await db.fetchone("SELECT id FROM tickets WHERE title='3 号工位扭矩扳手扭矩不稳'")
    t_slide = await db.fetchone("SELECT id FROM tickets WHERE title='540T 滑块温度报警'")
    t_burr = await db.fetchone("SELECT id FROM tickets WHERE title='右门外板修边毛刺超差'")
    e_torque = await db.fetchone("SELECT id FROM experiences WHERE title LIKE '%扭矩扳手%'")
    e_slide = await db.fetchone("SELECT id FROM experiences WHERE title LIKE '540T%'")
    e_crack = await db.fetchone("SELECT id FROM experiences WHERE title='左门内板 R 角开裂'")
    for t, e, used in ((t_torque, e_torque, 1), (t_slide, e_slide, 1), (t_burr, e_crack, 0)):
        if t and e:
            await db.execute("INSERT INTO experience_uses(ticket_id, experience_id, used, worked, note, created_at)"
                             " VALUES(?,?,?,?,?,?)", (t["id"], e["id"], used, 1 if used else None, "", now - 86400))
    # 一份已批准的标准做法（总装扭矩扳手）
    steps = ["先从设备库领备用扳手换上，保住生产", "换上后连续试拧 20 次，扭矩都在公差内再放行",
             "原扳手送计量室校准，校准不过就报废", "在设备台账登记更换和校准结果"]
    sid = await db.execute(
        "INSERT INTO standards(chat_id, title, equipment, part, process, applies, steps, checks, cautions, experience_ids,"
        " status, version, approved_by, approved_at, created_at, updated_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?, 'approved', 1, 'ou_sim_chen', ?, ?, ?)",
        (ASSEMBLY, "电动扭矩扳手扭矩不稳", "总装 3 号工位", "电动扭矩扳手", "拧紧",
         "总装拧紧工位电动扭矩扳手报扭矩不稳、忽高忽低", json.dumps(steps, ensure_ascii=False),
         json.dumps(["试拧 20 次全部在公差内"], ensure_ascii=False),
         json.dumps(["换下的扳手不要放回工位"], ensure_ascii=False), json.dumps([e_torque["id"]] if e_torque else []),
         now - 10 * 86400, now - 12 * 86400, now - 10 * 86400))
    await fulltext.put("s", sid, "电动扭矩扳手扭矩不稳 总装拧紧工位电动扭矩扳手报扭矩不稳 总装 3 号工位 电动扭矩扳手 拧紧 " + " ".join(steps))
    # 一条规矩
    did = await db.execute(
        "INSERT INTO decisions(chat_id, content, equipment, decided_by, created_at) VALUES(?,?,?,?,?)",
        (STAMPING, "模具修完必须首件复检合格，才能恢复生产", "冲压 B 线", "ou_sim_zhang", now - 20 * 86400))
    await fulltext.put("d", did, "模具修完必须首件复检合格，才能恢复生产 冲压 B 线")
    await db.execute("UPDATE decisions SET reason=?, reviewed_at=? WHERE id=?",
                     ("以前修完模直接开线，连着出了两批开裂件", now - 20 * 86400, did))
    # 设备、件号的别名：「540T」就是「冲压 B 线 540T」
    for kind, name, aliases in (("设备", "冲压 B 线 540T", ["540T", "540T 压力机", "B 线 540T"]),
                                ("设备", "冲压 B 线", ["B线", "冲压B线"]),
                                ("设备", "冲压 B 线 送料机", ["送料机", "B 线送料机"]),
                                ("件号", "左门内板", ["左前门内板"]),
                                ("客户", "西南经销商", ["西南那边", "西南区"])):
        await db.execute("INSERT OR IGNORE INTO entities(kind, name, aliases, created_at) VALUES(?,?,?,?)",
                         (kind, name, json.dumps(aliases, ensure_ascii=False), now))
    # 一篇点检规范（演示「文档接入」，真实环境是群里分享飞书文档链接后自动读）
    from .. import docs
    await docs.save(STAMPING, "sim-doc-1", "docx", "", "冲压车间模具与设备点检规范", DOC_TEXT, "ou_sim_zhang")
    await _seed_collab(now)
    # 种子里结案的历史单有的本来就没有经验记录：标成补整理过，免得 worker.recover_archives 每次清空重来都去调模型补整理
    for r in await db.fetchall("SELECT id FROM tickets t WHERE status='closed' AND NOT EXISTS "
                               "(SELECT 1 FROM experiences e WHERE e.ticket_id=t.id)"):
        await db.claim(f"archive_retry:{r['id']}")


def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False)


async def _event(tid: int, actor: str, kind: str, detail: dict, at: int) -> None:
    await db.execute("INSERT INTO ticket_events(ticket_id, actor, kind, detail, created_at) VALUES(?,?,?,?,?)",
                     (tid, actor, kind, _j(detail), at))


async def _seed_collab(now: int) -> None:
    """看板「协作」页的演示数据：一张等班长会签的单、两条走到一半的审批、何振华请假交给张建国、一张带协办人的单。
    都是写好的历史，不发卡片、不触发提醒（会签单 remind_state=4，审批步骤 reminded=true，代理 started=1）。"""
    h = 3600
    # 冲压：R 角开裂复发，处理完了，质量王强签了，等班长张建国签
    crack = await db.execute(
        "INSERT INTO tickets(chat_id, status, source, title, detail, priority, category, equipment, part, process,"
        " assignee_open_id, reporter_open_id, due_at, result, cause, created_at, confirmed_at, resolved_at, updated_at,"
        " remind_state, signoff) VALUES(?, 'resolved', 'chat', '左门内板 R 角开裂复发', '夜班首件 R 角细裂纹，已隔离 20 件',"
        " '高', '质量', '冲压 B 线', '左门内板', '拉延', 'ou_sim_li', 'ou_sim_wang', ?, ?, ?, ?, ?, ?, ?, 4, ?)",
        (STAMPING, now - 6 * h, "模具间隙重新调到 +0.05 mm，R 角抛光，首件复检合格", "模具间隙磨损变小",
         now - 9 * h, now - 9 * h + 300, now - 5 * h, now - 3 * h,
         _j([{"role": "质量", "who": ["ou_sim_wang"], "status": "signed", "by": "ou_sim_wang", "at": now - 3 * h,
              "comment": "首件复检合格"},
             {"role": "班长", "who": ["ou_sim_zhang"], "status": "pending", "by": "", "at": 0, "comment": ""}])))
    await _event(crack, "ou_sim_wang", "create", {"source": "chat"}, now - 9 * h)
    await _event(crack, "ou_sim_li", "resolve", {"result": "模具间隙重新调到 +0.05 mm，R 角抛光，首件复检合格",
                                                  "cause": "模具间隙磨损变小"}, now - 5 * h)
    await _event(crack, "bot", "signoff", {"roles": ["质量", "班长"], "who": {"质量": ["ou_sim_wang"], "班长": ["ou_sim_zhang"]},
                                           "round": 1}, now - 5 * h)
    await _event(crack, "ou_sim_wang", "sign", {"roles": ["质量"], "ok": True, "comment": "首件复检合格"}, now - 3 * h)
    # 冲压：开裂件报废，质量同意了，等主管何振华（他请假，张建国代批）
    scrap = await db.execute(
        "INSERT INTO approvals(chat_id, ticket_id, kind, title, detail, requester, steps, status, source, post_chat,"
        " created_at) VALUES(?,?,?,?,?,?,?, 'pending', 'chat', ?, ?)",
        (STAMPING, crack, "报废", "左门内板开裂件 20 件报废", "R 角开裂，返修不了", "ou_sim_li",
         _j([{"role": "质量", "who": ["ou_sim_wang"], "status": "approved", "by": "ou_sim_wang", "at": now - 5 * h,
              "comment": "确认开裂，不能返修", "since": now - 8 * h, "reminded": True},
             {"role": "主管", "who": ["ou_sim_zhang"], "proxy": {"ou_sim_zhang": ["ou_sim_he"]}, "status": "pending",
              "by": "", "at": 0, "comment": "", "since": now - 5 * h, "reminded": True}]),
         STAMPING, now - 8 * h))
    for actor, detail, at in (("ou_sim_li", {"action": "request", "chain": ["质量", "主管"]}, now - 8 * h),
                              ("ou_sim_wang", {"action": "step", "role": "质量", "ok": True, "comment": "确认开裂，不能返修"},
                               now - 5 * h)):
        await _event(crack, actor, "approval", {"approval": scrap, "kind": "报废", "title": "左门内板开裂件 20 件报废",
                                                **detail}, at)
    # 何振华去供应商现场，冲压群的事交给张建国（只管冲压群）
    day = tu.day_start(now)
    await db.execute(
        "INSERT INTO delegations(open_id, delegate, chat_id, start_at, end_at, reason, created_by, created_in, created_at,"
        " started) VALUES('ou_sim_he', 'ou_sim_zhang', ?, ?, ?, '去供应商现场', 'ou_sim_he', ?, ?, 1)",
        (STAMPING, day - 86400, day + 3 * 86400, STAMPING, day - 86400 - h))
    # 总装：M8 螺母来料问题，孙浩负责，王强、陈静协办；加急采购主管同意了，等厂长（没人担任，群主陈静代批）
    nut = await db.execute(
        "INSERT INTO tickets(chat_id, status, source, title, detail, priority, category, part, process, assignee_open_id,"
        " reporter_open_id, collaborators, due_at, created_at, confirmed_at, updated_at, remind_state)"
        " VALUES(?, 'open', 'chat', 'M8 螺母来料扭矩衰减', '新批次 M8 螺母拧紧后扭矩衰减，这批料已停用', '高', '物料', 'M8 螺母', '拧紧',"
        " 'ou_sim_sun', 'ou_sim_zhou', ?, ?, ?, ?, ?, 0)",
        (ASSEMBLY, _j(["ou_sim_wang", "ou_sim_chen"]), now + 6 * h, now - 3 * h, now - 3 * h + 120, now - 2 * h))
    await _event(nut, "ou_sim_zhou", "create", {"source": "chat"}, now - 3 * h)
    await _event(nut, "ou_sim_chen", "collab", {"add": ["ou_sim_wang", "ou_sim_chen"],
                                                "quote": "王强一起看下来料，我这边调排产"}, now - 3 * h + 600)
    buy = await db.execute(
        "INSERT INTO approvals(chat_id, ticket_id, kind, title, detail, requester, steps, status, source, post_chat,"
        " created_at) VALUES(?,?,?,?,?,?,?, 'pending', 'ask', ?, ?)",
        (ASSEMBLY, nut, "采购", "加急采购 M8 螺母 5000 件", "换另一家供应商，空运，明早到", "ou_sim_sun",
         _j([{"role": "主管", "who": ["ou_sim_he"], "status": "approved", "by": "ou_sim_he", "at": now - h,
              "comment": "同意，先走加急", "since": now - 2 * h, "reminded": False},
             {"role": "厂长", "who": ["ou_sim_chen"], "status": "pending", "by": "", "at": 0, "comment": "",
              "since": now - h, "reminded": False}]),
         ASSEMBLY, now - 2 * h))
    for actor, detail, at in (("ou_sim_sun", {"action": "request", "chain": ["主管", "厂长"]}, now - 2 * h),
                              ("ou_sim_he", {"action": "step", "role": "主管", "ok": True, "comment": "同意，先走加急"}, now - h)):
        await _event(nut, actor, "approval", {"approval": buy, "kind": "采购", "title": "加急采购 M8 螺母 5000 件",
                                              **detail}, at)
