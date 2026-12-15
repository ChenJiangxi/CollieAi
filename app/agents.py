"""岗位助手：计划、质量、设备、物料、安全五个内置助手，都能改、能停用，也能在看板上加自定义的。

所有助手共用同一套组织记忆（工单、经验、标准做法、规矩、谁懂什么），区别在三处：
- 归属：每张工单按类别、设备、件号、关键字归给一个助手（tickets.agent），一个都不合适就由 Collie 自己跟；
- 问答：@Collie 的问题先判断该哪个助手答（点名 > 提到的工单 > 关键字），助手带着自己的岗位说明回答；
- 发言身份：关于这张单的话由它来说（speaking(t)）。配了自己的飞书应用（app_id_env、app_secret_env 指向的
  环境变量都有值）就用它自己的机器人发，否则用主机器人发、卡片标题前加「质量助手 · 」（见 feishu.py「发言身份」）；
- 巡检职责（duties，见 DUTIES 和 patrol.py）：质量管规矩和质量复发，设备管设备复发和关键人，计划管交付风险，
  物料管库存监控，安全管安全类的单；每天给负责的群说一句小结；
- 归属移交：工单改了类别，归属跟着重算（reroute），换了助手由新助手在单下说一句接手；
- 知识署名：经验记下结案时跟这张单的助手，标准做法记下来源经验里最多的那个助手（knowledge_owner）；
  问答时助手先看到自己整理的知识，看板岗位助手页能看到各助手领域里的知识。

助手列表很小，启动和每次修改后读进内存（_cache），路由和发消息时直接用，不查库。
"""

import json
import logging
import os
import re

from . import bg, channels, cluster, db, feishu
from . import timeutil as tu
from .expertise import norm, same

log = logging.getLogger(__name__)

NAME_LEN = 12
MAX_KEYWORDS = 40
MAX_ITEMS = 20  # 设备、件号各最多几个
PERSONA_LEN = 600
MIN_SCORE = 2   # 至少命中一个关键字才归给助手
CATEGORY_SCORE = 10
EQUIPMENT_SCORE = 8
KEYWORD_SCORE = 2
MAX_KEYWORD_HITS = 3

# 巡检职责：key -> （名字, 管什么）。看板上每个助手勾选自己管哪几项（见 patrol.py）。
# 已有的提醒（规矩、复发、风险监控）没人管这一项时照旧由 Collie 或这张单的助手说；
# 关键人、交付风险、安全三项是新加的巡检，只在有在用的助手管它时才跑。
DUTIES = {
    "rules": ("规矩", "群里有人没按定下的规矩做时由它提醒；一条规矩一周被提醒 3 次以上，写进当天小结"),
    "quality_recurrence": ("质量复发", "同一件号或同类质量问题 30 天内第 3 次出现，由它提醒安排根治"),
    "equipment_recurrence": ("设备复发", "同一台设备 30 天内第 3 次出问题，由它提醒安排根治"),
    "key_person": ("关键人", "每天早上看一遍：某台设备、某个件号的问题七成五以上靠同一个人，提醒群负责人安排人跟学"),
    "delivery": ("交付风险", "交付、订单类的风险监控由它发；处理中的单按以往同类用时可能赶不上截止，提前提醒负责人"),
    "inventory": ("库存监控", "库存、缺料、到货类的风险监控由它发"),
    "safety": ("安全", "安全类的单半小时没人确认就催群负责人，处理中一天没进展就催负责人"),
}
WATCH_DUTIES = ("delivery", "inventory")  # 管这两项的助手分风险监控（没在配置里写 agent 的，按监控名字归）

