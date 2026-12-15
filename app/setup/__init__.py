"""配置向导（/setup）：第一次部署不用改环境变量，在网页上选平台、填凭据、一键测通，保存后服务自己重启接上平台。

- 凭据存哪：表 config_values，值用主密钥加密（app/vault.py）。启动连上库以后 load() 解密，叠到配置上（config.use_stored）；
  同一项环境变量（含 .env）里设了的以环境变量为准，向导里显示「环境变量里设了」、改不了。只认 FIELDS 里列的这些项。
- 谁能进：还没走完向导（kv setup_done 没记）时凭设置码进：服务启动时（还没配平台，或者还没有全局管理员）把设置码打在
  日志里，也可以 python -m app.setup code 现发一个；用一次就作废，换来 12 小时的会话 cookie（用主密钥派生的密钥签名，
  重启、改凭据都不失效）。正常运行时全局管理员用看板登录进。走完向导以后只有全局管理员能进（服务回到设置模式时除外）；
  全局管理员都登录不了时 python -m app.setup reopen 重新打开。
- 设置模式：飞书凭据没配（只看环境变量和库里存的），或者向导存的配置有错、飞书拒了向导存的凭据，main 不连平台，
  只开 /setup 和 /healthz，等向导保存。保存后 request_restart()：收尾以后用同样的命令行原地重启进程（os.execv，进程号不变，
  Docker、systemd 看不出来）。拆成几个进程时别的进程看到 kv config_saved 变了也各自重启。
- 一键测通：在子进程里跑体检（app/doctor 各节的 check_*，Report(echo=False) 收集结果），子进程用填的值，
  不碰正在跑的服务的 token、连接（见 checks.py）。
- 接上平台以后（正常运行时）还有几步：权限和事件逐项打勾、上线的群、导入通讯录、全局管理员（见 onboard.py），
  最后「试一下」：往选的群发欢迎卡片、看按钮和收消息通不通、出没出待确认卡片，点「完成」记 setup_done（见 first.py）。
  全局管理员不是密钥：明文存在 kv（ADMINS_KEY），启动时和解密的配置一起叠上（环境变量 ADMIN_OPEN_IDS 优先），
  改了马上生效、不重启，也不用主密钥（拆成几个进程、各自的 data 目录时不会因为它多出一个解不开的主密钥）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from dataclasses import dataclass
from typing import Callable

from .. import cluster, config, db, vault
from ..config import get_settings
from ..preflight import FEISHU_DOMAINS

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Field:
    name: str          # 环境变量名，也是 config_values 里的名字
    group: str         # feishu / dingtalk / wecom / llm / general
    label: str
    secret: bool = False
    hint: str = ""
    aliases: tuple[str, ...] = ()  # 读配置时也认的旧名字（环境变量里设了旧名字也算设了）
    default: str = ""
    mode: str = ""     # 企业微信：ws（长连接）、callback（回调）、app（自建应用，可选）
    optional: bool = False


GROUPS = {"feishu": "飞书", "dingtalk": "钉钉", "wecom": "企业微信", "llm": "模型", "general": "基本设置"}
PLATFORM_GROUPS = ("feishu", "dingtalk", "wecom")
FIELDS: tuple[Field, ...] = (
    Field("FEISHU_APP_ID", "feishu", "App ID", hint="飞书开放平台 → 企业自建应用 →「凭证与基础信息」，cli_ 开头"),
    Field("FEISHU_APP_SECRET", "feishu", "App Secret", secret=True, hint="同一页的 App Secret"),
    Field("FEISHU_DOMAIN", "feishu", "开放平台地址", default="https://open.feishu.cn", optional=True,
          hint="国内飞书不用填；海外 Lark 填 https://open.larksuite.com"),
    Field("DINGTALK_CLIENT_ID", "dingtalk", "Client ID", aliases=("DINGTALK_APP_KEY",),
          hint="钉钉开发者后台 → 企业内部应用 →「凭证与基础信息」，原来叫 AppKey"),
    Field("DINGTALK_CLIENT_SECRET", "dingtalk", "Client Secret", secret=True, aliases=("DINGTALK_APP_SECRET",),
          hint="同一页的 Client Secret，原来叫 AppSecret"),
    Field("DINGTALK_ROBOT_CODE", "dingtalk", "机器人编码", optional=True, hint="不填就是 Client ID，一般不用填"),
    Field("WECOM_BOT_ID", "wecom", "BotID", mode="ws", hint="智能机器人开「API 模式」、接收方式选「长连接」后给的 BotID"),
    Field("WECOM_BOT_SECRET", "wecom", "Secret", secret=True, mode="ws", hint="同一处给的长连接 Secret"),
    Field("WECOM_TOKEN", "wecom", "Token", secret=True, mode="callback",
          hint="接收方式选「回调」时随机生成的 Token；回调地址填 对外地址/wecom/callback"),
    Field("WECOM_ENCODING_AES_KEY", "wecom", "EncodingAESKey", secret=True, mode="callback", hint="同一处随机生成的 43 位串"),
    Field("WECOM_CORP_ID", "wecom", "企业 ID", mode="app", optional=True,
          hint="可选：配了自建应用才能查到群里的人叫什么。「我的企业 → 企业信息」里的企业 ID"),
    Field("WECOM_APP_SECRET", "wecom", "自建应用 Secret", secret=True, mode="app", optional=True,
          hint="自建应用的 Secret；应用的可见范围要包含群里的人"),
    Field("LLM_BASE_URL", "llm", "接口地址", aliases=("DEEPSEEK_BASE_URL",), default="https://api.deepseek.com",
          optional=True, hint="OpenAI 兼容的接口，写到 /chat/completions 的上一级；用 DeepSeek 不用填"),
    Field("LLM_API_KEY", "llm", "API Key", secret=True, aliases=("DEEPSEEK_API_KEY",), optional=True,
          hint="不填也能启动：群聊识别、@ 问答、整理经验这些靠模型的功能先关掉"),
    Field("LLM_MODEL", "llm", "模型名", default="deepseek-chat", optional=True, hint="要支持 JSON 输出和工具调用"),
    Field("BOT_NAME", "general", "机器人名字", default="Collie", optional=True,
          hint="和平台后台里机器人的名字一样（群里 @ 的就是它）"),
    Field("PUBLIC_BASE_URL", "general", "对外地址", optional=True,
          hint="大家访问看板的地址，比如 https://collie.example.com；看板的飞书登录、企业微信回调要用"),
)
BY_NAME = {f.name: f for f in FIELDS}
MAX_LEN = 2000

# 设置码
CODE_KEY = "setup_code"
CODE_TTL = 24 * 3600
_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 去掉了容易看混的 I、L、O、0、1
# 会话 cookie
COOKIE = "collie_setup"
SESSION_TTL = 12 * 3600
DONE_KEY = "setup_done"      # 向导走完的时刻；记了以后设置码、设置码会话都不再管用
GEN_KEY = "setup_gen"        # 加一就让发出去的设置码会话全部作废
SAVED_KEY = "config_saved"   # 每次保存记一下：设置模式里的别的进程看到它变了就重启
CHECK_KEY = "vault_check"    # 主密钥指纹

# 这个进程现在的状态：setup 是不是在设置模式；problems 是进设置模式的原因（向导页上显示）；boot 每次启动不一样，
# 页面靠它知道重启完了
STATE: dict = {"setup": False, "problems": [], "boot": secrets.token_hex(4)}
_restart: dict = {"want": False, "stop": None}


# ---------- 读、存 ----------

def env_value(f: Field) -> str:
    for n in (f.name, *f.aliases):
        v = (os.environ.get(n) or "").strip()
        if v:
            return v
    return ""


async def read_stored() -> dict[str, str]:
    """库里存的（解密后）。解不开抛 vault.VaultError。"""
    rows = await db.fetchall("SELECT name, value FROM config_values ORDER BY name")
    if not rows:
        return {}
    vault.key()
    check = await db.kv_get(CHECK_KEY)
    if check and check != vault.check_value():
        raise vault.VaultError("主密钥和存凭据时用的不是同一个")
    return {r["name"]: vault.decrypt(r["name"], r["value"]) for r in rows if r["name"] in BY_NAME}


async def load() -> str:
    """启动连上库以后调：解密库里存的配置叠到配置上。出问题返回原因（启动就停在这），没问题返回空串。"""
    try:
        values = await read_stored()
    except vault.VaultError as e:
        n = (await db.fetchone("SELECT COUNT(*) AS n FROM config_values") or {}).get("n") or 0
        return (f"库里存着配置向导填的 {n} 项配置，但{e}。主密钥要和存的时候是同一个（{vault.KEY_FILE}，"
                f"或者环境变量 {vault.ENV}），拆成几个进程、换了机器时要一起带过去；确定丢了就运行 "
                "python -m app.setup clear 清掉库里存的配置，再用配置向导重新填")
    config.use_stored(_with_admins(values, await stored_admins()))
    if values:
        shadowed = [n for n in values if env_value(BY_NAME[n])]
        log.info("配置向导存的配置：%s 项%s", len(values),
                 f"（{'、'.join(shadowed)} 环境变量里也设了，以环境变量为准）" if shadowed else "")
    return ""


def load_readonly() -> tuple[str, str]:
    """体检这类命令行工具用：只读地取库里存的配置叠上（不建表、不改库）。返回（ok/fail/空, 说明）；没存过返回两个空串。"""
    try:
        con = db.readonly(dicts=True)
    except (ImportError, *db.errors()) as e:  # PostgreSQL 驱动没装：体检后面「数据库」一节会说
        return "fail", f"读不了库（{e.__class__.__name__}），配置向导存的配置没取到"
    if con is None:
        return "", ""
    try:
        adm = con.execute(f"SELECT value FROM kv WHERE key='{ADMINS_KEY}'").fetchone()
        admins = json.loads(dict(adm)["value"]) if adm else ""
        admins = admins if isinstance(admins, str) else ""
        rows = [dict(r) for r in con.execute("SELECT name, value FROM config_values").fetchall()]
        chk = con.execute(f"SELECT value FROM kv WHERE key='{CHECK_KEY}'").fetchone()
    except db.errors():
        return "", ""  # 旧库还没有这张表
    except ValueError:
        admins, rows, chk = "", [], None
    finally:
        con.close()
    if not rows:
        if admins:
            config.use_stored(_with_admins({}, admins))
        return "", ""
    try:
        vault.key()
        if chk and json.loads(dict(chk)["value"]) != vault.check_value():
            raise vault.VaultError("主密钥和存凭据时用的不是同一个")
        values = {r["name"]: vault.decrypt(r["name"], r["value"]) for r in rows if r["name"] in BY_NAME}
    except vault.VaultError as e:
        return "fail", f"库里存着 {len(rows)} 项，但{e}；服务会拒绝启动"
    config.use_stored(_with_admins(values, admins))
    shadowed = [n for n in values if env_value(BY_NAME[n])]
    return "ok", (f"{len(values)} 项（{vault.source()} 解密）"
                  + (f"，其中 {'、'.join(shadowed)} 环境变量里也设了，以环境变量为准" if shadowed else ""))


def platform_ready() -> bool:
    """飞书凭据有了（环境变量或向导存的）：能按正常模式启动。"""
    s = get_settings()
    return bool(s.feishu_app_id and s.feishu_app_secret)


def stored_any() -> bool:
    return bool(config.stored())


def is_stored(name: str) -> bool:
    """这一项现在用的是向导存的值（环境变量里没设）。"""
    f = BY_NAME.get(name)
    return bool(f and not env_value(f) and config.stored().get(name))


def merge(current: dict[str, str], platforms: set[str], wecom_mode: str, values: dict, clear: set[str]) -> dict[str, str]:
    """按向导提交的内容算出保存后库里该有的配置：没选的平台、企业微信没选的接收方式、环境变量里设了的都不存；
    密钥留空表示不改，不是密钥的留空表示用默认值；clear 里的密钥清掉。"""
    out = dict(current)
    for f in FIELDS:
        if (f.group in PLATFORM_GROUPS and f.group not in platforms and f.group != "feishu") \
                or (f.group == "wecom" and f.mode in ("ws", "callback") and f.mode != wecom_mode) \
                or env_value(f) or f.name in clear:
            out.pop(f.name, None)
            continue
        v = values.get(f.name)
        v = v.strip() if isinstance(v, str) else ""
        if v:
            out[f.name] = v
        elif not f.secret:
            out.pop(f.name, None)
    return out


URLS = ("FEISHU_DOMAIN", "LLM_BASE_URL", "PUBLIC_BASE_URL")


def bad_values(values: dict[str, str]) -> list[str]:
    """填的值本身不像样的：太长、带换行和控制字符、地址不是 http(s):// 开头。"""
    out = []
    for name, v in values.items():
        f = BY_NAME[name]
        where = GROUPS.get(f.group, "")
        if len(v) > MAX_LEN:
            out.append(f"{where}的「{f.label}」太长")
        elif any(ord(c) < 32 or ord(c) == 127 or c in "\u0085\u2028\u2029" for c in v):
            out.append(f"{where}的「{f.label}」里有换行或看不见的字符，重新复制一下")
        elif name in URLS and not v.startswith(("https://", "http://")):
            out.append(f"{where}的「{f.label}」要以 https:// 或 http:// 开头")
        elif name == "FEISHU_DOMAIN" and v.rstrip("/") not in FEISHU_DOMAINS:
            # 只收官方的两个：填别的地址点「测一下」，App Secret 会被发到那个地址去（私有化部署的飞书用环境变量设）
            out.append(f"飞书的「{f.label}」只能填 {' 或 '.join(FEISHU_DOMAINS)}（私有化部署的飞书在环境变量里设 FEISHU_DOMAIN）")
    return out


