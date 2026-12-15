"""主密钥：配置向导存进库里的凭据先用它加密（AES-256-GCM），设置码的会话 cookie 也用它派生的密钥签名。

主密钥从哪来（按顺序）：
1. 环境变量 COLLIE_MASTER_KEY：32 位以上的随机串（openssl rand -base64 32）。拆成几个进程、几台机器时每个进程都要设同一个；
2. 文件 data/master.key（权限 600）：没有就在第一次要用时生成。

只有库没有主密钥是解不开凭据的：备份库的同时要另外保管主密钥（别和库的备份放在一起）。主密钥丢了，库里存的凭据就作废了，
用 python -m app.setup clear 清掉，再用向导重新填一遍。
"""

import base64
import hashlib
import hmac
import os
import secrets
from pathlib import Path

from Crypto.Cipher import AES

from .config import ROOT

KEY_FILE = ROOT / "data" / "master.key"
ENV = "COLLIE_MASTER_KEY"
PREFIX = "v1."
_key: bytes | None = None


class VaultError(Exception):
    pass


def _from_text(raw: str) -> bytes:
    return hashlib.sha256(b"collie-master-key\0" + raw.encode()).digest()


def source() -> str:
    """主密钥从哪来，给体检、向导显示：环境变量 / 文件路径 / 空（还没有）。"""
    if (os.environ.get(ENV) or "").strip():
        return f"环境变量 {ENV}"
    return str(KEY_FILE) if KEY_FILE.exists() else ""


def problem() -> str:
    """环境变量里的主密钥太短时返回原因（启动校验用）。"""
    raw = (os.environ.get(ENV) or "").strip()
    if raw and len(raw) < 32:
        return f"{ENV} 太短（至少 32 位）：用 openssl rand -base64 32 生成一个"
    return ""


def key(create: bool = False) -> bytes:
    """主密钥（32 字节）。create=True 时文件不存在就生成一个；否则没有就抛 VaultError。"""
    global _key
    if _key is not None:
        return _key
    raw = (os.environ.get(ENV) or "").strip()
    if raw:
        if p := problem():
            raise VaultError(p)
        _key = _from_text(raw)
        return _key
    try:
        text = _read()
    except FileNotFoundError:
        if not create:
            raise VaultError(f"没有主密钥：{KEY_FILE} 不存在，也没设 {ENV}") from None
        text = _create()
    if len(text) < 32:
        raise VaultError(f"主密钥文件 {KEY_FILE} 内容不对（太短）")
    _key = _from_text(text)
    return _key


def _read() -> str:
    """读主密钥文件；不存在抛 FileNotFoundError，别的读不了的情况抛 VaultError。"""
    try:
        return KEY_FILE.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise
    except (OSError, UnicodeDecodeError) as e:
        raise VaultError(f"读不了主密钥文件 {KEY_FILE}：{getattr(e, 'strerror', None) or e}") from e


def _create() -> str:
    """生成主密钥文件（权限 600）：先写好一个临时文件，再用硬链接一步放到位（已经有了就失败），
    所以别的进程要么看不到这个文件、要么看到的是写完整的；几个进程同时生成时只有一个成功，其余读它的。"""
    text = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    tmp = KEY_FILE.with_name(f".master.key.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text + "\n")
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, KEY_FILE)
        except FileExistsError:
            return _read()
    except OSError as e:
        raise VaultError(f"建不了主密钥文件 {KEY_FILE}（{e.strerror or e}）：给 data 目录写权限，或者设环境变量 {ENV}") from e
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return text


def subkey(purpose: str) -> bytes:
    """按用途派生的子密钥：加密凭据、签设置码的 cookie 各用各的。"""
    return hmac.new(key(), f"collie:{purpose}".encode(), hashlib.sha256).digest()


def check_value() -> str:
    """主密钥的指纹（存进 kv，换了主密钥能马上认出来，不用等解密失败）。"""
    return subkey("check").hex()[:16]


def encrypt(name: str, plain: str) -> str:
    """name 是这个值的变量名，一起参与校验：把甲项的密文挪到乙项解不开。"""
    nonce = secrets.token_bytes(12)
    c = AES.new(subkey("config"), AES.MODE_GCM, nonce=nonce)
    c.update(name.encode())
    ct, tag = c.encrypt_and_digest(plain.encode())
    return PREFIX + base64.urlsafe_b64encode(nonce + ct + tag).decode()


def decrypt(name: str, token: str) -> str:
    if not token.startswith(PREFIX):
        raise VaultError(f"{name} 存的不是认得的密文")
    try:
        raw = base64.urlsafe_b64decode(token[len(PREFIX):].encode())
        c = AES.new(subkey("config"), AES.MODE_GCM, nonce=raw[:12])
        c.update(name.encode())
        return c.decrypt_and_verify(raw[12:-16], raw[-16:]).decode()
    except (ValueError, KeyError) as e:
        raise VaultError(f"{name} 解不开：主密钥不对，或者库里的值被改过") from e