# 内置助手。改过的以库里为准；看板「恢复默认」回到这里的写法
BUILTIN = [
    {"key": "plan", "name": "计划助手", "role": "计划", "duties": ["delivery"],
     "domains": {"categories": ["计划"], "keywords": ["交付", "交期", "排产", "计划", "订单", "产量", "欠产", "发货",
                                                    "产能", "节拍", "进度", "插单", "出货", "达成率"]},
     "persona": "负责交付和排产：订单交期、产量欠产、排产调整、插单、产线节拍。先看交付风险——哪张单、哪批货可能来不及、"
                "差多少；问到订单、产量、交期用 ask_data 查，说清数据来自哪个系统。建议要落到谁、什么时候之前。"},
    {"key": "quality", "name": "质量助手", "role": "质量", "duties": ["rules", "quality_recurrence"],
     "domains": {"categories": ["质量", "工艺"], "keywords": ["开裂", "裂纹", "毛刺", "尺寸", "超差", "不良", "返工", "报废",
                                                          "缺陷", "划伤", "变形", "检验", "首件", "客诉", "外观", "批次",
                                                          "8D", "让步", "放行", "质量", "扭矩", "合格率"]},
     "persona": "负责质量：不良、开裂、毛刺、尺寸超差、来料检验、客诉、返工报废。先讲已批准的标准做法，再讲以前的处理经验；"
                "留意是不是反复出问题、有没有违反本群的规矩。报废、放行这类要上级批准的事，提醒走审批。"},
    {"key": "equipment", "name": "设备助手", "role": "设备", "duties": ["equipment_recurrence", "key_person"],
     "domains": {"categories": ["设备"], "keywords": ["故障", "停机", "报警", "告警", "维修", "保养", "润滑", "油压",
                                                    "液压", "电机", "模具", "压力机", "机器人", "传感器", "温度",
                                                    "换模", "异响", "漏油", "导轨", "主轴", "伺服", "PLC"]},
     "persona": "负责设备：故障、停机、报警、保养、模具。先用 profile 查这台设备的档案和历史故障，讲以前怎么修的、谁修过；"
                "先保证安全再处理，停线、等备件要说清楚影响多大、要多久。"},
    {"key": "material", "name": "物料助手", "role": "物料", "duties": ["inventory"],
     "domains": {"categories": ["物料"], "keywords": ["缺料", "来料", "库存", "供应商", "到货", "备件", "物料", "领料",
                                                    "螺栓", "螺母", "采购", "断供", "仓库", "收货", "齐套", "替代料"]},
     "persona": "负责物料：缺料、来料、库存、到货、备件、供应商。先查库存和到货（ask_data），说清还能撑多久、会影响哪些单；"
                "和外部供应商有关的，注意别把内部信息说出去。"},
    {"key": "safety", "name": "安全助手", "role": "安全", "duties": ["safety"],
     "domains": {"categories": ["安全"], "keywords": ["安全", "受伤", "工伤", "隐患", "起火", "冒烟", "护栏", "防护", "劳保",
                                                    "急停", "危化", "泄漏", "触电", "烫伤", "夹手", "叉车", "消防",
                                                    "安全帽", "光栅"]},
     "persona": "负责安全：受伤、隐患、防护、劳保、危化品、消防。先提醒停下危险作业、保护现场、需要时送医，再讲以前的处理"
                "和相关规矩；安全的事不往后拖，该停线就说停线。"},
]

_cache: list[dict] = []  # 全部助手（含停用的），按 sort 排


def _env_names(key: str) -> tuple[str, str]:
    """内置助手默认从这两个环境变量读它自己的飞书应用凭据，比如 AGENT_QUALITY_APP_ID。"""
    k = re.sub(r"[^A-Za-z0-9]", "_", key).upper()
    return f"AGENT_{k}_APP_ID", f"AGENT_{k}_APP_SECRET"


def _parse(row: dict) -> dict:
    a = dict(row)
    try:
        a["domains"] = json.loads(a.get("domains") or "{}")
    except ValueError:
        a["domains"] = {}
    try:
        a["tools"] = json.loads(a.get("tools") or "[]")
    except ValueError:
        a["tools"] = []
    try:
        a["duties"] = [d for d in json.loads(a.get("duties") or "[]") if d in DUTIES]
    except ValueError:
        a["duties"] = []
    a["enabled"] = bool(a.get("enabled"))
    a["builtin"] = bool(a.get("builtin"))
    return a


