#!/usr/bin/env python3
"""Telegram 公开频道 .ipa 抓取模块（Telethon + 用户 StringSession）。

运行环境: GitHub Actions 或可直连 Telegram 的网络，不使用任何代理；
本地登录生成 session 请用 gen_session.py（仅它需要代理）。
环境变量:
    TG_API_ID / TG_API_HASH / TG_SESSION
注意: TG_SESSION 是账号级凭据，严禁泄露。
"""

import asyncio
import os
import re
from urllib.parse import urlparse

try:
    # 仅本地调试需要代理（gen_session 同一套环境变量）；Actions 内返回 None，直连 Telegram
    from gen_session import proxy_from_env
except ImportError:  # pragma: no cover
    def proxy_from_env():
        return None


def _client():
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    api_id, api_hash, session = _credentials()
    return TelegramClient(StringSession(session), api_id, api_hash, proxy=proxy_from_env())


def _credentials():
    api_id = int(os.environ.get("TG_API_ID") or 0)
    api_hash = os.environ.get("TG_API_HASH") or ""
    session = os.environ.get("TG_SESSION") or ""
    missing = [k for k, v in (("TG_API_ID", api_id), ("TG_API_HASH", api_hash), ("TG_SESSION", session)) if not v]
    if missing:
        raise ValueError(f"缺少 Telegram 环境变量: {', '.join(missing)}")
    return api_id, api_hash, session


def normalize_channel(channel):
    """支持 @name / name / https://t.me/name 等写法，统一为 @name。"""
    channel = str(channel).strip()
    if channel.startswith(("https://", "http://")):
        path = urlparse(channel).path.strip("/")
        name = path.split("/")[0]
        if name.startswith("+"):
            name = name[1:]
        return f"@{name}"
    if channel.startswith(("@", "-")):
        return channel
    return f"@{channel}"


def _document_filename(doc):
    from telethon.tl.types import DocumentAttributeFilename

    for attr in doc.attributes or []:
        if isinstance(attr, DocumentAttributeFilename):
            return attr.file_name
    return None


def _message_info(msg, doc, name):
    return {
        "file_name": os.path.basename(name),
        "size": doc.size,
        "date": msg.date,  # aware datetime (UTC)
        "caption": (msg.message or "").strip(),
        "message": msg,
        "message_id": int(msg.id),
    }


def _iter_kwargs(limit, min_id=0, max_id=0):
    kwargs = {"limit": limit, "min_id": int(min_id or 0)}
    if max_id:
        kwargs["max_id"] = int(max_id)
    return kwargs


async def _get_entity(client, channel):
    # 优先用原始链接（支持 t.me/+xxx 私有邀请），回退到 normalize_channel
    try:
        return await client.get_entity(channel)
    except ValueError:
        return await client.get_entity(normalize_channel(channel))


def find_latest_ipa(channel, filename_pattern=r"(?i)\.ipa$", version_pattern=None, limit=2000, min_id=0,
                    max_id=0):
    """扫描公开频道最近 limit 条消息（新到旧），返回最优匹配的文件信息（不下载）。

    选取策略：提供 version_pattern 时在全部匹配中取「版本号最大」的——
    作者同轮发布常带多个 iOS 兼容基线，时间最新 ≠ 版本最大；并列取最新。
    未提供 version_pattern 时保持旧行为：取时间最新的一条。
    文件名提取不到版本的匹配直接跳过（不作为候选）。
    min_id 用于增量扫描：只拉取 ID 大于该值的消息（0 表示全量窗口）。
    max_id 用于消息 ID 上界（0 表示不限），避免游标超出频道当前消息范围。

    返回 dict: file_name / size / date / caption / message / message_id；未找到返回 None。
    注意: 返回的 message 对象仅可传给 download_message_file（内部重新建连下载），不可复用。
    """
    from telethon.tl.types import DocumentAttributeFilename

    pattern = re.compile(filename_pattern)
    vpat = re.compile(version_pattern) if version_pattern else None

    def vkey(name):
        m = vpat.search(name)
        # 版本号数值化比较：拆出所有数字段逐段比（20.21.6_6.0b2 -> (20,21,6,6,0,2)）
        return tuple(int(x) for x in re.findall(r"\d+", m.group(1))) if m else None

    async def _run():
        best, best_key = None, None
        async with _client() as client:
            entity = await _get_entity(client, channel)
            async for msg in client.iter_messages(entity, **_iter_kwargs(limit, min_id, max_id)):
                doc = msg.document
                if doc is None:
                    continue
                name = _document_filename(doc)
                if not name or not pattern.search(name):
                    continue
                info = _message_info(msg, doc, name)
                if vpat is None:
                    return info  # 无版本策略：新到旧遍历，首个即最新
                key = vkey(info["file_name"])
                if key is None:
                    continue  # 匹配文件名但提取不到版本，跳过
                cmp_key = (key, msg.date)  # 版本最大优先，并列取最新
                if best is None or cmp_key > best_key:
                    best, best_key = info, cmp_key
        return best

    return asyncio.run(_run())


def scan_channel_ips(channel, limit=2000, min_id=0, max_id=0):
    """一次连接扫描频道，返回所有 .ipa 消息元数据（新到旧，不下载）。

    同一个频道有多个 App 时，批量扫描只建立一次 Telethon 连接，后续各 App
    在本地按 filenamePattern/versionPattern 匹配，避免每个 App 重复拉频道。
    """
    pattern = re.compile(r"(?i)\.ipa$")

    async def _run():
        result = []
        async with _client() as client:
            entity = await _get_entity(client, channel)
            async for msg in client.iter_messages(entity, **_iter_kwargs(limit, min_id, max_id)):
                doc = msg.document
                if doc is None:
                    continue
                name = _document_filename(doc)
                if name and pattern.search(name):
                    result.append(_message_info(msg, doc, name))
        return result

    return asyncio.run(_run())


def match_channel_ips(messages, filename_pattern=r"(?i)\.ipa$", version_pattern=None):
    """在已扫描的频道消息中匹配某个 App，返回最优文件信息。"""
    pattern = re.compile(filename_pattern)
    vpat = re.compile(version_pattern) if version_pattern else None

    def vkey(name):
        m = vpat.search(name)
        return tuple(int(x) for x in re.findall(r"\d+", m.group(1))) if m else None

    best, best_key = None, None
    for info in messages or []:
        if not pattern.search(info.get("file_name") or ""):
            continue
        if vpat is None:
            return info
        key = vkey(info.get("file_name") or "")
        if key is None:
            continue
        cmp_key = (key, info.get("date"))
        if best is None or cmp_key > best_key:
            best, best_key = info, cmp_key
    return best


def download_message_file(info, dest_dir):
    """下载 find_latest_ipa 返回的文件到 dest_dir，返回实际落盘路径。"""

    async def _run():
        async with _client() as client:
            path = await client.download_media(info["message"], file=dest_dir)
        return path

    path = asyncio.run(_run())
    if not path:
        raise ValueError("下载失败（消息中无可下载的文件）")
    return os.path.abspath(str(path))


def download_message_by_id(channel, message_id, dest_dir):
    """按频道 + 消息 ID 下载文件，供批量扫描后的增量处理使用。"""
    async def _run():
        async with _client() as client:
            entity = await _get_entity(client, channel)
            msg = await client.get_messages(entity, ids=int(message_id))
            if msg is None or msg.document is None:
                return None
            return await client.download_media(msg, file=dest_dir)

    path = asyncio.run(_run())
    if not path:
        raise ValueError(f"下载失败（消息 {message_id} 中无可下载的文件）")
    return os.path.abspath(str(path))