async def write(new: dict[str, str], by: str) -> None:
    """存进库（加密）。和库里已有的比，删掉不要的、改了的重新加密。"""
    vault.key(create=True)
    check = await db.kv_get(CHECK_KEY)
    if check and check != vault.check_value():
        raise vault.VaultError("主密钥和库里已经存的凭据用的不是同一个，先用 python -m app.setup clear 清掉旧的")
    if not check:
        await db.kv_set(CHECK_KEY, vault.check_value())
    old = await read_stored()
    now = int(time.time())
    for name in old.keys() - new.keys():
        await db.execute("DELETE FROM config_values WHERE name=?", (name,))
    for name, v in new.items():
        if old.get(name) == v:
            continue
        await db.execute("INSERT INTO config_values(name, value, updated_at, updated_by) VALUES(?, ?, ?, ?) "
                         "ON CONFLICT(name) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, "
                         "updated_by=excluded.updated_by", (name, vault.encrypt(name, v), now, by[:100]))
    changed = sorted((old.keys() ^ new.keys()) | {n for n in new if old.get(n) != new[n]})
    log.info("配置向导保存：%s 改了 %s", by, "、".join(changed) or "没有改动")
    await db.kv_set(SAVED_KEY, f"{STATE['boot']}:{time.time_ns()}")