async def init() -> None:
    """启动时：补上缺的内置助手、读进内存、给还没归属的旧工单补一次归属（只做一次）。"""
    for i, b in enumerate(BUILTIN):
        id_env, secret_env = _env_names(b["key"])
        await db.execute(
            "INSERT OR IGNORE INTO agents(key, name, role, domains, persona, tools, duties, app_id_env, app_secret_env,"
            " enabled, builtin, sort, updated_at) VALUES(?,?,?,?,?,?,?,?,?,1,1,?,?)",
            (b["key"], b["name"], b["role"], json.dumps(b["domains"], ensure_ascii=False), b["persona"], "[]",
             json.dumps(b["duties"]), id_env, secret_env, i, tu.now()))
        # 有巡检职责以前建的内置助手（duties 列是升级时补的空串）：补上默认职责；看板上清空过的是 "[]"，不动
        await db.execute("UPDATE agents SET duties=? WHERE key=? AND (duties IS NULL OR duties='')",
                         (json.dumps(b["duties"]), b["key"]))
    await reload()
    if not await db.kv_get("agents_backfill"):
        await backfill()
        await db.kv_set("agents_backfill", tu.now())
    if not await db.kv_get("agents_knowledge_backfill"):  # 在工单补完归属之后：经验先看来源工单归谁
        await backfill_knowledge()
        await db.kv_set("agents_knowledge_backfill", tu.now())


async def reload() -> None:
    """重读助手列表，登记发言身份。看板改了助手后调；拆成多进程时告诉别的进程也重读（cluster.changed）。"""
    await _reread()
    await cluster.changed("agents")


async def _reread() -> None:
    global _cache, _down_elsewhere
    rows = await db.fetchall("SELECT * FROM agents ORDER BY sort, key")
    if cluster.shared() and not cluster.holds_conn("feishu"):  # 长连接在别的进程上：那边记下的「用不了」也算
        got = await db.kv_get(DOWN_KEY, {})
        _down_elsewhere = {str(k): str(v) for k, v in got.items()} if isinstance(got, dict) else {}
    else:
        _down_elsewhere = {}
    _cache = [_parse(r) for r in rows]
    _register()


_down: dict[str, str] = {}      # 自己的飞书应用暂时用不了的助手 -> 原因（长连接没连上、凭据不对），先用主机器人发
_down_elsewhere: dict[str, str] = {}  # 拆成多进程时：收飞书消息的进程记下的（它的长连接断了），见 DOWN_KEY
DOWN_KEY = "agents_ws_down"
BOT_NAMES: dict[str, str] = {}  # 助手自己机器人在飞书里的名字 -> key（群里 @ 它时认出是谁）

cluster.on_change("agents", _reread)


def down_reason(key: str) -> str:
    """这个助手自己的飞书应用现在用不了的原因（空串是能用）。"""
    return _down.get(key) or _down_elsewhere.get(key, "")


def _register() -> None:
    """在用的助手登记成发言身份；配了自己飞书应用、而且应用能用的带上凭据。"""
    voices = {}
    for a in _cache:
        if not a["enabled"]:
            continue
        app_id, secret = app_credentials(a)
        ok = bool(app_id and secret) and not down_reason(a["key"])
        voices[a["key"]] = feishu.Voice(a["key"], a["name"], app_id if ok else "", secret if ok else "")
    feishu.VOICES.clear()
    feishu.VOICES.update(voices)
    feishu.OWN_APPS.clear()
    feishu.OWN_APPS.update({v.key: v for v in own_apps()})


def app_down(key: str, why: str) -> None:
    """它自己的飞书应用用不了（长连接断了，按钮回调收不到）：先改用主机器人替它说话。"""
    if key not in _down:
        log.warning("岗位助手 %s 自己的飞书应用暂时用不了（%s），先用主机器人发", name_of(key) or key, why)
    _down[key] = why
    _register()
    _share_down()


def app_up(key: str) -> None:
    if _down.pop(key, None) is not None:
        log.info("岗位助手 %s 自己的飞书应用恢复了", name_of(key) or key)
        _register()
        _share_down()


