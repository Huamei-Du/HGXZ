from __future__ import annotations

from dataclasses import dataclass, field
from html import unescape
from io import BytesIO
from pathlib import Path
from xml.etree.ElementTree import Element, SubElement, ElementTree, indent
import json
import re

# 旧站是数字 ID，新站（huangguo.com）是 24 位十六进制 ID，目录后缀两种都认。
ALBUM_DIR_RE = re.compile(r'^(.*?)\s*\[huangguo-([0-9A-Za-z]+)\]$')

# 新站标题尾部常带 SEO 尾巴（「黄果短剧免费在线观看」「黄果短剧线上看」……），
# 放进目录名/文件名之前先清掉。
_SEO_TAIL_RE = re.compile(
    r'\s*(?:[-|｜–—]\s*)?(?:黄果短剧\s*)?(?:免费)?(?:在线观看|在线看|线上看|高清在线观看)\s*$')

# 分类名里的分隔符/空白在站点不同页面上写法不一，比较前统一去掉。
_CATEGORY_SEPARATORS = re.compile(r'[\s\u3000\-_·・/、|]+')


def _is_subsequence(short: str, long: str) -> bool:
    """short 的字符能否按顺序全部在 long 里找到（允许中间夹字）。"""
    cursor = iter(long)
    return all(char in cursor for char in short)


def category_label_matches(detail: str, configured: str) -> bool:
    """判断详情页的 ``data-history.cat`` 是否指向配置里的某个分类。

    详情页的 ``cat`` 只是一个展示用的短标签，站点在不同页面会写出不同粒度
    （配置里叫「AI成人短剧」，详情页只写「短剧」或「AI短剧」）。按字符串
    全等比较会把这类专辑全部误判为“分类冲突”而跳过，所以放成两条规则：
    包含关系，或删字缩写（短的字符按序都在长的里面）。「热点短剧」对
    「AI成人短剧」两条都不满足，仍然算冲突，不会被误归。
    """
    a = _CATEGORY_SEPARATORS.sub('', (detail or '')).lower()
    b = _CATEGORY_SEPARATORS.sub('', (configured or '')).lower()
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    return len(short) >= 2 and _is_subsequence(short, long)


@dataclass
class Album:
    id: int | str
    category: str
    title: str
    plot: str
    year: int
    tags: list[str]
    episode_count: int
    ended: bool
    cover_url: str
    # 新站官网开放的集号（其余集需要 App）；为空时按 1..episode_count 处理
    available_episodes: list[int] = field(default_factory=list)


@dataclass
class Episode:
    album_id: int | str
    number: int
    title: str
    plot: str


def clean_title(value: str) -> str:
    """去掉标题尾部的 SEO 尾巴，返回适合做目录/文件名的标题。"""
    text = re.sub(r'\s+', ' ', str(value or '')).strip()
    while True:
        trimmed = _SEO_TAIL_RE.sub('', text).strip()
        if not trimmed or trimmed == text:
            break
        text = trimmed
    return text


def title_key(value: str) -> str:
    """用于新旧站点标题比对的归一化串：去 SEO 尾、去空白标点、转小写。"""
    text = clean_title(value).lower()
    return re.sub(r'[\s\u3000\-_·・:：,，.。!！?？/\\|、()（）\[\]【】]+', '', text)


