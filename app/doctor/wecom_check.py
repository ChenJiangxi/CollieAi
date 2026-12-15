"""体检 · 企业微信：配置配齐没有、长连接或回调地址通不通、自建应用查人名的权限。"""

import asyncio
import json
import os
import time

import httpx

from .. import preflight
from ..config import get_settings
from .report import FAIL, OK, Report, SKIP, WARN

WECOM_CONSOLE = "https://work.weixin.qq.com/wework_admin/frame"


async def _service_health() -> dict | None:
    """本机在跑的 Collie 的 /healthz（200 或 503 都返回它的内容）；没在跑返回 None。"""
    s = get_settings()
    host = "127.0.0.1" if s.http_host in ("0.0.0.0", "::", "") else s.http_host
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            resp = await c.get(f"http://{host}:{s.http_port}/healthz")
        data = resp.json() if resp.content else {}
        return data if isinstance(data, dict) else {}
    except (httpx.HTTPError, ValueError):
        return None


async def check_wecom(r: Report, chat_id: str = "", send: bool = False, dm: str = "", trial: bool = False) -> None:
    """配了企业微信才查：配置是否配齐、长连接能不能订阅（或回调地址能不能通、加解密对不对）、自建应用查人名的权限；
    --chat wecom:… --send、--dm wecom:… 在服务没跑时临时连一下长连接发测试消息。
    trial=True 是配置向导在保存前试填的值（和正在跑的服务用的不一样）：不看服务报的状态，长连接自己临时订阅一下；
    回调模式只查加解密，回调地址要保存、服务重启后才通。"""
    from .. import preflight
    from ..channels import wecom as wc
    s = get_settings()
    if not any((s.wecom_bot_id, s.wecom_bot_secret, s.wecom_token, s.wecom_aes_key, s.wecom_corp_id, s.wecom_app_secret)):
        if chat_id or dm:
            r.head("企业微信")
            r.add(FAIL, "企业微信", "没配企业微信（WECOM_BOT_ID 等），查不了 wecom: 开头的群和人")
        return
    r.head("企业微信")
    errors, warns = preflight.wecom_problems()
    for e in errors:
        r.add(FAIL, "配置", e)
    for w in warns:
        r.add(WARN, "配置", w)
    ch = wc.WeComChannel()
    mode = ch.mode()
    health = None if trial else await _service_health()
    try:
        if mode == "ws":
            r.add(OK, "接收方式", f"长连接（{s.wecom_ws_url}），不需要公网地址")
            await _check_wecom_ws(r, ch, health, chat_id if send else "", dm)
        elif mode == "callback":
            r.add(OK, "接收方式", "回调（企业微信推到 PUBLIC_BASE_URL/wecom/callback）")
            await _check_wecom_callback(r, ch, health, trial)
            if (chat_id and send) or dm:
                r.add(SKIP, "发测试消息", "回调模式不能主动发消息：在群里 @Collie 说句话，看它回不回")
        if ch.app_configured():  # 没配的，上面「配置」里已经提醒过
            await _check_wecom_app(r, ch)
    finally:
        await ch.close()