def _share_down() -> None:
    """拆成多进程时：长连接断了、恢复了是收飞书消息的进程看到的，记进库，别的进程（worker 发提醒、web）也改用主机器人发。
    长连接的回调线程里调的，写库放到后台。"""
    if not (cluster.shared() and cluster.holds_conn("feishu")):
        return

    bg.spawn(publish_down(), "agents_down")


async def publish_down() -> None:
    """把这个进程（收飞书消息的）看到的「哪些助手自己的应用用不了」记进库：接手飞书长连接时调一次，盖掉上一个进程留下的。"""
    global _down_elsewhere
    if cluster.shared() and cluster.holds_conn("feishu"):
        _down_elsewhere = {}  # 启动时（还没接手）读进来的是上一个进程留下的，以这个进程为准
        _register()
        await db.kv_set(DOWN_KEY, dict(_down))
        await cluster.changed("agents")


def own_apps() -> list[feishu.Voice]:
    """配了自己飞书应用的在用助手（不管现在连没连上），长连接要给它们各开一条收按钮回调。"""
    out = []
    for a in enabled():
        app_id, secret = app_credentials(a)
        if app_id and secret:
            out.append(feishu.Voice(a["key"], a["name"], app_id, secret))
    return out


async def probe_apps() -> None:
    """启动时查一遍各助手自己的应用：凭据对不对、机器人开没开，记下机器人名字（群里 @ 它时认人）。"""
    BOT_NAMES.clear()
    for v in own_apps():
        try:
            info = await feishu.bot_info(app=v)
        except channels.ChannelError as e:
            app_down(v.key, f"拿不到机器人信息：{e.code} {e.msg}")
            continue
        if info.get("app_name"):
            BOT_NAMES[info["app_name"]] = v.key
        if info.get("activate_status") not in (None, 2):
            log.warning("岗位助手 %s 的机器人状态是 %s（2 才是启用），用不了时会自动改用主机器人发",
                        v.name, info.get("activate_status"))
        log.info("岗位助手 %s 用自己的机器人「%s」发言", v.name, info.get("app_name") or v.app_id)


def mentioned(mentions: list[dict]) -> str:
    """群消息里 @ 了哪个岗位助手（它自己的机器人，按名字认；也认 @ 助手名字本身）。没有返回空串。"""
    for m in mentions or []:
        name = (m.get("name") or "").strip()
        if name in BOT_NAMES and (a := get(BOT_NAMES[name])) and a["enabled"]:
            return a["key"]
        a = next((x for x in enabled() if x["name"] == name), None)
        if a:
            return a["key"]
    return ""


def app_credentials(a: dict) -> tuple[str, str]:
    """（App ID, App Secret），没配是空串。值只在这里读，不写进库、不显示。"""
    return (os.environ.get(a.get("app_id_env") or "", "").strip() if a.get("app_id_env") else "",
            os.environ.get(a.get("app_secret_env") or "", "").strip() if a.get("app_secret_env") else "")


def app_state(a: dict) -> str:
    """看板和体检显示用：none 没配环境变量名；missing 配了变量名但没值；partial 只有一个有值；ready 两个都有。"""
    if not a.get("app_id_env") and not a.get("app_secret_env"):
        return "none"
    app_id, secret = app_credentials(a)
    if app_id and secret:
        return "ready"
    return "partial" if app_id or secret else "missing"


def all_agents() -> list[dict]:
    return list(_cache)


def enabled() -> list[dict]:
    return [a for a in _cache if a["enabled"]]


def get(key: str) -> dict | None:
    return next((a for a in _cache if a["key"] == key), None) if key else None


def name_of(key: str) -> str:
    """助手名字；没有归属或助手已删除返回空串（显示成 Collie 的由调用方决定）。"""
    a = get(key)
    return a["name"] if a else ""


def duty_holders(duty: str) -> list[dict]:
    """管这项巡检的在用助手（按看板顺序）。"""
    return [a for a in enabled() if duty in (a.get("duties") or [])]


