"""体检 · 岗位助手自己的飞书应用：凭据、机器人、长连接、权限，以及主机器人换 user_id 的权限。"""

import sqlite3
from pathlib import Path

import httpx

from .. import feishu
from ..config import get_settings
from .report import FAIL, OK, Report, SKIP, WARN
from .feishu_check import ACTIVATE, NO_SCOPE


def agent_rows() -> list[dict]:
    """库里的岗位助手设置（只读）；还没有库或旧库没有这张表时，用内置的默认设置。"""
    from .. import agents
    path = Path(get_settings().db_path)
    if path.exists():
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
            con.row_factory = sqlite3.Row
            try:
                return [dict(x) for x in con.execute(
                    "SELECT key, name, enabled, app_id_env, app_secret_env FROM agents ORDER BY sort, key").fetchall()]
            finally:
                con.close()
        except sqlite3.Error:
            pass
    out = []
    for b in agents.BUILTIN:
        id_env, secret_env = agents._env_names(b["key"])
        out.append({"key": b["key"], "name": b["name"], "enabled": 1, "app_id_env": id_env, "app_secret_env": secret_env})
    return out


async def check_agents(r: Report) -> None:
    from .. import agents
    s = get_settings()
    r.head("岗位助手")
    rows = agent_rows()
    on = [a for a in rows if a.get("enabled")]
    if not on:
        r.add(OK, "岗位助手", "都停用了，工单和问答都由 Collie 自己跟")
        return
    shared, own = [], []
    for a in on:
        state = agents.app_state(a)
        if state == "ready":
            own.append(a)
        elif state == "partial":
            r.add(FAIL, a["name"], f"{a['app_id_env']}、{a['app_secret_env']} 只有一个有值",
                  "两个都配上它才用自己的机器人发言；不想单独建应用就两个都不配（用主机器人发，标题前加名字）")
        else:
            shared.append(a["name"])
    if shared:
        r.add(OK, "用主机器人发言", "、".join(shared) + "（卡片标题前加助手名字）")
    if not own:
        return
    if not (s.feishu_app_id and s.feishu_app_secret):
        r.add(SKIP, "自己的机器人", "主机器人没配，先配好再查岗位助手的应用")
        return
    try:  # 主机器人：open_id 换 user_id（助手的机器人 @ 人、收回调都靠它）
        await feishu.call("GET", "/open-apis/contact/v3/users/ou_colliedoctor", {"user_id_type": "open_id"})
        r.add(OK, "主机器人读通讯录", "没报缺权限（用假编号试的）")
    except feishu.FeishuError as e:
        if e.code in NO_SCOPE:
            r.add(FAIL, "主机器人读通讯录", f"缺权限：{e.msg}",
                  "主机器人开通「获取通讯录基本信息」（contact:contact.base:readonly）和「获取用户 user ID」"
                  "（contact:user.employee_id:readonly），通讯录权限范围选全部成员；不然助手发的消息 @ 不到人，会改用主机器人发")
        else:
            r.add(OK, "主机器人读通讯录", f"没报缺权限（用假编号试的，接口回 {e.code}）")
    for a in own:
        app_id, secret = agents.app_credentials(a)
        v = feishu.Voice(a["key"], a["name"], app_id, secret)
        try:
            await feishu.token(force=True, app=v)
        except feishu.FeishuError as e:
            hint = feishu.TOKEN_HINTS.get(e.code, "")
            r.add(FAIL, a["name"], f"凭据不对：{e.code} {e.msg}" + (f"（{hint}）" if hint else ""),
                  f"核对 {a['app_id_env']}、{a['app_secret_env']}；用不了时它会自动改用主机器人发")
            continue
        try:
            bot = await feishu.bot_info(app=v)
            st = bot.get("activate_status")
            if st == 2:
                r.add(OK, a["name"], f"用自己的机器人「{bot.get('app_name') or ''}」发言")
            else:
                r.add(FAIL, a["name"], f"机器人状态是「{ACTIVATE.get(st, st)}」", "到它的应用后台发布版本，请管理员启用")
        except feishu.FeishuError as e:
            r.add(FAIL, a["name"], f"拿不到机器人信息：{e.code} {e.msg}", "它的应用要加「机器人」能力并发布")
            continue
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                resp = await c.post(s.feishu_domain.rstrip("/") + "/callback/ws/endpoint", headers={"locale": "zh"},
                                    json={"AppID": app_id, "AppSecret": secret})
            data = resp.json() if resp.status_code == 200 else {"code": resp.status_code, "msg": resp.text[:200]}
            if not (data.get("code") == 0 and (data.get("data") or {}).get("URL")):
                r.add(FAIL, f"{a['name']} 长连接", f"{data.get('code')} {data.get('msg')}",
                      "它发的卡片按钮要靠这条长连接收回调：回调订阅选长连接；已有别的进程连着时先停掉")
        except (httpx.HTTPError, ValueError) as e:
            r.add(WARN, f"{a['name']} 长连接", f"没试成：{e}")
        try:
            d = await feishu.call("GET", "/open-apis/application/v6/scopes", app=v)
            granted = {x.get("scope_name") for x in d.get("scopes") or [] if x.get("grant_status") == 1}
            need = [("发消息", ("im:message:send_as_bot", "im:message")),
                    ("按钮回调里认人", ("contact:user.employee_id:readonly",))]
            for label, names in need:
                if not granted & set(names):
                    r.add(FAIL, f"{a['name']} {label}", f"已开通的权限里没有 {' / '.join(names)}",
                          f"到它的应用后台「权限管理」开通，创建版本并发布")
        except feishu.FeishuError as e:
            r.add(SKIP, f"{a['name']} 权限", f"查不到权限列表（{e.code} {e.msg}）")
