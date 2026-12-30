"""韌體清單與下載。清單是 repo 裡的 firmware.json，檔案是 firmware/ 底下的 .bin.zst。

清單只有要給人燒的版本。裝置上可能是更舊的，靠 firmware/known.json 認出來。
"""

import hashlib
import json
import os
import re
import ssl
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import certifi
import platformdirs
import zstandard

from . import VERSION, image, model_name

REMOTE = 'https://raw.githubusercontent.com/ExpTechTW/exptech-device-recovery/refs/heads/main'
KNOWN = 'firmware/known.json'
FILES = ('bootloader', 'partitions', 'firmware')
MAX_FILE = 4 * 1024 * 1024  # 整顆 flash 就 4 MB，解壓縮超過就是壞檔


class CatalogError(Exception):
    """清單或下載的問題，訊息直接給使用者看。"""


def version_key(version):
    """26w49a → (26, 49, 'a')，用來比新舊；看不懂的排最前面"""
    m = re.fullmatch(r'(\d+)w(\d+)([a-z]*)', (version or '').lower())
    return (int(m[1]), int(m[2]), m[3] or 'a') if m else (0, 0, '')


@dataclass(frozen=True)
class Release:
    model: str
    version: str
    type: str
    path: str                                  # firmware/es/es-pro/26w49a
    elf: str = ''                              # App 的 ELF SHA-256，用來認裝置上的版本
    sha256: dict = field(default_factory=dict, hash=False)

    @property
    def stable(self):
        return self.type == 'Release'

    @property
    def key(self):
        return version_key(self.version)


@dataclass
class Firmware:
    """一個可以燒的版本：檔案都下載、檢查過了"""
    model: str | None
    version: str
    app: image.AppImage
    bootloader: bytes | None = None   # 本地單一 bin 檔沒有這兩個
    partitions: bytes | None = None
    release: Release | None = None
    source: str = ''


class Catalog:
    def __init__(self, data, base, offline=False, known=None):
        self.base, self.offline = base, offline
        self.releases = []
        for product in data.get('product', []):
            for v in product.get('versions', []):
                path = f"{product['path'].strip('/')}/{v['version']}"
                if '..' in path.split('/') or path.startswith('http'):
                    continue  # 路徑只能在同一個來源底下
                self.releases.append(Release(product['model'], v['version'], v.get('type', ''), path,
                                             v.get('elf', ''), v.get('sha256', {})))
        self.known = [Release(model, version, '', '', elf)  # 只用來認裝置，不能燒
                      for model, versions in (known or {}).items() for version, elf in versions.items()]

    def of(self, model):
        """某個型號的版本，新的在前"""
        return sorted((r for r in self.releases if r.model == model), key=lambda r: r.key, reverse=True)

    def newest(self, model, stable=False):
        return next((r for r in self.of(model) if r.stable or not stable), None)

    def by_elf(self, elf):
        return next((r for r in self.releases + self.known if r.elf and r.elf == elf), None) if elf else None

    def fetch(self, release, progress=lambda done, total, what: None):
        """下載、解壓縮、檢查。快取的檔案壞掉會自動重抓一次"""
        got = {}
        for name in FILES:
            got[name] = self._file(release, name, progress)
        app = image.load_app(got['firmware'])
        if app.model != release.model:
            raise image.ImageError(f'清單寫 {model_name(release.model)}，但韌體內容是 {model_name(app.model)}')
        return Firmware(release.model, release.version, app, got['bootloader'], got['partitions'], release,
                        f'{release.model}/{release.version}')

    def _file(self, release, name, progress):
        def check(packed):
            data = zstandard.ZstdDecompressor().decompress(packed, max_output_size=MAX_FILE)
            want = release.sha256.get(name)
            if want and hashlib.sha256(data).hexdigest() != want:
                raise image.ImageError(f'{name}：SHA-256 與清單不符')
            if name == 'partitions':
                image.parse_partitions(data)
            else:
                image.verify_image(data, name)
            return data

        rel = f'{release.path}/{name}.bin.zst'
        if not self.base.startswith('http'):
            return check((Path(self.base) / rel).read_bytes())
        cached = cache_dir() / release.model / release.version / f'{name}.bin.zst'
        if cached.is_file():
            try:
                return check(cached.read_bytes())
            except (image.ImageError, zstandard.ZstdError):
                cached.unlink(missing_ok=True)
        packed = http_get(f'{self.base}/{rel}', lambda d, t: progress(d, t, name))
        try:
            data = check(packed)
        except zstandard.ZstdError as e:
            raise image.ImageError(f'{name}：解壓縮失敗，檔案損毀') from e
        _save(cached, packed)
        return data


def cache_dir():
    return Path(platformdirs.user_cache_dir('exptech-device-recovery', False))


def _save(path, data):
    """寫快取；寫不進去就算了，不影響燒錄"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        pass


def http_get(url, progress=lambda done, total: None, limit=MAX_FILE, timeout=20):
    req = urllib.request.Request(url, headers={'User-Agent': f'exptech-device-recovery/{VERSION}'})
    try:
        with urllib.request.urlopen(req, timeout=timeout,
                                    context=ssl.create_default_context(cafile=certifi.where())) as resp:
            total, data = int(resp.headers.get('Content-Length') or 0), bytearray()
            while chunk := resp.read(32768):
                data += chunk
                if len(data) > limit:
                    raise CatalogError('下載的檔案大小不合理')
                progress(len(data), total)
    except urllib.error.HTTPError as e:
        raise CatalogError(f'伺服器回 {e.code}：{url}') from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise CatalogError(f'連不上伺服器：{getattr(e, "reason", e)}') from e
    return bytes(data)


def _known(source=None, offline=False):
    """所有版本的 ELF SHA-256。拿不到就用上次的，都沒有也能燒，只是認不出裝置上的舊版本"""
    cached = cache_dir() / 'known.json'
    try:
        if source:
            return json.loads((Path(source) / KNOWN).read_text('utf-8'))
        if not offline:
            raw = http_get(f'{REMOTE}/{KNOWN}')
            known = json.loads(raw)
            _save(cached, raw)
            return known
    except (CatalogError, OSError, ValueError):
        pass
    try:
        return json.loads(cached.read_bytes())
    except (OSError, ValueError):
        return {}


def load(source=None):
    """source：本機 repo 的路徑；不給就從 GitHub 抓，沒網路時用上次的清單"""
    if source:
        return Catalog(json.loads((Path(source) / 'firmware.json').read_text('utf-8')), str(source),
                       known=_known(source))
    cached = cache_dir() / 'firmware.json'
    try:
        raw = http_get(f'{REMOTE}/firmware.json')
        catalog = Catalog(json.loads(raw), REMOTE, known=_known())
        _save(cached, raw)
        return catalog
    except (CatalogError, ValueError) as e:
        try:
            return Catalog(json.loads(cached.read_bytes()), REMOTE, offline=True, known=_known(offline=True))
        except (OSError, ValueError):
            raise e if isinstance(e, CatalogError) else CatalogError('韌體清單的格式不對') from e


def load_local(path):
    """使用者指定的單一 App .bin（也接受 .bin.zst）"""
    path = Path(path).expanduser()
    try:
        data = path.read_bytes()
    except OSError as e:
        raise CatalogError(f'讀不到檔案：{path}（{e.strerror}）') from e
    if path.suffix == '.zst':
        data = zstandard.ZstdDecompressor().decompress(data, max_output_size=MAX_FILE)
    app = image.load_app(data)
    return Firmware(app.model, path.name, app, source=str(path))
