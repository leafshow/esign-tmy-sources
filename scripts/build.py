#!/usr/bin/env python3
"""自建源构建脚本：抓取各 App 原始更新来源 -> 新版本转存 R2 -> 生成 app.json

用法:
    python scripts/build.py
环境变量:
    R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY / R2_BUCKET  R2 转存凭据
    TG_API_ID / TG_API_HASH / TG_SESSION                                 Telegram 凭据(仅 TG 来源需要)
"""

import argparse
import base64
import hashlib
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import zipfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote

import requests

try:
    import boto3
except ImportError:
    boto3 = None

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(__file__).resolve().parent / "apps.config.json"
APP_JSON_PATH = ROOT / "app.json"
TG_STATE_PATH = ROOT / "sync" / "tg_state.json"
sys.path.insert(0, str(Path(__file__).resolve().parent))

import tg_monitor as tgm  # noqa: E402

UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
TIMEOUT = 60


def log(app_id, msg):
    print(f"[{app_id}] {msg}")


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def sanitize_version(version):
    """版本号只保留安全字符，保证 R2 key 与 downloadURL 占位符替换后一致。"""
    version = str(version).strip()
    return re.sub(r"[^A-Za-z0-9._-]", "-", version) or "0"


def ascii_slug(text, max_len=32):
    """把含中文/emoji 的 id 转成稳定 ASCII 资产名片段；有损时加短哈希防撞。"""
    s = re.sub(r"[^A-Za-z0-9._-]", "", str(text))
    if s and s == str(text):
        return s[:max_len]
    h = hashlib.md5(str(text).encode("utf-8")).hexdigest()[:8]
    return f"{s[:max_len]}-{h}" if s else h