ADMINS_KEY = "setup_admins"  # 向导里选的全局管理员（open_id，逗号分隔）


async def stored_admins() -> str:
    v = await db.kv_get(ADMINS_KEY, "")
    return v if isinstance(v, str) else ""


def _with_admins(values: dict[str, str], admins: str) -> dict[str, str]:
    return {**values, "ADMIN_OPEN_IDS": admins} if admins else dict(values)


async def save_admins(value: str, by: str) -> None:
    """存向导里选的全局管理员：马上用上（不重启），拆成几个进程时别的进程跟着重读。"""
    await db.kv_set(ADMINS_KEY, value)
    _apply_admins(value)
    log.info("配置向导保存：%s 改了全局管理员（%s 人）", by, len([x for x in value.split(",") if x]))
    await cluster.changed(ADMINS_KEY)


def _apply_admins(value: str) -> None:
    cur = config.stored()
    cur.pop("ADMIN_OPEN_IDS", None)
    config.use_stored(_with_admins(cur, value))


async def _reload_admins() -> None:
    _apply_admins(await stored_admins())


cluster.on_change(ADMINS_KEY, _reload_admins)


async def clear_all() -> int:
    """清掉库里存的全部配置和主密钥指纹（主密钥丢了以后重填用）。返回清掉几项。"""
    n = await db.update("DELETE FROM config_values")
    await db.execute("DELETE FROM kv WHERE key=?", (CHECK_KEY,))
    return n