def duty_owner(duty: str) -> str:
    """管这项巡检的助手 key；有好几个时取看板上排在前面的；没人管返回空串。"""
    h = duty_holders(duty)
    return h[0]["key"] if h else ""


def recurrence_speaker(t: dict, kind: str) -> str:
    """复发提醒由谁说：这张单的助手管复发就它说；否则设备反复出问题找管设备复发的，件号找管质量复发的；
    都没人管还是这张单的助手（停用了就是 Collie）。"""
    own = get(t.get("agent") or "")
    if own and own["enabled"] and {"quality_recurrence", "equipment_recurrence"} & set(own.get("duties") or []):
        return own["key"]
    key = duty_owner("equipment_recurrence" if kind == "equipment" else "quality_recurrence")
    return key or (own["key"] if own and own["enabled"] else "")


def watch_owner(w: dict) -> str:
    """风险监控由谁发：配置里写了 "agent" 就是它（停用了就是 Collie）；没写的在管交付风险、库存监控的助手里
    按监控名字和说明归（「本周交付风险」归计划，「低于安全库存的物料」归物料）；都不沾由 Collie 发。"""
    if w.get("agent"):
        a = get(str(w["agent"]))
        return a["key"] if a and a["enabled"] else ""
    holders = {a["key"] for d in WATCH_DUTIES for a in duty_holders(d)}
    for _, a in ranking(title=str(w.get("name") or ""), detail=str(w.get("hint") or "")):
        if a["key"] in holders:
            return a["key"]
    return ""


def duty_names(a: dict) -> list[str]:
    return [DUTIES[d][0] for d in a.get("duties") or [] if d in DUTIES]


def speaking(t: dict | None):
    """with agents.speaking(t): 这段里关于这张单发的消息由它的岗位助手说（停用了就是 Collie 说）。"""
    key = (t or {}).get("agent") or ""
    return channels.speaking_as(key if (a := get(key)) and a["enabled"] else "")


# ---------- 归属 ----------

def _score(a: dict, category: str, text: str, equipment: str, part: str) -> int:
    d = a.get("domains") or {}
    s = 0
    if category and category in (d.get("categories") or []):
        s += CATEGORY_SCORE
    hits = sum(1 for k in d.get("keywords") or [] if k and norm(k) in text)
    s += min(hits, MAX_KEYWORD_HITS) * KEYWORD_SCORE
    if equipment and any(same(equipment, x) for x in d.get("equipment") or []):
        s += EQUIPMENT_SCORE
    if part and any(x and norm(part).startswith(norm(x)) for x in d.get("parts") or []):
        s += EQUIPMENT_SCORE
    return s


def ranking(category: str = "", title: str = "", detail: str = "", equipment: str = "", part: str = "",
            process: str = "") -> list[tuple[int, dict]]:
    """在用的助手按和这件事的相关程度排（只列够格的，分数从高到低）。第 22 项会商用它找「命中两个以上」。"""
    text = norm(" ".join(x for x in (title, detail, equipment, part, process) if x))
    scored = [(_score(a, category or "", text, equipment or "", part or ""), a) for a in enabled()]
    return sorted([x for x in scored if x[0] >= MIN_SCORE], key=lambda x: -x[0])


def route(category: str = "", title: str = "", detail: str = "", equipment: str = "", part: str = "",
          process: str = "") -> str:
    """这件事归哪个助手（key）；都不够格返回空串，由 Collie 自己跟。同分时排在前面的优先（看板上的顺序）。"""
    r = ranking(category, title, detail, equipment, part, process)
    return r[0][1]["key"] if r else ""


def route_ticket(t: dict) -> str:
    return route(t.get("category") or "", t.get("title") or "", t.get("detail") or "", t.get("equipment") or "",
                 t.get("part") or "", t.get("process") or "")