def fetch_json(url):
    resp = requests.get(url, headers={"User-Agent": UA}, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def pick_esign(data, wanted_bid):
    """解析 ESign/轻松签格式源，返回 (bundle_identifier, meta dict)。"""
    apps = data.get("apps") or []
    if not apps:
        raise ValueError("更新源 apps 为空")
    target = None
    if wanted_bid:
        for a in apps:
            if a.get("bundleIdentifier") == wanted_bid:
                target = a
                break
        if target is None:
            raise ValueError(f"更新源中找不到 bundleIdentifier={wanted_bid}")
    else:
        target = apps[0]
    bid = target.get("bundleIdentifier") or ""
    if not bid:
        raise ValueError("更新源条目缺少 bundleIdentifier")
    return bid, {
        "version": target.get("version"),
        "versionDate": target.get("versionDate"),
        "versionDescription": target.get("versionDescription", ""),
        "downloadURL": target.get("downloadURL"),
        "size": target.get("size"),
        "iconURL": target.get("iconURL", ""),
        "tintColor": target.get("tintColor", ""),
        "developerName": target.get("developerName", ""),
        "localizedDescription": target.get("localizedDescription", ""),
    }


def parse_github_repo(ref):
    """支持 owner/repo 与 https://github.com/owner/repo(/releases...) 两种写法。"""
    ref = str(ref).strip().rstrip("/")
    m = re.match(r"(?:https?://)?github\.com/([^/\s]+)/([^/\s]+)", ref)
    if m:
        repo = m.group(2)
        return m.group(1), repo[:-4] if repo.endswith(".git") else repo
    parts = ref.strip("/").split("/")
    if len(parts) == 2 and all(parts):
        return parts[0], parts[1]
    raise ValueError(f"无法识别 GitHub 仓库: {ref}")


def gh_headers(token):
    return {"Accept": "application/vnd.github+json", "User-Agent": UA, "Authorization": f"Bearer {token}"}


def gh_paginate(url, token, timeout=TIMEOUT):
    """GET 并遍历 Link 分页，返回所有页拼接的列表（release assets 等）。"""
    headers = gh_headers(token)
    out = []
    next_url = url
    while next_url:
        resp = requests.get(next_url, headers=headers, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            out.extend(data)
        next_url = None
        link = resp.headers.get("Link") or ""
        for part in link.split(","):
            m = re.search(r'<([^>]+)>;\s*rel="next"', part)
            if m:
                next_url = m.group(1)
                break
    return out


def gh_api(url):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": UA}
    token = os.environ.get("GITHUB_TOKEN") or ""  # Actions 内置 token，避免匿名限额
    if token:
        headers["Authorization"] = f"Bearer {token}"
    resp = requests.get(url, headers=headers, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def pick_github_release(src):
    """抓取仓库最新 Release（不含 prerelease/draft），返回 meta dict。

    若 releases/latest 中的 asset 均不匹配 assetPattern（上游新增了其它
    变体排在前面，如 YouProEXTRA 的 ytkace-*），则回退遍历全部 Release，
    按发布时间倒序取第一个匹配的 asset。
    """
    owner, repo = parse_github_repo(src["url"])
    pattern = src.get("assetPattern") or r"(?i)\.ipa$"

    def extract(rel):
        assets = [a for a in rel.get("assets") or [] if re.search(pattern, a.get("name", ""))]
        if not assets:
            return None
        asset = assets[0]
        tag = str(rel.get("tag_name") or "").strip()
        version = tag[1:] if tag[:1] in "vV" else tag
        vp = src.get("versionPattern")  # tag 非版本号形式（如 ytl-ipa8）时从文件名提取真实版本
        if vp:
            m = re.search(vp, asset.get("name", ""))
            if m:
                version = m.group(1) if m.groups() else m.group(0)
        body = (rel.get("body") or "").strip()
        return {
            "version": version,
            "versionDate": rel.get("published_at") or rel.get("created_at"),
            "versionDescription": body,
            "downloadURL": asset.get("browser_download_url"),
            "size": asset.get("size"),
            "iconURL": "", "tintColor": "", "developerName": "",
            "localizedDescription": body,
        }

    meta = extract(gh_api(f"https://api.github.com/repos/{owner}/{repo}/releases/latest"))
    if meta:
        return meta
    # 回退：遍历全部 Release（API 按创建时间倒序），取第一个匹配 asset 的
    for r in gh_api(f"https://api.github.com/repos/{owner}/{repo}/releases?per_page=100"):
        meta = extract(r)
        if meta:
            return meta
    raise ValueError(f"仓库 {owner}/{repo} 所有 Release 中都没有匹配 {pattern} 的 asset")


def itunes_release_notes(bid):
    """App Store 官方更新说明兜底（上游 release 不写 notes 时）。

    适用于「官方 App + tweak 注入」类项目：版本号即官方 App 版本，
    App Store 的 releaseNotes 就是底座更新说明。查询失败静默返回空，不阻断构建。
    """
    if not bid:
        return ""
    try:
        resp = requests.get(
            f"https://itunes.apple.com/lookup?bundleId={bid}&country=us",
            headers={"User-Agent": UA}, timeout=TIMEOUT,
        )
        resp.raise_for_status()
        res = resp.json().get("results") or []
        return (res[0].get("releaseNotes") or "").strip() if res else ""
    except Exception:
        return ""


def itunes_artwork(bid):
    """App Store 官方图标（512/100px），非商店应用返回空。"""
    if not bid:
        return ""
    try:
        resp = requests.get(
            f"https://itunes.apple.com/lookup?bundleId={bid}&country=us",
            headers={"User-Agent": UA}, timeout=TIMEOUT,
        )
        resp.raise_for_status()
        res = resp.json().get("results") or []
        if not res:
            return ""
        return res[0].get("artworkUrl512") or res[0].get("artworkUrl100") or ""
    except Exception:
        return ""


def uncrush_png(data):
    """把 iOS 私有 CgBI 压缩 PNG 还原为标准 PNG（非 CgBI 原样返回）。"""
    if len(data) < 57 or data[:8] != b"\x89PNG\r\n\x1a\n" or data[12:16] != b"CgBI":
        return data
    chunks = []
    pos = 8
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        ctype = data[pos + 4:pos + 8]
        chunks.append((ctype, data[pos + 8:pos + 8 + length]))
        pos += 12 + length
        if ctype == b"IEND":
            break
    ihdr = next((d for t, d in chunks if t == b"IHDR"), None)
    if ihdr is None:
        return data
    width = int.from_bytes(ihdr[0:4], "big")
    height = int.from_bytes(ihdr[4:8], "big")
    stride = width * 4
    idat = b"".join(d for t, d in chunks if t == b"IDAT")
    raw = zlib.decompressobj(-15).decompress(idat)
    out = bytearray()
    prev = bytearray(stride)
    off = 0
    for _ in range(height):
        ftype = raw[off]
        off += 1
        line = bytearray(raw[off:off + stride])
        off += stride
        if ftype == 1:
            for i in range(4, stride):
                line[i] = (line[i] + line[i - 4]) & 0xFF
        elif ftype == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ftype == 3:
            for i in range(stride):
                a = line[i - 4] if i >= 4 else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ftype == 4:
            for i in range(stride):
                a = line[i - 4] if i >= 4 else 0
                b = prev[i]
                c = prev[i - 4] if i >= 4 else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        for i in range(0, stride, 4):
            line[i], line[i + 2] = line[i + 2], line[i]
        out += bytes([0]) + line
        prev = line

    def _chunk(ctype, cdata):
        body = ctype + cdata
        return len(cdata).to_bytes(4, "big") + body + zlib.crc32(body).to_bytes(4, "big")

    return (b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(out), 9)) + _chunk(b"IEND", b""))


def extract_icon_from_ipa(ipa_path):
    """从 IPA 包根目录提取最大 App 图标 PNG，失败返回 None。"""
    try:
        with zipfile.ZipFile(ipa_path) as z:
            infos = z.infolist()
            prefix = None
            for i in infos:
                if i.filename.startswith("Payload/") and ".app/" in i.filename:
                    prefix = i.filename.split(".app/", 1)[0] + ".app/"
                    break
            if not prefix:
                return None
            icon_names = []
            try:
                with z.open(prefix + "Info.plist") as f:
                    pl = plistlib.load(f)
                primary = ((pl.get("CFBundleIcons") or {}).get("CFBundlePrimaryIcon") or {})
                icon_names = [str(x) for x in (primary.get("CFBundleIconFiles") or pl.get("CFBundleIconFiles") or [])]
            except Exception:
                pass
            best = None  # (size, name)
            for i in infos:
                n = i.filename
                if not n.startswith(prefix) or n == prefix:
                    continue
                rel = n[len(prefix):]
                if "/" in rel or not rel.lower().endswith(".png"):
                    continue
                base = rel[:-4]
                if not (base.startswith("AppIcon") or any(base.startswith(ic) or base == ic for ic in icon_names)):
                    continue
                if best is None or i.file_size > best[0]:
                    best = (i.file_size, n)
            if not best:
                return None
            with z.open(best[1]) as f:
                return uncrush_png(f.read())
    except Exception:
        return None


def read_ipa_metadata(ipa_path):
    """读取 IPA 内应用名称和 bundle id；名称取 DisplayName -> Name。"""
    meta = {}
    try:
        with zipfile.ZipFile(ipa_path) as z:
            for name in z.namelist():
                if name.startswith("Payload/") and name.endswith(".app/Info.plist") and name.count("/") == 2:
                    with z.open(name) as f:
                        pl = plistlib.load(f)
                    meta["bundle_identifier"] = str(pl.get("CFBundleIdentifier") or "").strip()
                    display = str(pl.get("CFBundleDisplayName") or "").strip()
                    bundle_name = str(pl.get("CFBundleName") or "").strip()
                    if display and "$(" not in display:
                        meta["display_name"] = display
                    elif bundle_name and "$(" not in bundle_name:
                        meta["display_name"] = bundle_name
                    break
    except Exception:
        return meta
    return meta


def resolve_bundle_id_from_ipa_file(ipa_path):
    """从已下载的 IPA 内 Payload/*.app/Info.plist 解析 CFBundleIdentifier。"""
    with zipfile.ZipFile(ipa_path) as z:
        for name in z.namelist():
            if name.startswith("Payload/") and name.endswith(".app/Info.plist") and name.count("/") == 2:
                with z.open(name) as f:
                    bid = str(plistlib.load(f).get("CFBundleIdentifier") or "").strip()
                if bid and "$(" not in bid:
                    return bid
    raise ValueError("无法从 IPA 解析 bundleIdentifier，请在配置中手填")


def resolve_bundle_id_from_ipa(url):
    """下载 IPA 并解析 CFBundleIdentifier（bundleIdentifier 未配置时用）。"""
    with tempfile.TemporaryDirectory() as tmp:
        ipa_path = Path(tmp) / "probe.ipa"
        download_to_file(url, ipa_path)
        return resolve_bundle_id_from_ipa_file(ipa_path)


def _parse_alt_date(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime(1970, 1, 1, tzinfo=timezone.utc)


def pick_altstore(data, wanted_bid):
    """解析 AltStore 格式源，返回 (bundle_identifier, meta dict)。"""
    apps = data.get("apps") or []
    if not apps:
        raise ValueError("更新源 apps 为空")
    target = None
    if wanted_bid:
        for a in apps:
            if a.get("bundleIdentifier") == wanted_bid:
                target = a
                break
    else:
        target = apps[0]
    if target is None:
        raise ValueError(f"更新源中找不到 bundleIdentifier={wanted_bid}")
    versions = target.get("versions") or []
    if not versions:
        raise ValueError("AltStore 条目 versions 为空")
    latest = max(versions, key=lambda v: _parse_alt_date(v.get("date")))
    bid = target.get("bundleIdentifier") or ""
    if not bid:
        raise ValueError("更新源条目缺少 bundleIdentifier")
    return bid, {
        "version": latest.get("version"),
        "versionDate": latest.get("date"),
        "versionDescription": latest.get("localizedDescription", ""),
        "downloadURL": latest.get("downloadURL"),
        "size": latest.get("size"),
        "iconURL": target.get("iconURL", ""),
        "tintColor": target.get("tintColor", ""),
        "developerName": target.get("developerName", ""),
        "localizedDescription": target.get("localizedDescription", ""),
    }


def r2_client(cfg):
    if boto3 is None:
        return None, "未安装 boto3 (pip install boto3)"
    account = os.environ.get("R2_ACCOUNT_ID", "")
    key_id = os.environ.get("R2_ACCESS_KEY_ID", "")
    secret = os.environ.get("R2_SECRET_ACCESS_KEY", "")
    if not (account and key_id and secret):
        return None, "缺少 R2_ACCOUNT_ID / R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY"
    client = boto3.client(
        "s3",
        endpoint_url=f"https://{account}.r2.cloudflarestorage.com",
        aws_access_key_id=key_id,
        aws_secret_access_key=secret,
        region_name="auto",
    )
    bucket = os.environ.get("R2_BUCKET") or (cfg.get("r2", {}) or {}).get("bucket", "")
    return (client, bucket), None


def r2_download_url(cfg, bucket, bid, version):
    """生成 downloadURL：使用 {version} 占位符，客户端下载时自动替换。"""
    r2cfg = cfg.get("r2", {}) or {}
    base = (r2cfg.get("publicBaseURL") or "").rstrip("/")
    prefix = (r2cfg.get("keyPrefix") or "ipa").strip("/")
    return f"{base}/{quote(prefix)}/{quote(bid)}/{{version}}.ipa"


def rehost_to_r2(app_id, bid, version, source_url):
    """下载 source_url 的 IPA 并转存 R2，返回 (downloadURL, size, err)。"""
    r2, err = r2_client(CFG)
    if r2 is None:
        return None, 0, err
    client, bucket = r2
    key = f"{(CFG.get('r2', {}) or {}).get('keyPrefix', 'ipa').strip('/')}/{bid}/{version}.ipa"
    with tempfile.TemporaryDirectory() as tmp:
        ipa_path = Path(tmp) / f"{bid}_{version}.ipa"
        log(app_id, f"下载 v{version} -> R2:{key}")
        size = download_to_file(source_url, ipa_path)
        client.upload_file(str(ipa_path), bucket, key)
    return r2_download_url(CFG, bucket, bid, version), size, None


def gh_storage_repo(st):
    """确定 IPA 存储用的 GitHub 仓库：config > GITHUB_REPOSITORY > git remote。"""
    repo = st.get("repo") or os.environ.get("GITHUB_REPOSITORY") or ""
    if repo:
        return repo
    try:
        out = subprocess.run(["git", "remote", "get-url", "origin"], capture_output=True, text=True, timeout=10)
        m = re.search(r"github\.com[:/](.+?)(?:\.git)?/?$", out.stdout.strip())
        if m:
            return m.group(1)
    except OSError:
        pass
    raise ValueError("无法确定存储仓库，请在 storage.repo 中指定")


def gh_token():
    token = os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        raise ValueError("GitHub Release 存储需要 GITHUB_TOKEN（Actions 内置；本地: export GITHUB_TOKEN=$(gh auth token)）")
    return token


def ensure_gh_release(repo, token, tag):
    """获取（或首次创建）存储用 Release 的 id。"""
    headers = gh_headers(token)
    resp = requests.get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=TIMEOUT)
    if resp.status_code == 200:
        return resp.json()["id"]
    if resp.status_code != 404:
        resp.raise_for_status()
    resp = requests.post(
        f"https://api.github.com/repos/{repo}/releases",
        json={"tag_name": tag, "name": tag, "body": "IPA 转存（由 build.py 自动维护，请勿手动修改）"},
        headers=headers, timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()["id"]


def gh_upload_asset(repo, token, release_id, name, path):
    """上传 asset（同名先删，并发安全），返回 GitHub 实际保存的名称和大小。"""
    headers = gh_headers(token)

    def _delete_existing():
        # 并发 run 可能同时上传同名 asset：删除后重查一次，尽量清干净
        assets = gh_paginate(f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100", token)
        for a in assets:
            if a.get("name") == name:
                requests.delete(a["url"], headers=headers, timeout=TIMEOUT).raise_for_status()

    def _post():
        with open(path, "rb") as f:
            return requests.post(
                f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={quote(name)}",
                headers={**headers, "Content-Type": "application/octet-stream"},
                data=f, timeout=1800,
            )

    # 首次尝试：先删同名再上传
    _delete_existing()
    resp = _post()
    # TOCTOU 竞态：两个并发进程都判断 asset 不存在，第二个 POST 会 422 already_exists。
    # 此时重新拉取并强制删除同名 asset 后再试一次。
    if resp.status_code == 422 and "already_exists" in resp.text:
        _delete_existing()
        resp = _post()
    resp.raise_for_status()
    uploaded = resp.json()
    return uploaded.get("name") or name, uploaded.get("size", Path(path).stat().st_size)


def tg_original_asset_name(asset_name):
    """返回上传时参与稳定哈希计算的原始文件名。"""
    return os.path.basename(str(asset_name)).replace("/", "_").replace("\\", "_")


def github_release_asset_name(asset_name):
    """把 Telegram 文件名转为 GitHub Release 接受的 ASCII 名称。"""
    original = tg_original_asset_name(asset_name)
    stem = unicodedata.normalize("NFKC", original)
    stem = stem[:-4] if stem.lower().endswith(".ipa") else stem
    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._-")[:80] or "app"
    digest = hashlib.md5(original.encode("utf-8")).hexdigest()[:8]
    return f"{safe_stem}_{digest}.ipa"


def storage_upload_file(app_id, bid, version, ipa_path, asset_name=None):
    """上传本地 IPA 到配置的存储（github-release / r2），返回 downloadURL。

    asset/key 名含 app_id 前缀：同一 bundleId 的多个变体（如 RyukGram 完整版与
    No-Plugins 版）不会互相覆盖。
    """
    st = CFG.get("storage", {}) or {}
    if st.get("type") == "github-release":
        repo = gh_storage_repo(st)
        token = gh_token()
        tag = st.get("tag") or "ipa-store"
        release_id = ensure_gh_release(repo, token, tag)
        if asset_name:
            # GitHub Release 会拒绝部分 Unicode 资产名；保留可读前缀并附加稳定哈希。
            name = github_release_asset_name(asset_name)
        else:
            name = f"{ascii_slug(app_id)}_{ascii_slug(bid)}_{sanitize_version(version)}.ipa"
        uploaded_name, size = gh_upload_asset(repo, token, release_id, name, ipa_path)
        log(app_id, f"已上传 GitHub Release:{tag}/{uploaded_name} ({size} bytes)")
        return f"https://github.com/{repo}/releases/download/{tag}/{quote(uploaded_name, safe='')}"
    r2, err = r2_client(CFG)
    if r2 is None:
        raise ValueError(f"存储不可用: {err}")
    client, bucket = r2
    key = f"{(CFG.get('r2', {}) or {}).get('keyPrefix', 'ipa').strip('/')}/{app_id}/{bid}/{version}.ipa"
    log(app_id, f"上传 -> R2:{key}")
    client.upload_file(str(ipa_path), bucket, key)
    return r2_download_url(CFG, bucket, bid, version)


def storage_upload_icon(app_id, bid, png_bytes):
    """写入仓库图标目录，返回 raw.githubusercontent.com URL。"""
    if not png_bytes:
        return ""
    try:
        repo = gh_storage_repo(CFG.get("storage", {}) or {})
        name = f"{ascii_slug(app_id)}.png"
        out = ROOT / "assets" / "icons" / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(png_bytes)
        log(app_id, f"已写入图标 assets/icons/{name}")
        return f"https://raw.githubusercontent.com/{repo}/main/assets/icons/{name}"
    except Exception as exc:
        log(app_id, f"图标上传失败: {exc}")
        return ""


def cleanup_legacy_assets():
    """merge 阶段清理未被 app.json 引用的 IPA 资产。

    旧实现只按命名正则删，格式合法但已不被引用的历史 ipa（同 bid 多版本、
    命名规则变更残留）会一直留着。改为以刚写入的 app.json 为准：保留被引用
    的，其余 ipa 一律删除；图标 png 不受影响。
    """
    st = CFG.get("storage", {}) or {}
    if st.get("type") != "github-release":
        return
    try:
        try:
            apps = load_json(APP_JSON_PATH).get("apps") or []
        except (ValueError, OSError):
            log("cleanup", "app.json 不可读，跳过清理（避免误删）")
            return
        referenced = {release_asset_basename(a.get("downloadURL")) for a in apps if isinstance(a, dict)}
        referenced.discard("")
        if not referenced:
            log("cleanup", "app.json 无任何下载链接，跳过清理（避免误删）")
            return
        repo = gh_storage_repo(st)
        token = gh_token()
        tag = st.get("tag") or "ipa-store"
        headers = gh_headers(token)
        resp = requests.get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=TIMEOUT)
        if resp.status_code != 200:
            return
        release = resp.json()
        release_id = release.get("id")
        assets = gh_paginate(f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100", token) if release_id else []
        removed = 0
        for a in assets:
            name = a.get("name") or ""
            if name.lower().endswith(".ipa") and name not in referenced:
                dl = requests.delete(a["url"], headers=headers, timeout=TIMEOUT)
                if dl.status_code < 300:
                    removed += 1
        if removed:
            log("cleanup", f"已清理 {removed} 个未被引用的 IPA 资产")
    except Exception as exc:
        log("cleanup", f"清理旧资产失败（忽略）: {exc}")


def release_asset_basename(url):
    """从原始或带镜像前缀的下载链接中提取 Release 资产名。"""
    return unquote(str(url or "").split("?", 1)[0].rsplit("/", 1)[-1])


def cmd_repair_assets(dry_run=False):
    """按 Telegram 原始文件名哈希修复 app.json 中失效的 Release 引用。"""
    global CFG
    CFG = load_json(CONFIG_PATH)
    st = CFG.get("storage", {}) or {}
    if st.get("type") != "github-release":
        raise ValueError("当前仅支持修复 github-release 存储")
    repo = gh_storage_repo(st)
    token = gh_token()
    tag = st.get("tag") or "ipa-store"
    release_prefix = f"https://github.com/{repo}/releases/download/{tag}/"
    headers = gh_headers(token)
    resp = requests.get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=TIMEOUT)
    resp.raise_for_status()
    release_id = resp.json()["id"]
    assets = gh_paginate(f"https://api.github.com/repos/{repo}/releases/{release_id}/assets?per_page=100", token)
    asset_names = {str(a.get("name") or "") for a in assets if str(a.get("name") or "").lower().endswith(".ipa")}
    source = load_json(APP_JSON_PATH)
    apps = source.get("apps") or []
    tg_state = load_tg_state_file()
    configured = {str(a.get("id") or ""): a for a in enabled_apps()}
    fixed = []
    unresolved = []
    for app in apps:
        if not isinstance(app, dict):
            continue
        app_id = str(app.get("id") or "")
        url = str(app.get("downloadURL") or "")
        if release_prefix not in url:
            continue
        current_name = release_asset_basename(url)
        if not current_name or current_name in asset_names:
            continue
        app_cfg = configured.get(app_id) or {}
        if not app_cfg.get("telegram"):
            unresolved.append((app_id, current_name, "非 Telegram 来源"))
            continue
        state_key = f"{(app_cfg.get('telegram') or {}).get('channel', '')}#{app_id}"
        state = _tg_state_for_app(tg_state, state_key)
        if not state:
            state = next(
                (v for k, v in (tg_state.get("apps") or {}).items()
                 if isinstance(k, str) and k.endswith(f"#{app_id}") and isinstance(v, dict)),
                None,
            )
        original = tg_original_asset_name((state or {}).get("file_name") or "")
        if not original:
            unresolved.append((app_id, current_name, "Telegram 缓存缺少原始文件名"))
            continue
        digest = hashlib.md5(original.encode("utf-8")).hexdigest()[:8]
        candidates = sorted(name for name in asset_names if name.endswith(f"_{digest}.ipa"))
        if len(candidates) != 1:
            unresolved.append((app_id, current_name, f"哈希 {digest} 匹配到 {len(candidates)} 个资产"))
            continue
        replacement = candidates[0]
        if not url.rsplit("/", 1)[0]:
            unresolved.append((app_id, current_name, "下载链接缺少路径前缀"))
            continue
        app["downloadURL"] = f"{url.rsplit('/', 1)[0]}/{quote(replacement, safe='')}"
        fixed.append((app_id, current_name, replacement))
    mode = "模拟" if dry_run else "已修复"
    for app_id, old_name, new_name in fixed:
        log("repair", f"[{mode}] {app_id}: {old_name} -> {new_name}")
    for app_id, name, reason in unresolved:
        log("repair", f"未修复 {app_id}: {name}（{reason}）")
    if fixed and not dry_run:
        save_json(APP_JSON_PATH, source)
    log("repair", f"失效引用 {len(fixed) + len(unresolved)} 个：{mode} {len(fixed)} 个，未修复 {len(unresolved)} 个")


def rehost_to_storage(app_id, bid, version, source_url):
    """下载 source_url 的 IPA 并转存到配置的存储，返回 (downloadURL, size, err)。"""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            ipa_path = Path(tmp) / f"{bid}_{version}.ipa"
            log(app_id, f"下载 v{version} 到临时目录")
            size = download_to_file(source_url, ipa_path)
            url = storage_upload_file(app_id, bid, version, ipa_path)
        return url, size, None
    except Exception as exc:
        return None, 0, str(exc)


def download_to_file(url, dest):
    with requests.get(url, headers={"User-Agent": UA}, stream=True, timeout=TIMEOUT) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    return Path(dest).stat().st_size


def build_entry(app_cfg, bid, meta, download_url, size):
    entry = {
        "name": app_cfg.get("name") or "",
        "bundleIdentifier": bid,
        "developerName": app_cfg.get("developerName") or meta.get("developerName") or "",
        "version": str(meta.get("version") or ""),
        "versionDate": meta.get("versionDate") or datetime.now(timezone.utc).isoformat(),
        "versionDescription": app_cfg.get("versionDescription") or meta.get("versionDescription") or "",
        "downloadURL": download_url,
        "localizedDescription": app_cfg.get("localizedDescription") or meta.get("localizedDescription") or "",
        "iconURL": app_cfg.get("iconURL") or meta.get("iconURL") or "",
        "tintColor": app_cfg.get("tintColor") or meta.get("tintColor") or "",
        "size": int(size or 0),
        "type": 1,
    }
    return entry


def process_json_app(app_cfg, existing_by_bid):
    bid_cfg = (app_cfg.get("updateSource") or {}).get("bundleIdentifier", "")
    src = app_cfg["updateSource"]
    data = fetch_json(src["url"])
    if src.get("type") == "altstore":
        bid, meta = pick_altstore(data, bid_cfg)
    else:
        bid, meta = pick_esign(data, bid_cfg)
    existing = existing_by_bid.get(bid)  # JSON 模式的 bid 来自更新源，抓到后再查旧条目
    if not meta.get("version") or not meta.get("downloadURL"):
        raise ValueError("更新源缺少 version 或 downloadURL")
    if existing and existing.get("version") == str(meta["version"]):
        log(app_cfg["id"], f"无更新 (v{meta['version']})")
        return None  # 无变化，沿用现有条目

    version = sanitize_version(meta["version"])
    url, size, err = rehost_to_storage(app_cfg["id"], bid, version, meta["downloadURL"])
    if err:
        # 转存失败：JSON 源退回原始直链（可能失效），TG 源必须转存
        log(app_cfg["id"], f"转存失败({err})，退回原始直链")
        return build_entry(app_cfg, bid, meta, meta["downloadURL"], meta.get("size"))
    log(app_cfg["id"], f"已上传 (v{meta['version']}, {size} bytes)")
    return build_entry(app_cfg, bid, meta, url, size)


def process_gh_release(app_cfg, existing):
    src = app_cfg["updateSource"]
    meta = pick_github_release(src)
    version = sanitize_version(meta["version"])
    if existing and existing.get("version") == str(meta["version"]):
        # 无更新：上游无更新日志时用 App Store 官方说明补齐（补齐后非空不再查询，保持幂等）
        if not existing.get("versionDescription") and not app_cfg.get("versionDescription"):
            notes = itunes_release_notes(existing.get("bundleIdentifier") or app_cfg.get("bundleIdentifier") or "")
            if notes:
                existing["versionDescription"] = notes
                log(app_cfg["id"], "已补 App Store 官方更新说明")
        log(app_cfg["id"], f"无更新 (v{meta['version']})")
        return existing

    bid = app_cfg.get("bundleIdentifier") or ""
    if not bid:  # GitHub Release 元数据不含 bundleId，未配置时从 IPA 自动解析
        log(app_cfg["id"], "未配置 bundleIdentifier，从 IPA 自动解析")
        bid = resolve_bundle_id_from_ipa(meta["downloadURL"])
        log(app_cfg["id"], f"解析到 bundleIdentifier: {bid}")

    if not src.get("rehost"):  # Release 直链永久有效，默认直接引用不转存
        log(app_cfg["id"], f"使用 GitHub 直链 (v{meta['version']})")
        if not meta.get("versionDescription"):
            meta["versionDescription"] = itunes_release_notes(bid)
        return build_entry(app_cfg, bid, meta, meta["downloadURL"], meta.get("size"))

    url, size, err = rehost_to_storage(app_cfg["id"], bid, version, meta["downloadURL"])
    if err:
        raise ValueError(f"rehost=true 但转存失败: {err}")
    log(app_cfg["id"], f"已转存 (v{meta['version']}, {size} bytes)")
    return build_entry(app_cfg, bid, meta, url, size)


def _tg_state_for_app(tg_state, app_id):
    apps_state = tg_state.get("apps") if isinstance(tg_state, dict) else None
    return apps_state.get(app_id) if isinstance(apps_state, dict) else None


def _tg_state_update(tg_state, app_id, info, version, existing_version=""):
    if not isinstance(tg_state, dict):
        return
    state = dict(_tg_state_for_app(tg_state, app_id) or {})
    state.update({
        "version": str(version or existing_version or state.get("version") or ""),
        "file_name": str(info.get("file_name") or state.get("file_name") or ""),
        "message_id": int(info.get("message_id") or state.get("message_id") or 0),
        "last_message_id": max(
            int(state.get("last_message_id") or 0),
            int(info.get("message_id") or 0),
        ),
    })
    merge_tg_app_state(tg_state, app_id, state)


def _tg_cached_info(channel, state, messages=None):
    """按缓存构造“未变化”的匹配信息，避免没有新消息时重新下载频道文件。"""
    message_id = int((state or {}).get("message_id") or 0)
    file_name = str((state or {}).get("file_name") or "")
    if not file_name:
        return None
    if messages is not None:
        for info in messages:
            if int(info.get("message_id") or 0) == message_id or info.get("file_name") == file_name:
                return info
    return {
        "file_name": file_name,
        "size": 0,
        "date": datetime.now(timezone.utc),
        "caption": "",
        "message": None,
        "message_id": message_id,
        "channel": channel,
        "cached": True,
    }


def _tg_variant_pattern(token):
    if token.isascii():
        return re.compile(rf"(?<![a-z]){re.escape(token)}(?![a-z])")
    return re.compile(re.escape(token))


AUTO_VARIANT_RAW = (
    "Plus@巨魔商店",
    "助手@巨魔商店",
    "No-Plugins",
    "noplugins",
    "sideloaded",
    "InstaOLED",
    "RedditFilter",
    "ThreadSaver",
    "AppAssassin",
    "YouMod",
    "IGFormat",
    "Regram",
    "Theta",
    "NFB+TWI",
    "优化版本",
    "优化增强",
    "代理工具版",
    "自带隧道版",
    "永久会员",
    "解锁会员",
    "福利软件",
    "全功能",
    "iOS宝藏",
    "巨魔商店",
    "@巨魔商店",
    "秋名山",
    "汉化",
    "净化",
    "酷卡",
    "PRO",
    "NFB",
)
AUTO_VARIANT_RULES = tuple(
    (_tg_variant_pattern(token.lower()), canonical)
    for token, canonical in (
        (token, "no-plugins" if token.lower() in ("no-plugins", "noplugins") else token.lower())
        for token in AUTO_VARIANT_RAW
    )
)
AUTO_VERSION_RE = re.compile(r"(?<![A-Za-z0-9])v?\d+(?:[._]\d+)+(?:\([^)]*\))?", re.I)


def _tg_normalize_key(text):
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    return "".join(ch for ch in text if ch.isalnum())


def _tg_group_key(file_name):
    """把 IPA 文件名归并为（应用基础名, 变体）分组键。"""
    stem = os.path.basename(str(file_name or ""))
    stem = stem[:-4] if stem.lower().endswith(".ipa") else stem
    work = unicodedata.normalize("NFKC", stem).lower()
    work = re.sub(r"^(?:🄷🅆\s+|\[tg@[^\]]+\])", "", work)
    variants = []
    for rule, canonical in AUTO_VARIANT_RULES:
        if rule.search(work):
            variants.append(canonical)
            work = rule.sub(" ", work, count=1)
    match = AUTO_VERSION_RE.search(work)
    base_part = work[:match.start()] if match else work
    base_part = re.sub(r"[-_.\s@\[\]()]+$", "", base_part)
    if "." in base_part:
        tail = base_part.rsplit(".", 1)[-1]
        if _tg_normalize_key(tail):
            base_part = tail
    base = _tg_normalize_key(base_part) or _tg_normalize_key(stem)
    return base, "+".join(sorted(set(variants)))


def _tg_display_name(file_name, variant):
    stem = os.path.basename(str(file_name or ""))
    stem = stem[:-4] if stem.lower().endswith(".ipa") else stem
    stem = re.sub(r"^(?:🄷🅆\s+|\[TG@[^\]]+\])", "", stem, flags=re.I)
    match = AUTO_VERSION_RE.search(stem)
    name = stem[:match.start()] if match else stem
    for token in AUTO_VARIANT_RAW:
        name = re.sub(re.escape(token), "", name, flags=re.I)
    name = re.sub(r"[-_.\s@\[\]()]+$", "", name).strip(" -_.@[]()")
    if "." in name:
        name = name.rsplit(".", 1)[-1]
    if not name:
        name = "Telegram App"
    return f"{name} ({variant})" if variant else name


def _tg_version_key(info):
    match = re.search(r"(\d+(?:[._]\d+)+)", str(info.get("file_name") or ""))
    nums = tuple(int(x) for x in re.findall(r"\d+", match.group(1))) if match else ()
    return nums, int(info.get("message_id") or 0)


def _tg_auto_id(channel, base, variant):
    key = f"{tgm.normalize_channel(channel)}|{base}|{variant}"
    readable = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:28] or "app"
    if variant:
        readable += "-" + re.sub(r"[^a-z0-9]+", "-", variant).strip("-")[:20]
    return f"tg-{readable}-{hashlib.md5(key.encode('utf-8')).hexdigest()[:8]}"


def _tg_filename_pattern(file_name):
    """精确匹配一个文件名，同时兼容频道中的大小写/全半角差异。"""
    name = str(file_name or "")
    escaped = re.escape(name)
    return f"(?i)^{escaped}$"


def _tg_config_aliases(app_cfg):
    aliases = {
        _tg_normalize_key(app_cfg.get("name")),
        _tg_normalize_key(app_cfg.get("id")),
    }
    bundle = str(app_cfg.get("bundleIdentifier") or "").strip()
    if bundle:
        aliases.add(_tg_normalize_key(bundle.rsplit(".", 1)[-1]))
    aliases.discard("")
    return aliases


def discover_telegram_apps(channel, messages, tg_apps):
    """按频道全量消息发现应用，并返回 {app_id: 最新文件}。

    手工配置继续优先使用；已有自动配置按 discoveryKey 延续。剩余文件按基础名
    和变体归并，取版本最高（并列取消息 ID 最大）的一个生成新配置。
    """
    channel_key = tgm.normalize_channel(channel)
    manual = []
    auto_by_key = {}
    for app_cfg in tg_apps:
        tg_cfg = app_cfg.get("telegram") or {}
        if app_cfg.get("autoDiscovered") and app_cfg.get("discoveryKey"):
            auto_by_key[str(app_cfg["discoveryKey"])] = app_cfg
            continue
        try:
            pattern = re.compile(tg_cfg.get("filenamePattern") or r"(?i)\.ipa$")
        except re.error:
            continue
        manual.append((app_cfg, pattern))

    base_aliases = {}
    for app_cfg, _ in manual:
        app_id = str(app_cfg.get("id") or "")
        for alias in _tg_config_aliases(app_cfg):
            base_aliases.setdefault(alias, set()).add(app_id)

    assigned = {}
    key_to_id = {}
    unassigned = []
    for info in messages or []:
        base, variant = _tg_group_key(info.get("file_name"))
        group_key = f"{channel_key}|{base}|{variant}"
        auto_cfg = auto_by_key.get(group_key)
        if auto_cfg:
            assigned.setdefault(str(auto_cfg.get("id") or ""), []).append(info)
            continue
        matched = next((cfg for cfg, pattern in manual if pattern.search(str(info.get("file_name") or ""))), None)
        if matched:
            app_id = str(matched.get("id") or "")
            assigned.setdefault(app_id, []).append(info)
            key_to_id.setdefault((base, variant), app_id)
            continue
        unassigned.append((info, base, variant, group_key))

    new_groups = {}
    for info, base, variant, group_key in unassigned:
        app_id = key_to_id.get((base, variant))
        if not app_id and not variant and len(base_aliases.get(base) or ()) == 1:
            app_id = next(iter(base_aliases[base]))
        # 手工配置的文件名规则可能过窄（频道改名/加后缀），按基础名别名兜底匹配
        if not app_id and len(base_aliases.get(base) or ()) == 1:
            app_id = next(iter(base_aliases[base]))
        if app_id:
            assigned.setdefault(app_id, []).append(info)
            key_to_id.setdefault((base, variant), app_id)
        else:
            new_groups.setdefault(group_key, (base, variant, []))[2].append(info)

    selected = {}
    for app_id, infos in assigned.items():
        if infos:
            selected[app_id] = max(infos, key=_tg_version_key)

    for group_key, (base, variant, infos) in new_groups.items():
        info = max(infos, key=_tg_version_key)
        app_id = _tg_auto_id(channel, base, variant)
        app_cfg = {
            "id": app_id,
            "name": _tg_display_name(info.get("file_name"), variant),
            "iconURL": "",
            "tintColor": "",
            "developerName": "",
            "localizedDescription": "",
            "versionDescription": "",
            "bundleIdentifier": "",
            "updateSource": None,
            "telegram": {
                "channel": channel,
                "filenamePattern": _tg_filename_pattern(info.get("file_name")),
                "versionPattern": r"(\d+(?:[._]\d+)+)",
                "limit": 2000,
            },
            "enabled": True,
            "autoDiscovered": True,
            "discoveryKey": group_key,
        }
        tg_apps.append(app_cfg)
        selected[app_id] = info

    for app_cfg in tg_apps:
        if not app_cfg.get("autoDiscovered"):
            continue
        info = selected.get(str(app_cfg.get("id") or ""))
        if info:
            app_cfg["telegram"]["filenamePattern"] = _tg_filename_pattern(info.get("file_name"))
    return selected


def process_tg_app(app_cfg, existing, tg_state=None, channel_messages=None, channel=None, download_fn=None,
                   state_key=None, selected_info=None):
    tg_cfg = app_cfg["telegram"]
    app_id = str(app_cfg.get("id") or app_cfg.get("name") or "")
    state_key = str(state_key or app_id)
    bid = app_cfg.get("bundleIdentifier")
    if not bid and existing and existing.get("bundleIdentifier"):
        bid = existing["bundleIdentifier"]  # 首次解析后沿用旧条目的 bid；首次无旧条目则下载后再解析
    vp = tg_cfg.get("versionPattern")
    channel = channel or tg_cfg.get("channel", "")
    pattern = tg_cfg.get("filenamePattern") or r"(?i)\.ipa$"
    limit = int(tg_cfg.get("limit") or 100)
    state = _tg_state_for_app(tg_state, state_key)
    if not state:
        state = _tg_state_for_app(tg_state, app_id)
    if not state:
        for key, item in ((tg_state or {}).get("apps") or {}).items():
            if isinstance(key, str) and key.endswith(f"#{app_id}") and isinstance(item, dict):
                state = item
                state_key = key
                break
    min_id = int((state or {}).get("last_message_id") or 0)
    cache_version = str((state or {}).get("version") or "")
    cache_file = str((state or {}).get("file_name") or "")
    if selected_info is not None:
        info = selected_info
    elif channel_messages is not None:
        info = tgm.match_channel_ips(channel_messages, filename_pattern=pattern,
                                     version_pattern=vp)
        if info is None:
            info = _tg_cached_info(channel, state, channel_messages)
    else:
        info = tgm.find_latest_ipa(channel=channel, filename_pattern=pattern,
                                   version_pattern=vp, limit=limit, min_id=min_id, max_id=0)
    if info is None and min_id and channel_messages is None:
        log(app_cfg["id"], f"增量窗口无匹配，回退全量窗口 (min_id={min_id})")
        info = tgm.find_latest_ipa(channel=channel, filename_pattern=pattern,
                                   version_pattern=vp, limit=limit, min_id=0, max_id=0)
    if info is None:
        raise ValueError("频道中未找到匹配的 .ipa 文件")
    cache_hit = bool(cache_version and cache_file
                     and cache_version == str((existing or {}).get("version") or "")
                     and cache_file == info.get("file_name"))
    old_url = str((existing or {}).get("downloadURL") or "")
    old_icon = str((existing or {}).get("iconURL") or "")
    tg_name_ok = bool(old_url.lower().endswith(".ipa"))
    tg_icon_ok = bool(
        old_icon
        and "/assets/icons/" in old_icon
        and "mzstatic.com" not in old_icon
        and (
            ROOT / "assets" / "icons" / f"{ascii_slug(app_id)}.png"
        ).exists()
    )
    if cache_hit and existing and tg_name_ok and tg_icon_ok:
        log(app_cfg["id"], f"缓存命中，版本未变 (v{cache_version})")
        return None
    force_fix = False
    if cache_hit:
        log(app_cfg["id"], "缓存命中，但资源命名或图标来源需修复，重新转存")
        force_fix = True
    _tg_state_update(tg_state, state_key, info, cache_version or (existing or {}).get("version") or "")

    m = re.search(vp, info["file_name"]) if vp else re.search(r"(\d+(?:\.\d+)+)", info["file_name"])
    version = m.group(1) if m else info["date"].strftime("%Y%m%d")
    version = sanitize_version(version)
    if existing and existing.get("version") == version and not force_fix:
        needs_fix = (not tg_name_ok
                     or not tg_icon_ok
                     or not old_icon
                     or "icons/source.png" in old_icon)
        if not needs_fix:
            log(app_cfg["id"], f"无更新 (v{version})")
            return None
        log(app_cfg["id"], "版本未变，但链接或图标需修复，重新转存")

    tmpdir = tempfile.mkdtemp()
    try:
        log(app_cfg["id"], f"下载 {info['file_name']} 到临时目录")
        if download_fn:
            downloaded = download_fn(channel, info.get("message_id"), tmpdir)
        elif info.get("cached") and not info.get("message"):
            downloaded = tgm.download_message_by_id(channel, info.get("message_id"), tmpdir)
        else:
            downloaded = tgm.download_message_file(info, tmpdir)
        ipa_path = Path(downloaded)
        size = ipa_path.stat().st_size
        if not bid:  # TG 消息不含 bundleId，未配置时从 IPA 自动解析
            log(app_cfg["id"], "未配置 bundleIdentifier，从 IPA 自动解析")
            bid = resolve_bundle_id_from_ipa_file(ipa_path)
            log(app_cfg["id"], f"解析到 bundleIdentifier: {bid}")
        ipa_meta = read_ipa_metadata(ipa_path)
        if not bid:
            bid = ipa_meta.get("bundle_identifier") or bid
        url = storage_upload_file(app_cfg["id"], bid, version, ipa_path,
                                  asset_name=info.get("file_name"))
        ipa_icon = extract_icon_from_ipa(ipa_path)
        icon_url = (app_cfg.get("iconURL")
                    or (storage_upload_icon(app_cfg["id"], bid, ipa_icon) if ipa_icon else "")
                    or itunes_artwork(bid))
        if icon_url:
            log(app_cfg["id"], f"图标: {icon_url}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    meta = {
        "display_name": ipa_meta.get("display_name") or "",
        "version": version,
        "versionDate": info["date"].astimezone(timezone.utc).isoformat(),
        "versionDescription": (info.get("caption") or "")[:500],
        "size": size,
        "iconURL": icon_url, "tintColor": "", "developerName": "", "localizedDescription": "",
    }
    log(app_cfg["id"], f"已转存 (v{version}, {size} bytes)")
    _tg_state_update(tg_state, state_key, info, version, version)
    entry = build_entry(app_cfg, bid, meta, url, size)
    if meta.get("display_name"):
        entry["name"] = meta["display_name"]
    return entry


def load_existing_maps():
    """读现有 app.json，返回 (by_bundleId, by_name, by_id) 三张旧条目查找表。"""
    apps = []
    if APP_JSON_PATH.exists():
        try:
            apps = load_json(APP_JSON_PATH).get("apps") or []
        except (ValueError, OSError):
            log("app.json", "现有 app.json 解析失败，忽略")
    valid = dedupe_apps([a for a in apps if isinstance(a, dict)])
    return (
        {a.get("bundleIdentifier"): a for a in valid},
        {a.get("name"): a for a in valid},
        {str(a.get("id") or "").strip(): a for a in valid if str(a.get("id") or "").strip()},
    )


def find_existing(app_cfg, existing_by_bid, existing_by_name, existing_by_id=None):
    """预查旧条目：id 精确匹配；bid 精确匹配；TG 变体按资产名前缀匹配；JSON 模式用 name 兜底。"""
    app_id = str(app_cfg.get("id") or "").strip()
    aid = ascii_slug(app_id)
    existing = None
    if app_id and existing_by_id:
        existing = existing_by_id.get(app_id)
        if existing is not None:
            return existing
    cfg_bid = str(app_cfg.get("bundleIdentifier") or "").strip()
    if existing is None and cfg_bid:
        existing = existing_by_bid.get(app_cfg.get("bundleIdentifier") or "")
    if existing is None and aid:
        prefix_matches = [e for e in existing_by_bid.values()
                          if isinstance(e, dict)
                          and str(e.get("downloadURL") or "").rsplit("/", 1)[-1].rsplit("_", 2)[0] == aid]
        if prefix_matches:
            existing = prefix_matches[0]
    if existing is None:
        existing = existing_by_name.get(app_cfg.get("name") or "")
    return existing


def load_tg_state(raw):
    """读取 Telegram 增量缓存；兼容旧版按频道保存的 _tgState。"""
    if not isinstance(raw, dict):
        return {}
    if isinstance(raw.get("apps"), dict) or isinstance(raw.get("channels"), dict):
        result = {"apps": {str(k): dict(v) for k, v in (raw.get("apps") or {}).items() if isinstance(v, dict)}}
        if isinstance(raw.get("channels"), dict):
            result["channels"] = {str(k): dict(v) for k, v in raw["channels"].items() if isinstance(v, dict)}
        return result
    state = {}
    for channel, item in raw.items():
        if isinstance(item, dict):
            state.setdefault("apps", {})[str(channel)] = dict(item)
    return state


def load_tg_state_file():
    if not TG_STATE_PATH.exists():
        return {}
    try:
        data = load_json(TG_STATE_PATH)
    except (ValueError, OSError):
        log("tg_state", "现有 tg_state.json 解析失败，忽略")
        return {}
    return load_tg_state(data) if isinstance(data, dict) else {}


def save_tg_state(state):
    if not isinstance(state, dict):
        return
    TG_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    save_json(TG_STATE_PATH, state)


def merge_tg_app_state(base, app_id, state):
    apps = base.setdefault("apps", {})
    apps[str(app_id)] = dict(state)
    return base


def merge_tg_state(base, incoming):
    """合并完整 Telegram 状态（apps + channels），供批量片段汇总使用。"""
    if not isinstance(base, dict) or not isinstance(incoming, dict):
        return base
    incoming = load_tg_state(incoming)
    for key, item in (incoming.get("apps") or {}).items():
        merge_tg_app_state(base, key, item)
    for key, item in (incoming.get("channels") or {}).items():
        current = dict((base.get("channels") or {}).get(key) or {})
        current.update(item or {})
        base.setdefault("channels", {})[str(key)] = current
    return base


STATIC_FIELDS = ("name", "developerName", "localizedDescription", "iconURL", "tintColor", "versionDescription")


def refresh_static_fields(entry, app_cfg):
    """把 config 中的静态展示字段刷新进条目。

    沿用旧条目（无更新/失败回落）时，config 里改名/图标/描述等变更也能生效；
    config 留空的字段不覆盖（保留来源动态值，如 TG caption）。
    """
    if not isinstance(entry, dict):
        return entry
    for f in STATIC_FIELDS:
        # Telegram 包内读取到的真实应用名优先于配置中的手工名称。
        if f == "name" and app_cfg.get("telegram") and entry.get("name"):
            continue
        v = app_cfg.get(f)
        if v:
            entry[f] = v
    return entry


def process_one(app_cfg, existing, existing_by_bid, tg_state=None, state_key=None):
    """处理单个 App，返回 (entry, error)。

    entry 为本次最新条目；无更新或失败时回落 existing（可能为 None）。
    error 非 None 表示本轮处理失败（条目仍是旧值）。
    """
    app_id = app_cfg.get("id") or app_cfg.get("name") or "unknown"
    try:
        if app_cfg.get("updateSource"):
            stype = str((app_cfg["updateSource"] or {}).get("type") or "esign").lower()
            if stype in ("github-release", "githubrelease"):
                entry = process_gh_release(app_cfg, existing)
            else:
                entry = process_json_app(app_cfg, existing_by_bid)
        elif app_cfg.get("telegram"):
            entry = process_tg_app(app_cfg, existing, tg_state, state_key=state_key)
        else:
            raise ValueError("配置缺少 updateSource 或 telegram")
        return refresh_static_fields(entry if entry is not None else existing, app_cfg), None
    except Exception as exc:  # 失败容错：保留旧条目，不让单点故障毁掉整个源
        log(app_id, f"失败: {exc}")
        return refresh_static_fields(existing, app_cfg), str(exc)


def apply_download_mirror(url):
    """给 GitHub release 直链套加速镜像前缀（国内下载优化）。

    幂等：无论传入裸链接还是带旧镜像前缀的链接，都归一化为
    <当前镜像><裸链接>；未配置镜像时剥离旧前缀还原直链。
    非 github.com 链接不处理。在 render_source 输出层统一应用，
    因此切换/清除镜像只改 config，下一轮扫描自动生效。
    """
    if not url or "github.com/" not in url:
        return url
    if "https://github.com/" in url:
        bare = "https://github.com/" + url.split("https://github.com/", 1)[1]
    elif "http://github.com/" in url:
        bare = "https://github.com/" + url.split("http://github.com/", 1)[1]
    else:
        return url
    mirror = str(CFG.get("downloadMirror") or "").strip()
    if mirror and not mirror.endswith("/"):
        mirror += "/"
    return mirror + bare if mirror else bare


def render_source(entries):
    src = CFG.get("source", {})
    out = {k: src.get(k, "") for k in ("name", "identifier", "sourceURL")}
    out["apps"] = dedupe_apps(entries)
    for opt in ("iconURL", "website", "tintColor"):
        if src.get(opt):
            out[opt] = src[opt]
    for e in out["apps"]:
        if isinstance(e, dict) and e.get("downloadURL"):
            e["downloadURL"] = apply_download_mirror(e["downloadURL"])
    return out


def _version_key(version):
    """把版本号拆成整数段比较，避免 6.10 被字符串比较误判小于 6.2。"""
    values = []
    for part in re.split(r"[^0-9]+", str(version or "")):
        if part:
            values.append(int(part))
    return tuple(values)


def dedupe_apps(entries):
    """同应用只保留最新版本：id 相同视为同应用；无 id 时按 bundleIdentifier 兜底，再按名称兜底。"""
    selected = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        app_id = str(entry.get("id") or "").strip()
        bid = str(entry.get("bundleIdentifier") or "").strip()
        if app_id:
            key = ("id", app_id)
        elif bid:
            key = ("bid", bid)
        else:
            key = ("name", str(entry.get("name") or "").strip())
        rank = (
            _version_key(entry.get("version")),
            str(entry.get("versionDate") or ""),
            float(entry.get("size") or 0),
            -index,
        )
        old = selected.get(key)
        if old is None or rank > old[0]:
            selected[key] = (rank, index, entry)
    return [item[2] for item in sorted(selected.values(), key=lambda item: item[1])]


def enabled_apps():
    return [a for a in CFG.get("apps", []) if a.get("enabled") is not False]


def judge_status(app_cfg, old, new, err):
    """判定单个 App 本轮状态，返回 (status, old_v, new_v)。

    status: updated / unchanged / failed / missing / absent。
    对比基于同样经过 refresh_static_fields 的新旧条目，config 静态字段变更不误报为更新。
    """
    old_r = refresh_static_fields(dict(old), app_cfg) if isinstance(old, dict) else None
    if isinstance(old_r, dict):
        old_r.pop("_tgState", None)
    old_v = (old_r or {}).get("version") or ""
    if not isinstance(new, dict):
        if err:
            return "failed", old_v, old_v
        return ("absent", old_v, "") if old_r is None else ("unchanged", old_v, old_v)
    if err:
        return "failed", old_v, old_v
    # 片段里 downloadURL 是裸 GitHub 链接，旧条目可能已被上一轮镜像化；对比前两边归一化，避免误报
    def norm(d):
        if not isinstance(d, dict):
            return d
        return {**{k: v for k, v in d.items() if k != "_tgState"},
                "downloadURL": apply_download_mirror(d.get("downloadURL"))}
    changed = norm(new) != norm(old_r)
    return ("updated" if changed else "unchanged"), old_v, new.get("version") or ""


BJT = timezone(timedelta(hours=8))  # 北京时间（用于日志/变更记录展示）
CHANGELOG_KEEP = 60  # CHANGELOG.md 保留最近轮数
README_MARK_START = "<!-- changelog:start -->"  # README 最近更新区块边界
README_MARK_END = "<!-- changelog:end -->"


def render_table(rows):
    """渲染各 App 结果表格 + 统计行（不含标题）。"""
    icons = {
        "updated": "🔄 已更新",
        "unchanged": "✅ 无更新",
        "failed": "⚠️ 同步失败（回落旧版本）",
        "missing": "➖ 缺片段（回落旧版本）",
        "absent": "❔ 无旧条目且未产出",
    }
    lines = ["| App | 结果 | 版本 |", "|---|---|---|"]
    for r in rows:
        if r["status"] == "updated":
            ver = f"{r['old_v'] or '∅'} → {r['new_v'] or '∅'}"
        else:
            ver = r["new_v"] or r["old_v"] or "—"
        extra = f"（{r['error']}）" if r.get("error") else ""
        lines.append(f"| {r['name']} | {icons.get(r['status'], r['status'])}{extra} | {ver} |")
    n = lambda s: sum(1 for r in rows if r["status"] == s)
    lines += ["", f"共 {len(rows)} 个 App：更新 {n('updated')} · 无更新 {n('unchanged')} · 失败 {n('failed')} · 缺片段 {n('missing')}"]
    return "\n".join(lines)


def render_summary(rows):
    """本轮 Job Summary（run 页面顶部展示）。"""
    return "## 本轮更新摘要\n\n" + render_table(rows)


def round_head():
    """本轮“时间 · 触发来源”标识行（CHANGELOG 条目与 README 区块共用）。"""
    src = os.environ.get("GITHUB_EVENT_NAME") or "manual"
    return f"{datetime.now(BJT).strftime('%Y-%m-%d %H:%M')} · {src}"


def append_changelog(rows):
    """把本轮结果追加到仓库根 CHANGELOG.md（新条目置顶，保留最近 CHANGELOG_KEEP 轮）。

    这是变更日志的主入口：仓库首页/手机上直接看文件即可，不依赖 Actions 页面。
    """
    src = round_head()
    block = f"## {src}\n\n{render_table(rows)}\n"
    path = Path("CHANGELOG.md")
    if path.exists():
        parts = path.read_text(encoding="utf-8").split("\n## ")
        header, blocks = parts[0], ["## " + p for p in parts[1:]]
    else:
        header = (f"# 更新日志\n\n> 每轮自动检查的结果记录（北京时间，保留最近 {CHANGELOG_KEEP} 轮）。\n")
        blocks = []
    blocks.insert(0, block)
    path.write_text(header + "\n" + "\n".join(blocks[:CHANGELOG_KEEP]), encoding="utf-8")
    log("changelog", f"已写入 CHANGELOG.md（当前 {min(len(blocks), CHANGELOG_KEEP)} 轮记录）")


def update_readme(rows):
    """刷新 README.md 的最近更新区块（标记之间整体替换，仅展示最近一轮，完整历史指向 CHANGELOG）。"""
    path = Path("README.md")
    if not path.exists():
        return
    text = path.read_text(encoding="utf-8")
    start = text.find(README_MARK_START)
    end = text.find(README_MARK_END)
    if start == -1 or end == -1 or end < start:
        log("readme", "README.md 缺少 changelog 标记，跳过刷新")
        return
    inner = f"### {round_head()}\n\n{render_table(rows)}\n\n**[完整更新日志 →](CHANGELOG.md)**\n"
    path.write_text(text[:start] + README_MARK_START + "\n" + inner + text[end:], encoding="utf-8")
    log("readme", "已刷新 README.md 最近更新区块")


def commit_message(rows):
    """本轮 commit message：有更新列清单，无更新也明确记录例行检查结果。"""
    now = datetime.now(BJT).strftime("%m-%d %H:%M")
    ups = [r for r in rows if r["status"] == "updated"]
    if ups:
        names = ", ".join(f"{r['name']} {r['old_v']}→{r['new_v']}" for r in ups[:3])
        if len(ups) > 3:
            names += f" 等 {len(ups)} 个"
        return f"chore: 更新 {names}（{now} 北京）"
    bad = [r for r in rows if r["status"] in ("failed", "missing")]
    if bad:
        names = ", ".join(r["name"] for r in bad[:3]) + (f" 等 {len(bad)} 个" if len(bad) > 3 else "")
        note = f"，{names} 异常回落"
    else:
        note = ""
    return f"chore: 例行检查 — 全部无更新{note}（{now} 北京）"


def write_summary(markdown, frag_dir=None):
    """写入 GitHub Job Summary（run 页面顶部展示）；本地无该环境变量时打印。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(markdown + "\n")
    else:
        print(markdown)


def main():
    """全量模式：一轮处理所有 App 并写出 app.json（本地调试用；Actions 走粒子模式）。"""
    global CFG
    CFG = load_json(CONFIG_PATH)
    existing_by_bid, existing_by_name, existing_by_id = load_existing_maps()
    persisted_tg_state = load_tg_state_file()

    entries, failed = [], []
    rows = []
    for app_cfg in enabled_apps():
        app_id = app_cfg.get("id") or app_cfg.get("name") or "unknown"
        existing = find_existing(app_cfg, existing_by_bid, existing_by_name, existing_by_id)
        tg_state = {"apps": dict(persisted_tg_state.get("apps") or {})}
        if isinstance(existing, dict):
            for key, item in (load_tg_state(existing.get("_tgState")).get("apps") or {}).items():
                tg_state["apps"][key] = dict(item)
        entry, err = process_one(app_cfg, existing, existing_by_bid, tg_state)
        if entry is not None and tg_state.get("apps"):
            for key, item in tg_state["apps"].items():
                merge_tg_app_state(persisted_tg_state, key, item)
        if err:
            failed.append(app_id)
        if isinstance(entry, dict):
            entries.append(entry)
        status, old_v, new_v = judge_status(app_cfg, existing, entry if isinstance(entry, dict) else None, err)
        rows.append({"id": app_id, "name": app_cfg.get("name") or app_id, "status": status, "old_v": old_v, "new_v": new_v, "error": err})

    save_json(APP_JSON_PATH, render_source(entries))
    save_tg_state(persisted_tg_state)
    log("summary", f"共 {len(entries)} 个 App，失败 {len(failed)}{': ' + ','.join(failed) if failed else ''}")
    write_summary(render_summary(rows))
    sys.exit(1 if failed else 0)


def backfill_bundle_ids(entries):
    """把本轮解析到的 bundleIdentifier 回写进配置，避免下一轮重复下载整包。

    TG 消息不带 bundleId，未配置时只能下载 IPA 解析（大包每轮多花数分钟）。
    这里只补空值、不改已有值；值来源是本轮已产出的条目，因此与源保持一致。
    """
    by_id = {str(e.get("id") or "").strip(): e for e in entries if isinstance(e, dict)}
    if not by_id:
        return
    changed = []
    for app_cfg in CFG.get("apps", []):
        if not isinstance(app_cfg, dict) or app_cfg.get("enabled") is False:
            continue
        if str(app_cfg.get("bundleIdentifier") or "").strip():
            continue
        entry = by_id.get(str(app_cfg.get("id") or "").strip())
        bid = str((entry or {}).get("bundleIdentifier") or "").strip()
        if not bid:
            continue
        app_cfg["bundleIdentifier"] = bid
        changed.append(f"{app_cfg.get('id')}={bid}")
    if not changed:
        return
    save_json(CONFIG_PATH, CFG)
    log("config", f"已回写 bundleIdentifier: {', '.join(changed)}")


def cmd_only(app_id, fragment_path):
    """粒子模式：只同步单个 App，把结果写入片段文件供 publish 汇总。

    片段内 entry 为 None 表示本轮未能产出可用条目（失败且无旧条目）。
    """
    global CFG
    CFG = load_json(CONFIG_PATH)
    candidates = [a for a in enabled_apps() if (a.get("id") or a.get("name") or "unknown") == app_id]
    if not candidates:
        raise SystemExit(f"未找到启用的 App 配置: {app_id}")
    existing_by_bid, existing_by_name, existing_by_id = load_existing_maps()
    existing = find_existing(candidates[0], existing_by_bid, existing_by_name, existing_by_id)
    tg_state = {}
    state_key = None
    if candidates[0].get("telegram"):
        tg_state = load_tg_state_file()
        if not tg_state and isinstance(existing, dict):
            tg_state = load_tg_state(existing.get("_tgState"))
        channel = (candidates[0].get("telegram") or {}).get("channel", "")
        if channel:
            state_key = f"{channel}#{app_id}"
    entry, err = process_one(candidates[0], existing, existing_by_bid, tg_state, state_key=state_key)
    if not isinstance(entry, dict):
        entry = None
    elif isinstance(entry, dict):
        # 无更新/回落时 entry 可能是同 bundleId 的其它变体，必须写回当前 config id
        entry["id"] = app_id
    frag_path = Path(fragment_path)
    frag_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"id": app_id, "entry": entry, "error": err}
    icon_name = f"{ascii_slug(app_id)}.png"
    icon_path = ROOT / "assets" / "icons" / icon_name
    if icon_path.is_file() and isinstance(entry, dict) and "/assets/icons/" in str(entry.get("iconURL") or ""):
        payload["iconFile"] = icon_name
        payload["iconData"] = base64.b64encode(icon_path.read_bytes()).decode("ascii")
    if tg_state:
        payload["tgState"] = tg_state
    save_json(frag_path, payload)
    log("summary", f"[{app_id}] 片段已写出 -> {frag_path}" + (f" (错误: {err})" if err else ""))
    sys.exit(1 if err else 0)


def cmd_telegram_discover():
    """扫描所有 Telegram 频道，自动补充新应用配置并修复过窄的文件名规则。"""
    global CFG
    CFG = load_json(CONFIG_PATH)
    channels = []
    for app_cfg in CFG.get("apps", []):
        channel = (app_cfg.get("telegram") or {}).get("channel")
        if channel and channel not in channels:
            channels.append(channel)

    added, refreshed = [], []
    for channel in channels:
        try:
            messages = tgm.scan_channel_ips(channel, limit=2000, min_id=0)
        except Exception as exc:
            log("telegram", f"扫描频道失败 {channel}: {exc}")
            continue
        channel_apps = [a for a in CFG.get("apps", [])
                        if (a.get("telegram") or {}).get("channel") == channel]
        known_ids = {str(a.get("id") or "") for a in CFG.get("apps", [])}
        selected = discover_telegram_apps(channel, messages, channel_apps)
        for app_cfg in channel_apps:
            app_id = str(app_cfg.get("id") or "")
            if app_cfg.get("autoDiscovered") and app_id not in known_ids:
                CFG["apps"].append(app_cfg)
                known_ids.add(app_id)
                added.append(app_id)
        for app_cfg in channel_apps:
            if app_cfg.get("autoDiscovered"):
                continue
            info = selected.get(str(app_cfg.get("id") or ""))
            if not info:
                continue
            pattern = (app_cfg.get("telegram") or {}).get("filenamePattern") or ""
            try:
                matched = bool(re.search(pattern, str(info.get("file_name") or ""))) if pattern else True
            except re.error:
                matched = False
            if not matched:
                app_cfg["telegram"]["filenamePattern"] = _tg_filename_pattern(info.get("file_name"))
                refreshed.append(str(app_cfg.get("id") or ""))

    save_json(CONFIG_PATH, CFG)
    log("summary", f"Telegram 发现完成：新增 {len(added)} 个，修复文件名规则 {len(refreshed)} 个"
                   + (f"（新增: {', '.join(added)}）" if added else "")
                   + (f"（修复: {', '.join(refreshed)}）" if refreshed else ""))


def cmd_telegram_all(frag_dir):
    """批量同步所有 Telegram App：每个频道只扫描一次，按缓存游标增量检查。"""
    global CFG
    CFG = load_json(CONFIG_PATH)
    existing_by_bid, existing_by_name, existing_by_id = load_existing_maps()
    persisted_tg_state = load_tg_state_file()
    tg_apps = [a for a in enabled_apps() if a.get("telegram")]
    by_channel = {}
    for app_cfg in tg_apps:
        channel = (app_cfg.get("telegram") or {}).get("channel", "")
        by_channel.setdefault(channel, []).append(app_cfg)

    frag_dir = Path(frag_dir)
    frag_dir.mkdir(parents=True, exist_ok=True)
    failed = []
    for channel, channel_apps in by_channel.items():
        channel_state = ((persisted_tg_state.get("channels") or {}).get(channel) or {})
        channel_seen = int(channel_state.get("last_message_id") or 0)
        try:
            # 全量发现需要完整频道清单，不能只依赖增量窗口；扫描后再用游标筛选。
            messages = tgm.scan_channel_ips(channel, limit=2000, min_id=0)
        except Exception as exc:
            messages = []
            log("telegram", f"扫描频道失败 {channel}: {exc}")
        if messages:
            known_ids = {str(a.get("id") or "") for a in tg_apps}
            selected = discover_telegram_apps(channel, messages, channel_apps)
            for app_cfg in channel_apps:
                app_id = str(app_cfg.get("id") or "")
                if app_cfg.get("autoDiscovered") and app_id not in known_ids:
                    tg_apps.append(app_cfg)
                    CFG["apps"].append(app_cfg)
                    known_ids.add(app_id)
            persisted_tg_state.setdefault("channels", {})[channel] = {
                "last_message_id": max(
                    channel_seen,
                    max(int(m.get("message_id") or 0) for m in messages),
                )
            }
        else:
            selected = {}
        for app_cfg in channel_apps:
            app_id = str(app_cfg.get("id") or app_cfg.get("name") or "unknown")
            existing = find_existing(app_cfg, existing_by_bid, existing_by_name, existing_by_id)
            try:
                entry = process_tg_app(
                    app_cfg, existing, persisted_tg_state,
                    channel_messages=messages,
                    channel=channel,
                    state_key=f"{channel}#{app_id}",
                    selected_info=selected.get(app_id),
                )
                err = None
            except Exception as exc:
                entry, err = refresh_static_fields(existing, app_cfg), str(exc)
                log(app_id, f"失败: {exc}")
            if isinstance(entry, dict):
                entry = refresh_static_fields(entry, app_cfg)
            if err:
                failed.append(app_id)
            frag_path = frag_dir / f"{app_id}.json"
            if entry is None and err is None and isinstance(existing, dict):
                entry = refresh_static_fields(existing, app_cfg)
            save_json(frag_path, {
                "id": app_id,
                "entry": entry if isinstance(entry, dict) else None,
                "error": err,
                "tgState": persisted_tg_state,
            })
    save_tg_state(persisted_tg_state)
    log("summary", f"Telegram 批量完成：{len(tg_apps)} 个 App，失败 {len(failed)}"
                   f"{': ' + ','.join(failed) if failed else ''}")
    sys.exit(1 if failed else 0)


def cmd_merge(frag_dir):
    """汇总模式：合并各粒子 job 的片段，重建 app.json。

    缺片段（job 崩溃/被取消）或片段无条目时，回落 app.json 旧条目，
    保证单个 App 失败不影响整轮更新。
    """
    global CFG
    CFG = load_json(CONFIG_PATH)
    existing_by_bid, existing_by_name, existing_by_id = load_existing_maps()
    persisted_tg_state = load_tg_state_file()
    frag_dir = Path(frag_dir)
    covered_existing = set()

    entries, failed, missing = [], [], []
    rows = []
    for app_cfg in enabled_apps():
        app_id = app_cfg.get("id") or app_cfg.get("name") or "unknown"
        frag = None
        frag_path = frag_dir / f"{app_id}.json"
        if frag_path.exists():
            try:
                frag = load_json(frag_path)
            except (ValueError, OSError):
                frag = None
        entry = frag.get("entry") if isinstance(frag, dict) else None
        if isinstance(frag, dict) and isinstance(frag.get("tgState"), dict):
            merge_tg_state(persisted_tg_state, frag.get("tgState"))
        if isinstance(frag, dict) and frag.get("iconFile") and frag.get("iconData"):
            try:
                icon_path = ROOT / "assets" / "icons" / os.path.basename(str(frag["iconFile"]))
                icon_path.parent.mkdir(parents=True, exist_ok=True)
                icon_path.write_bytes(base64.b64decode(frag["iconData"]))
            except Exception as exc:
                log("merge", f"[{app_id}] 图标片段写回失败: {exc}")
        if isinstance(entry, dict):
            existing = find_existing(app_cfg, existing_by_bid, existing_by_name, existing_by_id)
            entry.pop("_tgState", None)
            # 片段外层带 config id；强制写回使 dedupe 能区分同 bundleId 的不同变体
            entry["id"] = app_id
            # 频道里的包体可能不是最新版；禁止低版本覆盖已发布的高版本。
            # 仅当 existing 与当前配置是同一 id（或 existing 无 id）时才可比，
            # 否则同 bundleId 的其它变体会被当成基线，导致新变体被对方的旧条目吞掉。
            # 只有 existing 已带同一 config id 才是同体；旧条目无 id 且 config 有 id 时按独立变体处理，
            # 避免同 bundleId 的其它变体（gta_v_优化版本 vs 优化增强）被对方的旧条目吞掉。
            # 版本保护若命中会把 entry 替换成不带 id 的旧条目副本，后续 dedupe 会把它折叠掉。
            same_identity = False
            if isinstance(existing, dict):
                ex_id = str(existing.get("id") or "").strip()
                if ex_id:
                    same_identity = ex_id == app_id
                elif not app_id:
                    ex_name = str(existing.get("name") or "").strip()
                    new_name = str(entry.get("name") or "").strip()
                    same_identity = bool(ex_name and new_name and ex_name == new_name)
            if same_identity and _version_key(entry.get("version")) < _version_key(existing.get("version")):
                entry = refresh_static_fields(existing, app_cfg)
                entry.pop("_tgState", None)
                log("merge", f"[{app_id}] 源版本 {entry.get('version') or '?'} 低于已发布 {existing.get('version') or '?'}，保留旧条目")
            entries.append(entry)
            frag_error = frag.get("error") if isinstance(frag, dict) else None
            status, old_v, new_v = judge_status(app_cfg, existing, entry, frag_error)
            rows.append({"id": app_id, "name": app_cfg.get("name") or app_id, "status": status, "old_v": old_v, "new_v": new_v, "error": frag_error})
            continue
        error = None
        if frag is not None:
            failed.append(app_id)
            error = frag.get("error")
            log("merge", f"[{app_id}] 片段无可用条目 (error: {error})，回落旧条目")
        existing = find_existing(app_cfg, existing_by_bid, existing_by_name, existing_by_id)
        if isinstance(existing, dict):
            bid = str(existing.get("bundleIdentifier") or "").strip()
            name = str(existing.get("name") or "").strip()
            existing_key = ("bid", bid) if bid else ("name", name)
            # 配置重名会在输出层去重；同一旧条目只需由第一个指向它的配置回退一次
            if existing_key in covered_existing:
                continue
            covered_existing.add(existing_key)
            if frag is None:
                missing.append(app_id)
                log("merge", f"[{app_id}] 缺少片段（job 崩溃或被取消?），回落旧条目")
            final = refresh_static_fields(existing, app_cfg)
            # 回落条目同样带上 config id，否则同 bundleId 变体会在 dedupe 阶段互相吞并
            final["id"] = app_id
            entries.append(final)
            rows.append({"id": app_id, "name": app_cfg.get("name") or app_id, "status": "failed" if frag is not None else "missing", "old_v": existing.get("version") or "", "new_v": existing.get("version") or "", "error": error})
        else:
            if frag is None:
                missing.append(app_id)
            log("merge", f"[{app_id}] 无旧条目，本轮源中缺席")
            rows.append({"id": app_id, "name": app_cfg.get("name") or app_id, "status": "absent", "old_v": "", "new_v": "", "error": error})

    save_json(APP_JSON_PATH, render_source(entries))
    save_tg_state(persisted_tg_state)
    backfill_bundle_ids(entries)
    cleanup_legacy_assets()
    log("summary", f"共 {len(entries)} 个 App；同步失败 {len(failed)}{': ' + ','.join(failed) if failed else ''}"
                   f"；缺片段 {len(missing)}{': ' + ','.join(missing) if missing else ''}（均已回落旧条目）")
    write_summary(render_summary(rows))
    append_changelog(rows)
    update_readme(rows)
    (frag_dir / "commit_msg.txt").write_text(commit_message(rows) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="构建 iOS 软件源 app.json")
    parser.add_argument("--only", metavar="APP_ID", help="粒子模式：只同步指定 App，结果写片段文件")
    parser.add_argument("--fragment", metavar="PATH", help="片段输出路径（配合 --only，默认 out/<APP_ID>.json）")
    parser.add_argument("--telegram-all", metavar="DIR", help="批量同步所有 Telegram App，片段写入目录")
    parser.add_argument("--telegram-discover", action="store_true", help="扫描 Telegram 频道，自动补充应用配置")
    parser.add_argument("--merge", metavar="DIR", help="汇总模式：合并片段目录并写出 app.json")
    parser.add_argument("--repair-assets", action="store_true", help="按 Telegram 原始文件名修复 app.json 的失效 Release 引用")
    parser.add_argument("--dry-run", action="store_true", help="配合 --repair-assets，只输出将修复的内容")
    args = parser.parse_args()
    if args.repair_assets:
        cmd_repair_assets(dry_run=args.dry_run)
    elif args.merge:
        cmd_merge(args.merge)
    elif args.telegram_discover:
        cmd_telegram_discover()
    elif args.telegram_all:
        cmd_telegram_all(args.telegram_all)
    elif args.only:
        cmd_only(args.only, args.fragment or f"out/{args.only}.json")


if __name__ == "__main__":
    main()