async def _check_wecom_ws(r: Report, ch, health: dict | None, chat_id: str, dm: str) -> None:
    """服务在跑就看它报的连接状态（同一个机器人同时只能有一个长连接，体检另连会把服务的连接顶掉）；
    没在跑才自己连一下：订阅，要发测试消息就发，然后断开。"""
    if health is not None:
        st = health.get("wecom") or ""
        if st == "已连上":
            r.add(OK, "长连接", "服务里的长连接已连上")
        elif st:
            r.add(FAIL, "长连接", f"服务里报：{st}",
                  "检查 WECOM_BOT_ID、WECOM_BOT_SECRET；智能机器人要开「API 模式」并选「长连接」；能出公网访问 wss")
        else:
            r.add(WARN, "长连接", "服务在跑，但没报企业微信的状态（配置改了没重启？）", "重启服务让新配置生效")
        if chat_id or dm:
            r.add(SKIP, "发测试消息", "服务正在用长连接，体检不另开连接（会把服务顶掉）：在群里 @Collie 说句话，看它回不回")
        return
    try:
        import websockets
    except ImportError:
        r.add(FAIL, "长连接", "没装 websockets", "pip install -r requirements.txt")
        return
    from ..channels import ChannelError
    s = get_settings()
    try:
        async with websockets.connect(s.wecom_ws_url, open_timeout=15, ping_interval=None, close_timeout=3) as ws:
            try:
                await ch._subscribe(ws)
            except ChannelError as e:
                r.add(FAIL, "长连接", f"订阅失败 {e.code} {e.msg}",
                      "检查 WECOM_BOT_ID、WECOM_BOT_SECRET（长连接专用的 Secret，不是回调的 Token）；"
                      "机器人要开「API 模式」并选「长连接」")
                return
            r.add(OK, "长连接", "订阅成功（体检用完马上断开；服务启动后由服务连）")
            if not (chat_id or dm):
                return
            ch._ws = ws  # noqa: SLF001  借这条连接发测试消息，只认回执，不处理推来的消息

            async def acks() -> None:
                async for raw in ws:
                    try:
                        f = json.loads(raw)
                    except ValueError:
                        continue
                    rid = (f.get("headers") or {}).get("req_id") or ""
                    fut = ch._acks.get(rid)  # noqa: SLF001
                    if fut and not fut.done() and not f.get("cmd"):
                        fut.set_result(f)

            reader = asyncio.create_task(acks())
            try:
                if chat_id:
                    await _wecom_send(r, ch, chat_id, "群里发消息")
                if dm:
                    await _wecom_send(r, ch, ch.dm_chat(dm), "私信")
            finally:
                reader.cancel()
                ch._ws = None  # noqa: SLF001
    except (OSError, asyncio.TimeoutError) as e:
        r.add(FAIL, "长连接", f"连不上 {s.wecom_ws_url}：{e.__class__.__name__} {e}",
              "检查到企业微信的网络（要能出公网访问 wss）；私有部署的企业微信到管理端查长连接地址，填进 WECOM_WS_URL")
    except Exception as e:  # noqa: BLE001  握手被拒等
        r.add(FAIL, "长连接", f"{e.__class__.__name__} {e}", "检查 WECOM_WS_URL 和网络")


async def _wecom_send(r: Report, ch, where: str, what: str) -> None:
    """发一条 markdown 和一张带按钮的模板卡片（体检的连接马上断开，按钮点了没反应是正常的）。"""
    from ..channels import ChannelError
    raw, ctype = ch._target(where)  # noqa: SLF001
    try:
        await ch._request("aibot_send_msg", {"chatid": raw, "chat_type": ctype, "msgtype": "markdown",  # noqa: SLF001
                                             "markdown": {"content": "**Collie 体检**：发消息正常，这条可以忽略。"}})
        await ch._request("aibot_send_msg", {"chatid": raw, "chat_type": ctype, "msgtype": "template_card",  # noqa: SLF001
                                             "template_card": {
                                                 "card_type": "button_interaction", "task_id": f"collie_doctor_{int(time.time())}",
                                                 "main_title": {"title": "Collie 体检"},
                                                 "sub_title_text": "测试卡片：能看到就说明卡片格式对。体检的连接已经断开，按钮点了没反应是正常的。",
                                                 "button_list": [{"text": "知道了", "style": 1, "key": "b0"}]}})
        r.add(OK, what, f"已发到 {where}：一条文字、一张带按钮的卡片")
    except ChannelError as e:
        r.add(FAIL, what, f"{e.code} {e.msg}",
              "这个会话里要先有人给机器人发过消息，机器人才能主动发（群里先 @Collie 说句话，单聊先给它发一句）；"
              "编号是 wecom: 加群的 chatid，或 wecom: 加 userid（在那个会话里 @Collie「我的ID」查）")