def reroute(t: dict, changes: dict) -> str:
    """工单改了类别以后该归谁（tickets.update 调）：按改后的内容重新算；原来的助手还在用、而且和第一名同分就不换，
    免得同分的两个助手来回交接。返回新归属（可能和原来一样；空串是 Collie 自己跟）。"""
    m = {**t, **changes}
    r = ranking(m.get("category") or "", m.get("title") or "", m.get("detail") or "", m.get("equipment") or "",
                m.get("part") or "", m.get("process") or "")
    if not r:
        return ""
    old = t.get("agent") or ""
    if old and any(a["key"] == old and n == r[0][0] for n, a in r):
        return old
    return r[0][1]["key"]


def route_question(text: str, ticket_agents: list[str] | None = None, named: str = "") -> str:
    """@Collie 的问题该哪个助手答：
    1. 点名（@ 了助手自己的机器人，或者话里写了「质量助手」）；
    2. 话里提到的工单（「#12 怎么样了」）归哪个助手；
    3. 关键字：得分最高的只有一个才交给它；一个都不沾或者打平，Collie 自己答。"""
    if named and (a := get(named)) and a["enabled"]:
        return named
    for a in enabled():
        if a["name"] and a["name"] in (text or ""):
            return a["key"]
    owners = [k for k in dict.fromkeys(ticket_agents or []) if k and (a := get(k)) and a["enabled"]]
    if len(owners) == 1:
        return owners[0]
    if owners:
        return ""
    r = ranking(title=text or "")
    if not r or (len(r) > 1 and r[0][0] == r[1][0]):
        return ""
    return r[0][1]["key"]


async def backfill() -> int:
    """给还没归属的工单补一次归属（升级到有岗位助手的版本后第一次启动，或演示种子写完以后）。"""
    rows = await db.fetchall("SELECT * FROM tickets WHERE agent='' OR agent IS NULL")
    n = 0
    for t in rows:
        key = route_ticket(t)
        if key:
            n += await db.update("UPDATE tickets SET agent=? WHERE id=? AND (agent='' OR agent IS NULL)", (key, t["id"]))
    if n:
        log.info("给 %s 张旧工单补上了岗位助手归属", n)
    return n


# ---------- 知识署名 ----------

def route_experience(e: dict) -> str:
    """一条经验按内容归哪个助手（没有来源工单、或来源工单没归属的旧经验补署名时用）。"""
    detail = " ".join(str(e.get(k) or "") for k in ("symptom", "cause", "action", "keywords"))
    return route("", e.get("title") or "", detail, e.get("equipment") or "", e.get("part") or "", e.get("process") or "")


def knowledge_owner(source_agents: list[str], title: str = "", detail: str = "", equipment: str = "", part: str = "",
                    process: str = "") -> str:
    """一份标准做法归哪个助手整理：来源经验里署名最多的在用助手；几个助手一样多时，按标准做法的内容在它们里面挑；
    来源经验都没有署名（或助手都停用了），按内容归。"""
    count: dict[str, int] = {}
    for k in source_agents:
        if k and (a := get(k)) and a["enabled"]:
            count[k] = count.get(k, 0) + 1
    ranked = [a["key"] for _, a in ranking(title=title, detail=detail, equipment=equipment, part=part, process=process)]
    if not count:
        return ranked[0] if ranked else ""
    top = max(count.values())
    best = [k for k, n in count.items() if n == top]
    if len(best) == 1:
        return best[0]
    return next((k for k in ranked if k in best), next(a["key"] for a in _cache if a["key"] in best))


async def standard_owner(s: dict) -> str:
    """一份标准做法（standards 的一行，或起草时拼的同样字段）归哪个助手整理。"""
    try:
        ids = [int(x) for x in json.loads(s.get("experience_ids") or "[]")]
    except (ValueError, TypeError):
        ids = []
    rows = await db.fetchall(f"SELECT agent FROM experiences WHERE id IN ({','.join('?' * len(ids))})", ids) if ids else []
    try:
        steps = " ".join(json.loads(s.get("steps") or "[]"))
    except (ValueError, TypeError):
        steps = ""
    return knowledge_owner([r["agent"] or "" for r in rows], s.get("title") or "", f"{s.get('applies') or ''} {steps}",
                           s.get("equipment") or "", s.get("part") or "", s.get("process") or "")