# ---------- 设置码和会话 ----------

def _norm(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def _hash(code: str) -> str:
    """用主密钥派生的密钥算（不是普通哈希）：拿到库的人没有主密钥，离线也猜不出码。"""
    return hmac.new(vault.subkey("setup-code"), _norm(code).encode(), hashlib.sha256).hexdigest()


async def done() -> bool:
    return bool(await db.kv_get(DONE_KEY))


async def issue_code(reuse: bool = True) -> str:
    """发一个设置码（12 位，XXXX-XXXX-XXXX），24 小时内有效、用一次就作废。reuse：上一个还没用、没过期就还是它
    （服务反复重启不会每次换码；拆成几个 web 进程时各自打印的是同一个）。"""
    vault.key(create=True)
    if reuse:
        d = await db.kv_get(CODE_KEY)
        if isinstance(d, dict) and (d.get("at") or 0) + CODE_TTL > time.time():
            try:
                return vault.decrypt(CODE_KEY, d.get("enc") or "")
            except vault.VaultError:
                pass
    else:
        await revoke_sessions()  # 命令行现发一个码（怀疑旧的码或会话漏了）：已经发出去的设置码会话一起作废
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(12))
    code = "-".join(raw[i:i + 4] for i in range(0, 12, 4))
    await db.kv_set(CODE_KEY, {"hash": _hash(code), "enc": vault.encrypt(CODE_KEY, code), "at": int(time.time())})
    return code