async def _check_wecom_callback(r: Report, ch, health: dict | None, trial: bool = False) -> None:
    """自己造一个合法的校验请求，按企业微信保存回调地址时的样子 GET 一次：通了说明地址能访问、Token 和
    EncodingAESKey 和服务里的一致。PUBLIC_BASE_URL 没设就只试本机。trial（向导保存前）只查加解密。"""
    from ..channels.wecom_crypto import CryptoError
    s = get_settings()
    try:
        cr = ch.crypto()
    except CryptoError as e:
        r.add(FAIL, "回调加解密", str(e), "WECOM_ENCODING_AES_KEY 要和企业微信后台的 EncodingAESKey 一字不差（43 位）")
        return
    if trial:
        r.add(OK, "回调加解密", "EncodingAESKey 格式对")
        r.add(SKIP, "回调地址", "保存并重启后服务才按这套配置收回调，到时候再测一次",
              "企业微信后台的回调地址填 PUBLIC_BASE_URL/wecom/callback，要公网 HTTPS")
        return
    plain = f"collie-doctor-{os.urandom(4).hex()}"
    enc = cr.encrypt(plain)
    ts, nonce = str(int(time.time())), os.urandom(5).hex()
    params = {"msg_signature": cr.signature(ts, nonce, enc), "timestamp": ts, "nonce": nonce, "echostr": enc}
    targets = []
    if s.public_base_url:
        targets.append(("回调地址", f"{s.public_base_url.rstrip('/')}/wecom/callback"))
    host = "127.0.0.1" if s.http_host in ("0.0.0.0", "::", "") else s.http_host
    if health is not None:
        targets.append(("本机回调", f"http://{host}:{s.http_port}/wecom/callback"))
    if not targets:
        r.add(SKIP, "回调地址", "服务没在跑、PUBLIC_BASE_URL 也没设，试不了", "设好 PUBLIC_BASE_URL、起服务后再体检")
    async with httpx.AsyncClient(timeout=10) as c:
        for name, url in targets:
            try:
                resp = await c.get(url, params=params)
            except httpx.HTTPError as e:
                r.add(FAIL, name, f"访问不到 {url}：{e.__class__.__name__} {e}",
                      "企业微信要能从公网用 HTTPS 访问到这个地址（反向代理把 /wecom/callback 转给 Collie）")
                continue
            if resp.status_code == 200 and resp.text == plain:
                r.add(OK, name, f"{url} 能通，加解密和服务里的配置对得上")
            elif resp.status_code == 404:
                r.add(FAIL, name, f"{url} 回 404：服务没开回调模式", "服务的环境变量里要有 WECOM_TOKEN、WECOM_ENCODING_AES_KEY，"
                      "并且没配长连接；改了要重启")
            elif resp.status_code == 403:
                r.add(FAIL, name, f"{url} 验签或解密失败", "服务里的 WECOM_TOKEN、WECOM_ENCODING_AES_KEY 和这里的不一样")
            else:
                r.add(WARN, name, f"{url} 回了 HTTP {resp.status_code}：{resp.text[:100]}", "反向代理有没有把请求原样转给 Collie")
    st = (health or {}).get("wecom") or ""
    if st:
        r.add(OK if "最近一次" in st else WARN, "收到的回调", st,
              "" if "最近一次" in st else "企业微信后台保存回调地址后，在群里 @Collie 说句话再看")


async def _check_wecom_app(r: Report, ch) -> None:
    """自建应用：能不能拿到 access_token、读成员（查名字）、密文 userid 换明文的权限。用假编号试。"""
    from ..channels import ChannelError
    try:
        await ch.app_token(force=True)
        r.add(OK, "自建应用", "拿到了 access_token")
    except ChannelError as e:
        r.add(FAIL, "自建应用", f"{e.code} {e.msg}",
              f"WECOM_CORP_ID 是「我的企业 → 企业信息」里的企业 ID，WECOM_APP_SECRET 是自建应用的 Secret；"
              f"企业微信后台 {WECOM_CONSOLE}；还要把这台机器的出口 IP 加进应用的「企业可信 IP」")
        return
    try:
        await ch.qyapi("GET", "/cgi-bin/user/get", params={"userid": "collie_doctor_nobody"})
        r.add(OK, "读成员名字", "权限已开")
    except ChannelError as e:
        if e.code in (60111, 46004):
            r.add(OK, "读成员名字", f"权限已开（假编号回 {e.code} 找不到人）")
        else:
            r.add(WARN, "读成员名字", f"{e.code} {e.msg}", "自建应用的「可见范围」要包含群里的人；"
                  "出口 IP 要在应用的「企业可信 IP」里")
    try:
        await ch.qyapi("POST", "/cgi-bin/batch/openuserid_to_userid", body={"open_userid_list": ["collie_doctor_nobody"]})
        r.add(OK, "密文 userid 换明文", "能调（机器人不是超级管理员建的时候要用）")
    except ChannelError as e:
        r.add(WARN, "密文 userid 换明文", f"{e.code} {e.msg}",
              "机器人由企业超级管理员创建时收到的就是明文 userid，用不到这个接口；否则查名字会失败")
