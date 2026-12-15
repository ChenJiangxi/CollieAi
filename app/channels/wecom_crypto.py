"""企业微信回调的加解密（智能机器人「设置接收消息回调地址」模式用）。

按官方文档《智能机器人 · 回调和回复的加解密方案》和官方 aibot-node-sdk 1.0.7 里的 WecomCrypto、decryptFile 写：
- 签名：token、timestamp、nonce、密文四个字符串排序后拼起来取 SHA1（十六进制小写），和请求里的 msg_signature 比；
- EncodingAESKey 是 43 位，补一个「=」按 base64 解出 32 字节，就是 AES-256 的密钥，IV 取它的前 16 字节；
  AES-256-CBC，PKCS#7 按 32 字节补齐（不是常见的 16 字节）；
- 明文 = 16 字节随机串 + 4 字节网络序的消息长度 + 消息 + receiveid（企业内部的智能机器人 receiveid 是空串）。
回调里给的图片、文件链接下载下来也是加密的：回调模式用同一个 EncodingAESKey 解，长连接模式每个链接带自己的
aeskey（decrypt_file）。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import os
import struct

BLOCK = 32


class CryptoError(Exception):
    pass


def aes_key(encoded: str) -> bytes:
    """EncodingAESKey（或长连接里资源的 aeskey）-> 32 字节密钥。"""
    s = (encoded or "").strip()
    if not s:
        raise CryptoError("没有 AES 密钥")
    try:
        key = base64.b64decode(s + "=" * (-len(s) % 4))
    except (binascii.Error, ValueError) as e:
        raise CryptoError(f"AES 密钥不是 base64：{e}") from e
    if len(key) != 32:
        raise CryptoError(f"AES 密钥解出来是 {len(key)} 字节，应该是 32 字节（EncodingAESKey 是 43 位）")
    return key


def _pad(buf: bytes) -> bytes:
    n = BLOCK - len(buf) % BLOCK
    return buf + bytes([n]) * n


def _unpad(buf: bytes) -> bytes:
    if not buf:
        raise CryptoError("解出来是空的")
    n = buf[-1]
    if n < 1 or n > BLOCK or n > len(buf) or buf[-n:] != bytes([n]) * n:
        raise CryptoError("补齐字节不对（密钥不对，或内容被改过）")
    return buf[:-n]


def _cipher(key: bytes):
    from Crypto.Cipher import AES  # pycryptodome（飞书 SDK 也依赖它）
    return AES.new(key, AES.MODE_CBC, key[:16])


def decrypt_file(data: bytes, key_b64: str) -> bytes:
    """下载下来的加密图片、文件 -> 原文件。"""
    if not data or len(data) % 16:
        raise CryptoError("密文长度不对")
    return _unpad(_cipher(aes_key(key_b64)).decrypt(data))


class WeComCrypto:
    def __init__(self, token: str, encoding_aes_key: str, receive_id: str = ""):
        if not token:
            raise CryptoError("没有 Token")
        self.token = token
        self.key = aes_key(encoding_aes_key)
        self.receive_id = receive_id

    def signature(self, timestamp: str, nonce: str, encrypt: str) -> str:
        parts = sorted(str(x or "") for x in (self.token, timestamp, nonce, encrypt))
        return hashlib.sha1("".join(parts).encode()).hexdigest()

    def verify(self, signature: str, timestamp: str, nonce: str, encrypt: str) -> bool:
        return hmac.compare_digest(self.signature(timestamp, nonce, encrypt), signature or "")

    def decrypt(self, encrypt: str) -> str:
        try:
            raw = base64.b64decode(encrypt)
        except (binascii.Error, ValueError) as e:
            raise CryptoError(f"密文不是 base64：{e}") from e
        if not raw or len(raw) % 16:
            raise CryptoError("密文长度不对")
        plain = _unpad(_cipher(self.key).decrypt(raw))
        if len(plain) < 20:
            raise CryptoError("解出来太短")
        (n,) = struct.unpack(">I", plain[16:20])
        if 20 + n > len(plain):
            raise CryptoError("消息长度不对")
        rid = plain[20 + n:].decode("utf-8", "replace")
        if self.receive_id and rid != self.receive_id:
            raise CryptoError(f"receiveid 对不上（{rid}）")
        return plain[20:20 + n].decode("utf-8")

    def encrypt(self, text: str) -> str:
        body = (text or "").encode("utf-8")
        raw = os.urandom(16) + struct.pack(">I", len(body)) + body + self.receive_id.encode("utf-8")
        return base64.b64encode(_cipher(self.key).encrypt(_pad(raw))).decode()

    def unwrap(self, signature: str, timestamp: str, nonce: str, encrypt: str) -> str:
        """验签并解密；签名不对抛 CryptoError。"""
        if not self.verify(signature, timestamp, nonce, encrypt):
            raise CryptoError("签名不对（Token 配错了，或者不是企业微信发来的）")
        return self.decrypt(encrypt)

    def wrap(self, text: str, nonce: str, timestamp: str) -> dict:
        """被动回复的密文包：{encrypt, msgsignature, timestamp, nonce}，nonce 用回调地址里的。"""
        enc = self.encrypt(text)
        return {"encrypt": enc, "msgsignature": self.signature(timestamp, nonce, enc),
                "timestamp": int(timestamp), "nonce": nonce}
