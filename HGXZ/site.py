"""新站（huangguo.com）客户端。

2026-12 站点整体换成了 Next.js 前台 + JSON 接口，和旧站（huangguoai.com，
表单页 + 数字 ID + 加密播放通道）完全是两套东西。要点：

- 接口域在单独的 CloudFront 主机上（``site.api_base``，默认见
  ``DEFAULT_API_BASE``），路径前缀 ``/api/app/officialWebsite``。
- 接口响应里的 ``data`` 是 base64 密文（``hash: true``），按前端 JS 的同一
  套方案解密：静态串 + 12 字节盐 → 分层 SHA-256 派生 AES-256 的 key/iv →
  AES-CBC/PKCS7。
- 分类就是标签：``/tags/<slug>`` → ``GET /tag/<slug>`` 拿 id →
  ``GET /video/list?type=4&id=<tagId>&pageNumber=N&pageSize=20``。
- 详情：``GET /video/<slug 或 24 位 id>``，里面的 ``episodes`` 只列出官网
  已开放的剧集（其余标了要 App 才能看）。
- 播放清单：``{api_base}/officialWebsite/video/<videoId>/m3u8/<episode.url>``，
  内容为 AES-128 HLS，``#EXT-X-KEY`` 指向 api_base 下的
  ``/api/app/vid/sec``（无需登录）；分片在独立 CDN 上、带 md 签名参数。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import quote, urlencode
import base64
import hashlib
import json
import logging
import random
import re
import time

from .browser import BrowserSession

try:  # 解密接口密文必需；缺失时给出明确报错
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except Exception:  # pragma: no cover
    Cipher = None

LOG = logging.getLogger(__name__)

DEFAULT_API_BASE = 'https://dqsibjrdsxx5r.cloudfront.net'
DEFAULT_IMAGE_BASE = 'https://zzzznnn.lkkwip.cn'
_API_PREFIX = '/api/app/officialWebsite'
_DECRYPT_KEY = b'65dc07d1b7915c6b2937432b091837a7'

_KNOWN_CATEGORY_HINT = (
    '新站分类地址形如 /tags/<slug>，例如 /tags/aimj（AI漫剧）、'
    '/tags/hgdj（黄果短剧）、/tags/huangguo（黄果原创）、/tags/guoguonvshen（果果女神）。'
    'slug 会随站点改版变更（如 AI漫剧曾用过 aimanjud），地址失效时可按配置的 name 自动匹配'
)


@dataclass
class PlaySource:
    """一次播放会话的清单地址与拉流所需请求头。"""

    url: str
    headers: dict = field(default_factory=dict)
    hevc: str = ''
    expires_at: int = 0
    source: str = 'newsite'

    def __bool__(self) -> bool:
        return bool(self.url)


def decrypt_payload(value: str):
    """解开接口返回的 data 密文（与站点前端实现一致）。"""
    if Cipher is None:
        raise RuntimeError('缺少 cryptography，无法解密新站接口（需要 cryptography>=42）')
    raw = base64.b64decode(str(value).strip())
    material = _DECRYPT_KEY + raw[:12]
    half = len(material) >> 1
    tag = hashlib.sha256(material).digest()[8:24]
    left = tag + material[:half]
    right = material[half:] + tag
    a = hashlib.sha256(left).digest()
    b = hashlib.sha256(right).digest()
    key = a[:8] + b[8:24] + a[24:]
    iv = b[:4] + a[12:20] + b[28:]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    plain = decryptor.update(raw[12:]) + decryptor.finalize()
    pad = plain[-1] if plain else 0
    if 1 <= pad <= 16:
        plain = plain[:-pad]
    return json.loads(plain.decode('utf-8'))


class HuangguoClient:
    PAGE_SIZE = 20
    MAX_PAGES = 100

    def __init__(
        self,
        base_url: str,
        request_interval: float = 2.0,
        timeout: int = 30,
        backup_urls: list[str] | None = None,
        browser: BrowserSession | None = None,
        browser_profile: str = 'chrome',
        browser_proxy: str | None = None,
        api_base: str = '',
        image_base: str = '',
    ):
        urls = [base_url, *(backup_urls or [])]
        self.base_urls = list(dict.fromkeys(url.rstrip('/') for url in urls if url))
        if not self.base_urls:
            raise ValueError('at least one site base URL is required')
        self.base_url = self.base_urls[0]
        self.api_base = (api_base or DEFAULT_API_BASE).rstrip('/')
        self.image_base = (image_base or DEFAULT_IMAGE_BASE).rstrip('/')
        self.request_interval = request_interval
        self.timeout = timeout
        # 整站共用一个浏览器会话：Cookie、连接池在接口与分片之间延续。
        self.session = browser or BrowserSession(
            profile=browser_profile,
            timeout=timeout,
            request_interval=min(request_interval, 0.4),
            proxy=browser_proxy,
        )
        self._last_request = 0.0
        self._details: dict[str, dict] = {}
        self._tags: dict[str, dict] = {}
        self._categories: list[dict] | None = None

    @property
    def user_agent(self) -> str:
        return self.session.profile.user_agent

    def close(self) -> None:
        self.session.close()

    def _throttle(self) -> None:
        wait = self.request_interval - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait + random.uniform(0, min(0.25, self.request_interval / 4)))
        self._last_request = time.monotonic()

    # ------------------------------------------------------------- JSON 接口

    def _api(self, path: str, params: dict | None = None):
        self._throttle()
        url = self.api_base + _API_PREFIX + path
        if params:
            url += '?' + urlencode({k: v for k, v in params.items() if v is not None})
        raw = self.session.fetch(url, referer=self.base_url + '/', kind='api', timeout=self.timeout)
        try:
            payload = json.loads(raw.decode('utf-8'))
        except Exception as exc:
            raise RuntimeError(f'新站接口返回非 JSON（{path}）: {exc}') from None
        if not isinstance(payload, dict):
            raise RuntimeError(f'新站接口返回格式异常（{path}）')
        code = payload.get('code')
        if code != 200:
            msg = payload.get('msg') or payload.get('tip') or ''
            raise RuntimeError(f'新站接口 {path} 返回 code={code} {msg}'.strip())
        data = payload.get('data')
        if payload.get('hash'):
            try:
                data = decrypt_payload(str(data))
            except Exception as exc:
                raise RuntimeError(f'新站接口密文解密失败（{path}）: {exc}') from None
        return data

    def categories(self) -> list[dict]:
        """站点全部分类/标签（``/category?type=1``，含 children 展平）。"""
        if self._categories is None:
            data = self._api('/category', {'type': 1})
            if isinstance(data, dict):
                items = data.get('list') or data.get('data') or []
            elif isinstance(data, list):
                items = data
            else:
                items = []
            flat: list[dict] = []

            def walk(nodes) -> None:
                for node in nodes or []:
                    if isinstance(node, dict):
                        flat.append(node)
                        walk(node.get('children') or [])

            walk(items)
            self._categories = flat
        return self._categories

    @staticmethod
    def _norm_name(value: str) -> str:
        return re.sub(r'[\s\u3000\-_·・/、|]+', '', str(value or '')).lower()

    def _recover_tag(self, slug: str, name: str, error: Exception) -> dict | None:
        """``/tag/<slug>`` 失效（站点改了 slug）时按标签列表兜底匹配。

        先按 slug/id 找，找不到再按配置里的分类名（name）找；只有唯一命中
        才采用，避免把内容抓错分类。
        """
        try:
            categories = self.categories()
        except Exception as list_exc:
            LOG.debug('标签列表也取不到，无法兜底匹配分类 %s: %s', slug, list_exc)
            return None
        slug_n = self._norm_name(slug)
        for item in categories:
            if self._norm_name(item.get('seoSlug')) == slug_n or str(item.get('id')) == str(slug):
                LOG.warning('分类 slug /tags/%s 已失效（%s），按标签列表匹配到 /tags/%s（%s）',
                            slug, error, item.get('seoSlug'), item.get('name'))
                return item
        name_n = self._norm_name(name)
        if not name_n:
            return None
        exact = [c for c in categories if self._norm_name(c.get('name')) == name_n]
        candidates = exact
        if not candidates:
            candidates = []
            for c in categories:
                cname = self._norm_name(c.get('name'))
                if len(cname) >= 2 and len(name_n) >= 2 and \
                        (cname in name_n or name_n in cname):
                    candidates.append(c)
        if len(candidates) == 1:
            item = candidates[0]
            LOG.warning('分类 %r 的地址 /tags/%s 已失效（%s），按分类名匹配到 /tags/%s（%s）；'
                        '建议把 config.json 里的 path 改成 /tags/%s',
                        name or slug, slug, error, item.get('seoSlug'), item.get('name'),
                        item.get('seoSlug'))
            return item
        return None

    def tag(self, slug: str, name: str = '') -> dict:
        slug = str(slug).strip('/')
        if slug not in self._tags:
            try:
                data = self._api('/tag/' + quote(slug, safe=''))
            except Exception as exc:
                data = self._recover_tag(slug, name, exc)
                if data is None:
                    raise
            if not isinstance(data, dict) or not data.get('id'):
                raise RuntimeError(f'未找到标签 {slug}')
            self._tags[slug] = data
            if data.get('seoSlug'):
                # 同一个标签用旧 slug 查过之后，也缓存到当前有效 slug 上
                self._tags.setdefault(str(data['seoSlug']), data)
        return self._tags[slug]

    def category_videos(self, path: str, name: str = '') -> list[dict]:
        """按配置的分类地址翻完所有分页，返回视频条目（含 id / seoSlug / title）。

        ``name`` 是配置里的分类名，仅用作 slug 失效时的兜底匹配。
        """
        text = str(path or '').strip()
        slug = text.strip('/')
        match = re.match(r'^(?:tags?|category)/(.+)$', slug)
        if match:
            slug = match.group(1).strip('/')
        slug = slug.split('?')[0].strip('/')
        if not slug:
            raise ValueError(f'分类 path 为空；{_KNOWN_CATEGORY_HINT}')
        if re.fullmatch(r'[0-9a-fA-F]{20,}', slug):
            tag_id = slug                     # 直接配 24 位标签 id 也允许
        else:
            try:
                tag_id = str(self.tag(slug, name=name).get('id') or '')
            except Exception as exc:
                raise RuntimeError(f'未找到分类 {path}：{exc}；{_KNOWN_CATEGORY_HINT}') from None
        videos: list[dict] = []
        seen: set[str] = set()
        page = 1
        while page <= self.MAX_PAGES:
            data = self._api('/video/list', {
                'type': 4, 'id': tag_id, 'pageNumber': page, 'pageSize': self.PAGE_SIZE,
            })
            batch = (data or {}).get('list') or []
            fresh = [item for item in batch if str(item.get('id')) not in seen]
            for item in fresh:
                seen.add(str(item.get('id')))
                videos.append(item)
            if not data or not data.get('hasNext') or not batch or not fresh:
                break
            page += 1
        else:
            LOG.warning('category=%s hit the %d-page cap, results may be incomplete',
                        path, self.MAX_PAGES)
        return videos

    def search_videos(self, keyword: str, page_size: int = 50) -> list[dict]:
        """站点搜索（``/search``），返回列表条目（字段与分类列表一致）。

        分类标签只列出挂了该标签的视频，有些旧集不在已配置分类里，但用剧名
        搜索还能搜到；发现阶段用它把同一部剧的其它集补齐。
        """
        keyword = str(keyword or '').strip()
        if not keyword:
            return []
        data = self._api('/search', {
            'keyword': keyword, 'pageNumber': 1, 'pageSize': page_size,
        })
        if isinstance(data, dict):
            items = data.get('list') or []
        elif isinstance(data, list):
            items = data
        else:
            items = []
        return [item for item in items if isinstance(item, dict)]

    def video_detail(self, key) -> dict:
        key = str(key).strip()
        if key in self._details:
            return self._details[key]
        data = self._api('/video/' + quote(key, safe=''))
        if not isinstance(data, dict) or not data.get('id'):
            raise RuntimeError(f'视频 {key} 详情为空')
        self._details[key] = data
        self._details[str(data['id'])] = data
        if data.get('seoSlug'):
            self._details.setdefault(str(data['seoSlug']), data)
        return data

    # ---------------------------------------------------------------- 地址组装

    def page_referer(self, album_id) -> str:
        detail = self._details.get(str(album_id)) or {}
        slug = str(detail.get('seoSlug') or '').strip() or str(album_id)
        return f'{self.base_url}/videos/{slug}'

    def image_url(self, value: str) -> str:
        text = str(value or '').strip()
        if not text:
            return ''
        if text.startswith('http://') or text.startswith('https://'):
            return text
        return f'{self.image_base}/{text.lstrip("/")}'

    def cover_url(self, album_id) -> str:
        detail = self._details.get(str(album_id))
        if detail is None:
            detail = self.video_detail(str(album_id))
        return self.image_url(detail.get('cover') or detail.get('horizontalCover') or '')

    def forget_detail(self, key) -> None:
        """丢掉内存里的详情缓存，强制重拉（接口下发的播放地址过期/换了时用）。"""
        self._details.pop(str(key).strip(), None)

    def m3u8_url(self, video_id: str, episode_url: str) -> str:
        raw = str(episode_url or '').strip()
        if raw.startswith(('http://', 'https://')):
            # 接口偶尔直接下发绝对地址，别再去拼自己的前缀
            return raw
        tail = raw.lstrip('/')
        return (f'{self.api_base}/officialWebsite/video/'
                f'{quote(str(video_id), safe="")}/m3u8/{tail}')

    def play_video(self, video_id) -> PlaySource:
        """取单条视频自己开放的那一集（官网每条视频就是剧集的一集）。"""
        detail = self.video_detail(str(video_id))
        return self.play_detail(detail)

    def play_detail(self, detail: dict) -> PlaySource:
        items = []
        for item in detail.get('episodes') or []:
            if not isinstance(item, dict) or not str(item.get('url') or '').strip():
                continue
            try:
                number = int(item.get('episode') or 0)
            except (TypeError, ValueError):
                number = 0
            if number >= 1:
                items.append((number, item))
        if not items:
            raise RuntimeError(
                f'视频 {detail.get("id")} 没有官网开放的可播放集（需要 App）')
        items.sort(key=lambda pair: pair[0])
        item = items[0][1]
        return PlaySource(url=self.m3u8_url(str(detail['id']), str(item['url'])), source='newsite')

    def play(self, album_id, episode: int) -> PlaySource:
        detail = self._details.get(str(album_id)) or self.video_detail(str(album_id))
        episodes: dict[int, dict] = {}
        for item in detail.get('episodes') or []:
            try:
                number = int(item.get('episode') or 0)
            except (TypeError, ValueError):
                number = 0
            url = str(item.get('url') or '').strip()
            if number >= 1 and url:
                episodes[number] = item
        item = episodes.get(int(episode))
        if not item:
            raise RuntimeError(
                f'album={album_id} 第 {episode} 集不在官网开放列表里（其余剧集需要 App）')
        return PlaySource(url=self.m3u8_url(str(detail['id']), str(item['url'])), source='newsite')

    def get_bytes(self, url: str, referer: str | None = None, kind: str = 'image') -> bytes:
        self._throttle()
        if str(url).startswith('/'):
            url = self.api_base + url
        return self.session.fetch(url, referer=referer, kind=kind, timeout=self.timeout)