def album_from_detail(detail: dict, category: str) -> Album:
    """新站视频详情 JSON → Album。"""
    vid = str(detail.get('id') or '').strip()
    title = clean_title(detail.get('title') or '') or f'huangguo-{vid}'
    plot = str(detail.get('description') or detail.get('seoDescription') or '').strip()
    tags: list[str] = []
    for tag in detail.get('tags') or []:
        name = tag.get('name') if isinstance(tag, dict) else str(tag)
        name = str(name or '').strip()
        if name and name not in tags:
            tags.append(name)
    episodes = detail.get('episodes') or []
    numbers: set[int] = set()
    for item in episodes:
        if not isinstance(item, dict) or not str(item.get('url') or '').strip():
            continue
        try:
            number = int(item.get('episode') or 0)
        except (TypeError, ValueError):
            number = 0
        if number >= 1:
            numbers.add(number)
    available = sorted(numbers)
    # 新站只开放官网能看的集（通常第 1 集），其余集要 App。episode_count 按
    # 实际可下载的开放集算，避免对未开放集反复尝试、每轮都记失败。
    episode_count = len(available) or 1
    status = str(detail.get('status') or '').strip().lower()
    # 完结状态就按“这一批开放集已下完”标记，之后按 recheck_days 周期复查；
    # 连载中即使当前集都下完也要每天看有没有新集。
    completed = status in ('completed', 'complete', 'finished', 'ended')
    ended = completed and bool(available)
    year = 0
    for key in ('publishedAt', 'createdAt', 'updateAt'):
        match = re.match(r'(20\d{2})', str(detail.get(key) or ''))
        if match:
            year = int(match.group(1))
            break
    cover = str(detail.get('cover') or detail.get('horizontalCover') or '').strip()
    return Album(vid, category, title, plot, year, tags, episode_count, ended, cover,
                 available)


def sanitize_filename(value: str) -> str:
    value = re.sub(r'[\\/:*?"<>|]', '_', value)
    value = re.sub(r'\s+', ' ', value).strip().rstrip('.')
    # Keep UTF-8 encoded length under the 255-byte limit of common filesystems.
    encoded = value.encode('utf-8')
    if len(encoded) > 200:
        value = encoded[:200].decode('utf-8', errors='ignore').rstrip().rstrip('.')
    return value or 'Untitled'


def build_episode_filename(album_title: str, episode_number: int, suffix: str = '.mp4') -> str:
    return f"{sanitize_filename(album_title)}.S01E{episode_number:02d}{suffix}"


_ANCHOR_RE = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.I | re.S)

# 专辑详情链接的各种写法。/video/<id>/ 是老写法，站点改版后可能变成
# /detail/<id>/、/play/<id>/、/v/<id>.html …… 认死一种，改版当天整站就空。
_ID_HREF_RE = re.compile(
    r'''href=["'](?:https?:)?(?://[^/"']+)?/
        (?:video|detail|play|album|show|vod|v|p)
        /?(\d{2,})(?:[/_.?&#"'-]|$)''',
    re.I | re.X,
)

_TOTAL_RES = (
    re.compile(r'data-(?:panel|list)?-?total=["\'](\d+)', re.I),
    re.compile(r'共\s*(\d+)\s*(?:部|个|条|集|页)'),
)

_SPA_MARKERS = ('__NUXT__', '__NEXT_DATA__', 'window.__INITIAL_STATE__',
                'window.__NUXT__', 'id="app"', 'id="root"')


def _declared_total(source: str) -> int | None:
    for pattern in _TOTAL_RES:
        match = pattern.search(source)
        if match:
            return int(match.group(1))
    return None


def _panel_slice(source: str) -> str:
    """切出 ``data-channel-panel="latest"`` 那块面板；找不到就返回空串。

    面板存在时先在里面找，可以避开导航栏/页脚的推荐位，精度更高；改版把
    这个属性拿掉之后，就退化成整页扫描。
    """
    panel_start = re.search(r'<[^>]+data-channel-panel=["\']latest["\'][^>]*>', source, re.I)
    if not panel_start:
        return ''
    tag_html = panel_start.group(0)
    tag_match = re.match(r'<\s*([a-zA-Z][\w:-]*)', tag_html)
    if not tag_match:
        return ''
    tag = tag_match.group(1)
    start = panel_start.end()
    depth = 1
    token_re = re.compile(rf'</?{re.escape(tag)}\b[^>]*>', re.I)
    for match in token_re.finditer(source, start):
        depth += -1 if match.group(0).startswith('</') else 1
        if depth == 0:
            return source[start:match.start()]
    return source[start:]


def _album_ids_strict(scope: str) -> list[int]:
    seen: set[int] = set()
    result: list[int] = []
    for match in _ID_HREF_RE.finditer(scope):
        album_id = int(match.group(1))
        if album_id not in seen:
            seen.add(album_id)
            result.append(album_id)
    return result