async def backfill_knowledge() -> int:
    """升级到有知识署名的版本后第一次启动：给没署名的经验和标准做法补上（经验按来源工单的归属，来源工单没归属的
    按经验内容；标准做法按来源经验）。之后新整理的在整理时就记上。"""
    n = 0
    rows = await db.fetchall("SELECT e.*, t.agent AS ticket_agent FROM experiences e LEFT JOIN tickets t "
                             "ON t.id=e.ticket_id WHERE e.agent='' OR e.agent IS NULL")
    for e in rows:
        key = e.get("ticket_agent") or route_experience(e)
        if key:
            n += await db.update("UPDATE experiences SET agent=? WHERE id=? AND (agent='' OR agent IS NULL)", (key, e["id"]))
    for s in await db.fetchall("SELECT * FROM standards WHERE agent='' OR agent IS NULL"):
        key = await standard_owner(s)
        if key:
            n += await db.update("UPDATE standards SET agent=? WHERE id=? AND (agent='' OR agent IS NULL)", (key, s["id"]))
    if n:
        log.info("给 %s 条旧经验和标准做法补上了整理它的岗位助手", n)
    return n


# ---------- 问答 ----------

def persona_prompt(a: dict | None) -> str:
    """问答系统提示里的岗位说明；Collie 自己答时列出团队里有哪些助手。"""
    if a:
        role = f"（岗位：{a['role']}）" if a.get("role") else ""
        duty = f"你每天主动巡检：{'、'.join(duty_names(a))}。" if a.get("duties") else ""
        return (f"你是 Collie 团队里的「{a['name']}」{role}。{a.get('persona') or ''}{duty}\n"
                f"其他领域的问题也照样回答（大家共用同一套工单和经验记录），需要时说明该找哪个助手或哪位同事。")
    team = [x["name"] for x in enabled()]
    return (f"团队里还有岗位助手：{'、'.join(team)}，工单按领域归它们跟进；你负责其余的事和整体协调。" if team else "")


# ---------- 修改（看板） ----------

def _words(v, limit: int, length: int = 20) -> list[str]:
    if isinstance(v, str):
        v = re.split(r"[,，、;；\n]+", v)
    out = []
    for x in v or []:
        x = str(x).strip()[:length]
        if x and x not in out:
            out.append(x)
    return out[:limit]


def clean(fields: dict) -> tuple[dict, str]:
    """校验看板提交的助手设置。返回（要写的列, 错误）。"""
    out: dict = {}
    if "name" in fields:
        name = str(fields.get("name") or "").strip()[:NAME_LEN]
        if not name:
            return {}, "名字不能为空"
        out["name"] = name
    if "role" in fields:
        out["role"] = str(fields.get("role") or "").strip()[:NAME_LEN]
    if "persona" in fields:
        out["persona"] = str(fields.get("persona") or "").strip()[:PERSONA_LEN]
    if "domains" in fields:
        d = fields.get("domains") or {}
        if not isinstance(d, dict):
            return {}, "归属规则格式不对"
        out["domains"] = json.dumps({"categories": _words(d.get("categories"), 10, NAME_LEN),
                                     "keywords": _words(d.get("keywords"), MAX_KEYWORDS),
                                     "equipment": _words(d.get("equipment"), MAX_ITEMS, 40),
                                     "parts": _words(d.get("parts"), MAX_ITEMS, 40)}, ensure_ascii=False)
    if "tools" in fields:
        out["tools"] = json.dumps(_words(fields.get("tools"), 60, 40))
    if "duties" in fields:
        v = fields.get("duties") or []
        if not isinstance(v, list) or any(str(x) not in DUTIES for x in v):
            return {}, "巡检职责只能从这几项里选：" + "、".join(n for n, _ in DUTIES.values())
        out["duties"] = json.dumps([d for d in DUTIES if d in {str(x) for x in v}])  # 按目录顺序存
    for col in ("app_id_env", "app_secret_env"):
        if col in fields:
            v = str(fields.get(col) or "").strip()
            if v and not re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", v):
                return {}, "环境变量名只能用大写字母、数字和下划线（比如 AGENT_QUALITY_APP_ID）"
            out[col] = v
    if "enabled" in fields:
        out["enabled"] = 1 if fields.get("enabled") else 0
    return out, ""