async def revoke_sessions() -> None:
    """让已经发出去的设置码会话全部作废（GEN_KEY 加一）。"""
    n = int(await db.kv_get(GEN_KEY, 0) or 0)
    await db.kv_set(GEN_KEY, n + 1)


async def use_code(code: str) -> bool:
    """对得上就作废这个码并返回 True。两个人同时用同一个码只有一个成功。"""
    if len(_norm(code)) != 12:
        return False
    row = await db.fetchone("SELECT value FROM kv WHERE key=?", (CODE_KEY,))
    if not row:
        return False
    d = db.json_dict(row["value"])
    try:
        good = _hash(code)
    except vault.VaultError:
        return False
    if (d.get("at") or 0) + CODE_TTL < time.time() or not hmac.compare_digest(str(d.get("hash") or ""), good):
        return False
    return bool(await db.update("DELETE FROM kv WHERE key=? AND value=?", (CODE_KEY, row["value"])))


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _sig(payload: str) -> str:
    return _b64(hmac.new(vault.subkey("setup-session"), payload.encode(), hashlib.sha256).digest())


async def new_session() -> str:
    payload = _b64(json.dumps({"exp": int(time.time()) + SESSION_TTL,
                               "gen": int(await db.kv_get(GEN_KEY, 0) or 0)}).encode())
    return f"{payload}.{_sig(payload)}"


async def session_ok(token: str | None) -> bool:
    """设置码换来的会话还管用：签名对、没过期、没被作废（GEN_KEY 变了），而且向导还没走完或者正在设置模式里
    （平台凭据坏了，看板登录用不了，只能靠设置码进来改）。"""
    if not token or "." not in token:
        return False
    payload, sig = token.rsplit(".", 1)
    try:
        good = _sig(payload)
    except vault.VaultError:
        return False
    if not hmac.compare_digest(sig.encode("utf-8", "replace"), good.encode()):  # cookie 里有非 ASCII 字符时 str 比较会抛错
        return False
    try:
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except ValueError:
        return False
    if not isinstance(data, dict) or data.get("exp", 0) < time.time():
        return False
    if data.get("gen") != int(await db.kv_get(GEN_KEY, 0) or 0):
        return False
    return STATE["setup"] or not await done()


def setup_url() -> str:
    s = get_settings()
    if s.public_base_url:
        return s.public_base_url.rstrip("/") + "/setup"
    host = "127.0.0.1" if s.http_host in ("0.0.0.0", "::", "") else s.http_host
    return f"http://{host}:{s.http_port}/setup"


async def announce(reason: str) -> None:
    """启动时把设置码打进日志：设置模式里一定打；正常运行时只在向导没走完、又还没有全局管理员（没人能用看板登录进向导）时打。"""
    if await done() and not STATE["setup"]:
        return
    if not STATE["setup"] and get_settings().admin_open_ids:
        return
    try:
        code = await issue_code()
    except vault.VaultError as e:
        log.error("发不了设置码：%s", e)
        return
    log.warning("%s：打开 %s ，输入设置码 %s（24 小时内有效，用一次就作废；找不到了就重启服务，"
                "或者运行 python -m app.setup code 换一个）", reason, setup_url(), code)


# ---------- 重启 ----------

def on_restart(stop: Callable[[], None]) -> None:
    """main 登记：要重启时怎么让 HTTP 服务停下来（之后 main 收尾、原地重启）。登记之前已经有人要重启了（启动途中
    别的进程保存了配置），登记时马上停。"""
    _restart["stop"] = stop
    if _restart["want"]:
        stop()


def request_restart(why: str = "") -> None:
    if _restart["want"]:
        return
    _restart["want"] = True
    log.warning("要重启服务%s", f"：{why}" if why else "")
    if _restart["stop"] is not None:
        _restart["stop"]()


def restart_wanted() -> bool:
    return _restart["want"]


async def saved_mark() -> str:
    """最近一次在向导里保存的记号（main 在读库里的配置之前记下，之后变了就说明读的不是最新的）。"""
    return str(await db.kv_get(SAVED_KEY, "") or "")


async def watch_saved(seen: str, interval: float = 5.0) -> None:
    """设置模式里：别的进程（拆成几个进程时的另一个 web）在向导里保存了，这个进程也重启。
    seen 是读库里的配置之前记下的记号：从那时起保存过的都算。"""
    while True:
        await asyncio.sleep(interval)
        try:
            now = await saved_mark()
        except Exception:  # noqa: BLE001  库抖一下：下一圈再看
            continue
        if now != seen:
            request_restart("配置向导里保存了新的配置")
            return