def _album_ids_loose(scope: str) -> list[int]:
    """兜底：把“带封面图的锚点”里的最大数字当专辑 ID。

    改版把链接换成 /d/12860.html 这类完全没规律的形状时，只能靠“卡片里必有
    一张图”这个更稳的特征来认。
    """
    seen: set[int] = set()
    result: list[int] = []
    for attrs, inner in _ANCHOR_RE.findall(scope):
        if '<img' not in inner[:600].lower():
            continue
        href = re.search(r'href=["\']([^"\']+)', attrs, re.I)
        if not href:
            continue
        numbers = re.findall(r'(\d{3,})', href.group(1))
        if not numbers:
            continue
        album_id = int(numbers[-1])
        if album_id not in seen:
            seen.add(album_id)
            result.append(album_id)
    return result


def parse_category_panel(source: str) -> tuple[list[int], int | None]:
    """从分类列表页取出专辑 ID 与站点声明的总数。

    站点每次改版几乎都会动列表页：面板属性改名、链接从 ``/video/<id>/`` 换成
    别的形状、甚至整页变成前端自己 fetch 数据。只认一种写法，改版当天整站就
    变成“没有专辑”，所以这里由严到宽分层匹配：面板内 → 整页 href → 卡片锚点，
    命中即停。全都拿不到时返回空列表，由调用方把页面结构摘要写进日志。
    """
    total = _declared_total(source)
    panel = _panel_slice(source)
    scopes = ([panel] if panel else []) + [source]
    for scope in scopes:
        ids = _album_ids_strict(scope)
        if ids:
            return ids, total
    for scope in scopes:
        ids = _album_ids_loose(scope)
        if ids:
            return ids, total
    return [], total


def suggest_category_path(source: str, name: str, current: str) -> str:
    """分类页解析不到专辑时，从导航里猜一下这个分类换到哪个地址了。

    只做“提建议”，不自动切换：认错分类比报错更难查。名字按包含关系双向匹配，
    这样「AI成人短剧」对得上导航里的「AI短剧」/「成人短剧」。
    """
    wanted = _CATEGORY_SEPARATORS.sub('', name or '').lower()
    if len(wanted) < 2:
        return ''
    current = current.rstrip('/')
    for attrs, inner in _ANCHOR_RE.findall(source):
        text = unescape(re.sub(r'<[^>]+>', '', inner)).strip()
        # 名字用包含/删字缩写判定：「AI短剧」「成人短剧」都算对上「AI成人短剧」。
        if len(_CATEGORY_SEPARATORS.sub('', text)) < 3 or not category_label_matches(text, name):
            continue
        href = re.search(r'href=["\']([^"\']+)', attrs, re.I)
        if not href or not href.group(1).startswith('/'):
            continue
        candidate = href.group(1).split('?')[0].split('#')[0]
        if candidate.rstrip('/') == current or candidate in ('/', ''):
            continue
        return candidate
    return ''


def diagnose_category_page(source: str, limit: int = 220) -> str:
    """给“解析不到专辑”的页面生成一行结构摘要。

    目的很功利：改版形态（正常 HTML / 前端渲染的空壳 / 换了链接形状）肉眼
    从一行日志就能判断，不用再把整页 HTML 捞出来。
    """
    title = re.search(r'<title[^>]*>(.*?)</title>', source, re.S | re.I)
    shapes: list[str] = []
    for href in re.findall(r'href=["\']([^"\']{1,80})', source, re.I):
        shape = re.sub(r'\d+', '{id}', href.split('?')[0].split('#')[0])[:32]
        if shape not in shapes:
            shapes.append(shape)
        if len(shapes) >= 5:
            break
    video = len(re.findall(r'/video/\d+', source))
    detail = len(re.findall(r'/detail/\d+', source))
    images = source.lower().count('<img')
    title_text = title.group(1).strip()[:30] if title else '-'
    digest = (
        f'bytes={len(source)}'
        f' title={title_text}'
        f' panel={"y" if "data-channel-panel" in source else "n"}'
        f' video={video} detail={detail} img={images}'
        f' SPA={"y" if any(k in source for k in _SPA_MARKERS) else "n"}'
        f' href={" | ".join(shapes) or "-"}'
    )
    return digest[:limit]