async def update(key: str, fields: dict, actor: str) -> tuple[bool, str]:
    a = get(key)
    if not a:
        return False, "没有这个助手"
    cols, err = clean(fields)
    if err:
        return False, err
    if "name" in cols and any(x["name"] == cols["name"] and x["key"] != key for x in _cache):
        return False, f"已经有叫「{cols['name']}」的助手了"
    if not cols:
        return True, "没有改动"
    sets = ", ".join(f"{c}=?" for c in cols)
    await db.execute(f"UPDATE agents SET {sets}, updated_by=?, updated_at=? WHERE key=?",
                     (*cols.values(), actor, tu.now(), key))
    await reload()
    return True, "已保存" + ("，已停用：它跟的单改由 Collie 发言，新单不再归它" if cols.get("enabled") == 0 else "")


async def add(fields: dict, actor: str) -> tuple[bool, str, str]:
    """加一个自定义助手（比如「工艺助手」），返回（是否成功, 说明, key）。"""
    cols, err = clean({"enabled": True, **fields})
    if err:
        return False, err, ""
    if not cols.get("name"):
        return False, "名字不能为空", ""
    if any(x["name"] == cols["name"] for x in _cache):
        return False, f"已经有叫「{cols['name']}」的助手了", ""
    n = 1 + max([int(m.group(1)) for x in _cache if (m := re.fullmatch(r"custom(\d+)", x["key"]))] or [0])
    key = f"custom{n}"
    id_env, secret_env = _env_names(key)
    cols.setdefault("app_id_env", id_env)
    cols.setdefault("app_secret_env", secret_env)
    cols.setdefault("domains", json.dumps({"categories": [], "keywords": [], "equipment": [], "parts": []}))
    cols.setdefault("duties", "[]")
    sort = 1 + max([x.get("sort") or 0 for x in _cache] or [0])
    names = ", ".join(cols)
    await db.execute(f"INSERT INTO agents(key, {names}, builtin, sort, updated_by, updated_at) "
                     f"VALUES(?, {', '.join('?' * len(cols))}, 0, ?, ?, ?)",
                     (key, *cols.values(), sort, actor, tu.now()))
    await reload()
    return True, f"已加「{cols['name']}」", key


async def remove(key: str, actor: str) -> tuple[bool, str]:
    """删自定义助手（内置的只能停用）。它跟的单改回 Collie 自己跟。"""
    a = get(key)
    if not a:
        return False, "没有这个助手"
    if a["builtin"]:
        return False, "内置助手不能删，可以停用"
    await db.execute("DELETE FROM agents WHERE key=?", (key,))
    n = await db.update("UPDATE tickets SET agent='' WHERE agent=? AND status IN ('draft','open','resolved')", (key,))
    log.info("%s 删了岗位助手 %s，%s 张在办的单改回 Collie", actor, key, n)
    await reload()
    return True, f"已删「{a['name']}」" + (f"，它在跟的 {n} 张单改由 Collie 跟" if n else "")


async def reset(key: str, actor: str) -> tuple[bool, str]:
    """内置助手恢复默认的名字、岗位、归属规则、巡检职责和说明（停用状态和飞书应用的变量名不动）。"""
    b = next((x for x in BUILTIN if x["key"] == key), None)
    if not b:
        return False, "只有内置助手能恢复默认"
    await db.execute("UPDATE agents SET name=?, role=?, domains=?, persona=?, tools='[]', duties=?, updated_by=?, "
                     "updated_at=? WHERE key=?", (b["name"], b["role"], json.dumps(b["domains"], ensure_ascii=False),
                                                  b["persona"], json.dumps(b["duties"]), actor, tu.now(), key))
    await reload()
    return True, f"「{b['name']}」已恢复默认"


def builtin_default(key: str) -> dict | None:
    return next((x for x in BUILTIN if x["key"] == key), None)