def _meta(source: str, key: str, attr: str = 'name') -> str:
    pattern = rf'<meta[^>]+{attr}=["\']{re.escape(key)}["\'][^>]+content=["\']([^"\']*)["\']'
    match = re.search(pattern, source, re.I)
    if not match:
        pattern = rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+{attr}=["\']{re.escape(key)}["\']'
        match = re.search(pattern, source, re.I)
    return unescape(match.group(1)).strip() if match else ''


def parse_detail_html(album_id: int, category: str, source: str) -> Album:
    # Capture the attribute up to its matching quote: the payload may be
    # HTML-escaped (&quot;) or contain raw quotes of the other kind.
    history_match = re.search(r'<body[^>]+data-history=(["\'])(.*?)\1', source, re.I | re.S)
    history = {}
    if history_match:
        try:
            history = json.loads(unescape(history_match.group(2)))
        except json.JSONDecodeError:
            history = {}
    numbers = [int(x) for x in re.findall(r'data-ep-id=["\'](\d+)', source, re.I)]
    title = str(history.get('title') or '').strip()
    if not title:
        raw_title = re.search(r'<title[^>]*>(.*?)</title>', source, re.I | re.S)
        title = unescape(raw_title.group(1)).split(' - ')[0].strip() if raw_title else ''
    plot = _meta(source, 'description') or str(history.get('desc') or '')
    cover = _meta(source, 'og:image', 'property')
    # A real detail page always carries at least one of these structures. When
    # none is present the response is an anti-bot challenge or an error page,
    # and parsing it would fabricate an album titled "huangguo-<id>".
    if not title and not numbers and not plot and not cover:
        raise ValueError(
            f'album {album_id}: detail page has no recognizable metadata '
            '(blocked by anti-bot or site layout changed)')
    tags = [x.strip() for x in str(history.get('tags') or '').split(',') if x.strip()]
    episode_label = str(history.get('episode') or '')
    if not numbers:
        numbers = [int(x) for x in re.findall(r'(?:更新至|全)\s*(\d+)\s*集', episode_label)]
    episode_count = max(numbers, default=1)
    ended = bool(re.search(r'全\s*\d+\s*集|已完结|完结', episode_label))
    year_match = re.search(r'/upload/(20\d{2})\d{4}/', cover)
    year = int(year_match.group(1)) if year_match else 0
    actual_category = str(history.get('cat') or category).strip()
    return Album(album_id, actual_category, title or f'huangguo-{album_id}', plot,
                 year, tags, episode_count, ended, cover)


def _write_xml(path: Path, root: Element) -> None:
    indent(root, space='  ')
    buffer = BytesIO()
    ElementTree(root).write(buffer, encoding='utf-8', xml_declaration=True)
    data = buffer.getvalue()
    # Skip rewriting when content is unchanged so Emby does not rescan.
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _sub(root: Element, name: str, value: object) -> None:
    node = SubElement(root, name)
    node.text = str(value)


def write_tvshow_nfo(path: Path, album: Album) -> None:
    root = Element('tvshow')
    _sub(root, 'title', album.title)
    _sub(root, 'originaltitle', album.title)
    _sub(root, 'sorttitle', album.title)
    _sub(root, 'plot', album.plot)
    if album.year:
        _sub(root, 'year', album.year)
    _sub(root, 'status', 'Ended' if album.ended else 'Continuing')
    _sub(root, 'genre', album.category)
    for tag in album.tags:
        _sub(root, 'genre', tag)
    _sub(root, 'studio', '黄果短剧')
    uid = SubElement(root, 'uniqueid', {'type': 'huangguoai', 'default': 'true'})
    uid.text = str(album.id)
    _write_xml(path, root)


def write_episode_nfo(path: Path, album: Album, episode: Episode) -> None:
    root = Element('episodedetails')
    _sub(root, 'title', episode.title)
    _sub(root, 'showtitle', album.title)
    _sub(root, 'season', 1)
    _sub(root, 'episode', episode.number)
    _sub(root, 'plot', episode.plot or album.plot)
    _sub(root, 'studio', '黄果短剧')
    uid = SubElement(root, 'uniqueid', {'type': 'huangguoai', 'default': 'true'})
    uid.text = f'{album.id}-{episode.number}'
    _write_xml(path, root)
