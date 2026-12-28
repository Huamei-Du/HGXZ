from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import argparse
import json
import logging
import logging.handlers
import os
import shutil
import signal
import threading
import time
import re

from .core import (ALBUM_DIR_RE, Album, Episode, build_episode_filename,
                   build_series_groups, parse_series, sanitize_filename,
                   series_id, title_key, write_episode_nfo, write_tvshow_nfo)
from .download import download_hls, probe_media, validate_media
from .cover import valid_cover, write_cover
from .site import HuangguoClient
from .state import StateDB
from .version import build_label

LOG = logging.getLogger('HGXZ')


def make_client(site: dict) -> HuangguoClient:
    """按配置装配站点客户端（含浏览器伪装参数）。"""
    browser_cfg = site.get('browser') or {}
    return HuangguoClient(
        site['base_url'],
        float(site.get('request_interval', 2)),
        int(site.get('timeout', 30)),
        backup_urls=site.get('backup_urls', []),
        browser_profile=str(browser_cfg.get('profile', 'chrome')),
        browser_proxy=(str(browser_cfg['proxy']) if browser_cfg.get('proxy') else None),
        api_base=str(site.get('api_base') or ''),
        image_base=str(site.get('image_base') or ''),
    )


class Archiver:
    MAX_CATEGORY_PAGES = 100

    def __init__(self, config: dict):
        self.config = config
        site = config['site']
        self.client = make_client(site)
        self.root = Path(config['download']['root'])
        self.state = StateDB(Path(config['state']['database']))
        self.retries = int(config['download'].get('retries', 3))
        self.minimum_duration = float(config['download'].get('minimum_duration', 3))
        self.recheck_days = float(config['download'].get('recheck_days', 7))
        self.failure_cooldown_hours = float(config['download'].get('failure_cooldown_hours', 24))
        self.episode_timeout = float(config['download'].get('episode_timeout', 1800))
        # 发现阶段按剧名归组的结果（album_id → 剧集条目），供同步阶段复用
        self._groups: dict[str, dict] = {}
        # 旧版单集目录 ID 形态（24 位十六进制视频 ID）
        self._video_id_re = re.compile(r'^[0-9a-fA-F]{24}$')

    def close(self):
        self.client.close()
        self.state.close()

    def discover(self) -> list[tuple[str, dict]]:
        seen: set[str] = set()
        out: list[tuple[str, dict]] = []
        for category in self.config['site']['categories']:
            try:
                category_ids = self._discover_category(category)
            except Exception as error:
                # 单个分类挂掉（path 写错、站点改版、临时 5xx）不该把整轮同步
                # 带走：先记清楚是哪个分类、哪个地址，再继续跑下一个。
                LOG.error('category=%s failed (path=%s): %s; skipped, continuing',
                          category.get('name'), category.get('path'), error)
                continue
            LOG.info('category=%s discovered=%d', category.get('name'), len(category_ids))
            for album_id in category_ids:
                if album_id not in seen:
                    seen.add(album_id)
                    out.append((album_id, category))
        return out

    def _discover_category(self, category: dict) -> list[str]:
        """拉完分类标签下的全部视频，按剧名归组，返回剧集（专辑）ID 列表。"""
        path = category.get('path') or category.get('slug') or ''
        videos = self.client.category_videos(path)
        if not videos:
            raise RuntimeError(f'分类 {path} 没有返回任何作品（请确认标签 slug 是否正确）')
        groups = build_series_groups(videos)
        if not groups:
            raise RuntimeError(f'分类 {path} 的视频条目无法归组（请检查接口返回格式）')
        ids: list[str] = []
        for group in groups:
            ids.append(group['id'])
            current = self._groups.get(group['id'])
            if current is None or (current.get('category') or {}).get('name') == category.get('name'):
                self._groups[group['id']] = {**group, 'category': category}
        LOG.info('category=%s videos=%d series=%d', category.get('name'),
                 len(videos), len(groups))
        return ids

    def _group_for(self, album_id: str, category: dict) -> dict | None:
        """取剧集分组；手动同步单部剧（WebUI/--only-id）时状态里没有，重新扫分类补。"""
        gid = str(album_id)
        if gid in self._groups:
            return self._groups[gid]
        categories = self.config['site']['categories']
        ordered = [category] + [c for c in categories if c is not category]
        for cat in ordered:
            try:
                videos = self.client.category_videos(cat.get('path') or cat.get('slug') or '')
            except Exception as exc:
                LOG.debug('reload category %s for album %s failed: %s',
                          cat.get('name'), album_id, exc)
                continue
            for group in build_series_groups(videos):
                current = self._groups.get(group['id'])
                if current is None or (current.get('category') or {}).get('name') == cat.get('name'):
                    self._groups[group['id']] = {**group, 'category': cat}
            if gid in self._groups:
                return self._groups[gid]
        return None

    def _library_dirs(self, library: str) -> list[Path]:
        primary = self.root / library
        others: list[Path] = []
        try:
            others = [p for p in self.root.iterdir()
                      if p.is_dir() and p.name != library and not p.name.startswith('.')]
        except OSError:
            pass
        return [primary, *others]

    def _adopt_existing_dir(self, album_id: str, title: str, library: str) -> Path | None:
        """新站换了 ID 体系后，按干净标题找旧站建的目录并复用，避免重复下载。

        只做保守匹配：归一化标题完全相同，或旧目录标题是当前标题的前缀
        （旧标题通常不带「EPxx …」尾巴）；命中多个候选时放弃。
        """
        key = title_key(title)
        if len(key) < 3:
            return None
        matches: list[tuple[Path, str, bool]] = []
        for base in self._library_dirs(library):
            if not base.is_dir():
                continue
            try:
                entries = sorted(base.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_dir():
                    continue
                parsed = ALBUM_DIR_RE.match(entry.name)
                if not parsed:
                    continue
                folder_key = title_key(parsed.group(1))
                if not folder_key:
                    continue
                if folder_key == key:
                    matches.append((entry, parsed.group(2), True))
                elif len(folder_key) >= 5 and key.startswith(folder_key):
                    matches.append((entry, parsed.group(2), False))
        if not matches:
            return None
        exact = [m for m in matches if m[2]]
        pool = exact or matches
        # 多个候选无法判断归属时宁可不复用
        distinct = {m[0] for m in pool}
        if len(distinct) != 1:
            LOG.debug('album=%s 匹配到多个旧目录，放弃自动复用: %s', album_id,
                      [p.name for p in list(distinct)[:4]])
            return None
        entry, old_id, _ = pool[0]
        if str(old_id) != str(album_id):
            try:
                self.state.rekey_album(str(old_id), str(album_id))
            except Exception as exc:
                LOG.debug('rekey album %s -> %s failed: %s', old_id, album_id, exc)
            LOG.info('album=%s [%s] 复用已有目录: %s（原 ID %s）',
                     album_id, title, entry.name, old_id)
        else:
            LOG.debug('album=%s 复用已有目录: %s', album_id, entry.name)
        return entry

    def _album_dir(self, album, category: dict) -> Path:
        library = sanitize_filename(category['library'])
        row = self.state.album_row(album.id)
        stored = (row['directory'] if row else '') or ''
        if stored:
            stored_path = Path(stored)
            # Prefer the directory recorded in the state DB so a title change
            # on the site does not strand the old folder (and duplicate the
            # album in Emby). Only trust paths that still exist inside the
            # current media root and library.
            try:
                if (stored_path.is_dir() and stored_path.is_relative_to(self.root)
                        and stored_path.parent.name == library):
                    return stored_path
            except OSError:
                pass
        # 数据库里没记录时（首次同步/换库），按净标题找旧站留下的目录并接管，
        # 免得同一部剧在媒体库里躺两份。
        adopted = self._adopt_existing_dir(str(album.id), album.title, library)
        if adopted is not None:
            return adopted
        return self.root / library / f'{sanitize_filename(album.title)} [huangguo-{album.id}]'

    def _complete_and_fresh(self, album_id: str) -> bool:
        row = self.state.album_row(album_id)
        if row is None or not row['ended'] or row['episode_count'] < 1:
            return False
        if not self.state.album_is_complete(album_id, row['episode_count']):
            return False
        if not row['last_checked_at']:
            return False
        try:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row['last_checked_at'])
        except ValueError:
            return False
        return age.total_seconds() < self.recheck_days * 86400

    def _sync_cover(self, album, poster: Path) -> None:
        # 新站封面是带前 100 字节 XOR 掩码的图片，cover.py 会自动解；地址
        # 直接来自列表/详情的 cover（已拼好图片 CDN）。
        url = album.cover_url
        if not url:
            return
        try:
            write_cover(self.client.get_bytes(url), poster)
        except Exception as exc:
            LOG.warning('album=%s cover failed: %s', album.id, exc)

    def _recorded_video_path(self, album_id: str, number: int) -> Path | None:
        """Path the episode was actually downloaded to, if it still exists."""
        row = self.state.episode_row(album_id, number)
        if not row or not row['path']:
            return None
        path = Path(row['path'])
        return path if path.exists() else None

    @staticmethod
    def _find_episode_video(season_dir: Path, number: int) -> Path | None:
        """Locate an already-downloaded episode regardless of its title prefix.

        The site occasionally renames a show; the existing files keep the old
        name, so matching on the episode number alone avoids downloading a
        second copy into the same folder.
        """
        pattern = re.compile(rf'\.S01E{number:02d}\.(mp4|mkv|ts)$', re.I)
        try:
            for candidate in season_dir.iterdir():
                if candidate.is_file() and pattern.search(candidate.name):
                    return candidate
        except OSError:
            return None
        return None

    @staticmethod
    def _single_video_file(folder: Path) -> Path | None:
        candidates: list[Path] = []
        for search in (folder / 'Season 01', folder):
            if not search.is_dir():
                continue
            try:
                candidates = [p for p in sorted(search.iterdir())
                              if p.is_file() and p.suffix.lower() in ('.mp4', '.mkv', '.ts')]
            except OSError:
                continue
            if candidates:
                break
        return candidates[0] if len(candidates) == 1 else None

    @staticmethod
    def _cleanup_legacy_album_dir(folder: Path) -> None:
        """清掉旧版单集目录里我们生成的元数据壳；有未知文件时留着不删。"""
        season = folder / 'Season 01'
        try:
            if season.is_dir():
                for child in list(season.iterdir()):
                    if child.is_file() and child.suffix.lower() in ('.nfo', '.jpg', '.part'):
                        child.unlink(missing_ok=True)
                try:
                    season.rmdir()
                except OSError:
                    pass
            for name in ('tvshow.nfo', 'poster.jpg'):
                target = folder / name
                if target.is_file():
                    target.unlink(missing_ok=True)
            try:
                folder.rmdir()
            except OSError:
                pass
        except OSError:
            pass

    def _claim_legacy_episode(self, album, number: int, library: str,
                              season_dir: Path) -> Path | None:
        """1.3.0 曾把新站每条视频当一张专辑，建了「整条标题 [huangguo-视频ID]」
        的单集目录。升级到按剧名归组后，把其中匹配本次剧名+集号的视频文件
        移进新剧集目录（省得重下），并清掉旧壳与旧状态行。"""
        target = season_dir / build_episode_filename(album.title, number)
        if target.exists():
            return None
        for base in self._library_dirs(library):
            if not base.is_dir():
                continue
            try:
                entries = sorted(base.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_dir():
                    continue
                match = ALBUM_DIR_RE.match(entry.name)
                if not match or not self._video_id_re.match(match.group(2)):
                    continue
                folder_series, folder_ep = parse_series(match.group(1).strip())
                if folder_ep != number or not folder_series:
                    continue
                if series_id(folder_series) != str(album.id):
                    continue
                source = self._single_video_file(entry)
                if source is None:
                    continue
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(source), str(target))
                except OSError as exc:
                    LOG.warning('album=%s ep=%s 迁移旧目录失败 %s: %s',
                                album.id, number, entry.name, exc)
                    continue
                self._cleanup_legacy_album_dir(entry)
                old_id = match.group(2)
                try:
                    self.state.delete_album(old_id)
                except Exception as exc:
                    LOG.debug('delete legacy album row %s failed: %s', old_id, exc)
                LOG.info('album=%s ep=%s 迁移旧版单集目录: %s -> %s',
                         album.id, number, entry.name, target.name)
                return target
        return None

    def sync_album(self, album_id: str, category: dict, *,
                   metadata_only: bool = False,
                   max_episodes: int | None = None,
                   force: bool = False) -> dict:
        group = self._group_for(album_id, category)
        if group is None:
            raise RuntimeError(f'未找到剧集 {album_id}（可能已下架或分类已调整）')
        entries = list(group['episodes'])
        if max_episodes is not None:
            entries = entries[:max_episodes]
        first = group['episodes'][0]
        first_item = first.get('item') or {}
        tags: list[str] = []
        for entry in group['episodes']:
            for tag in (entry.get('item') or {}).get('tags') or []:
                name = tag.get('name') if isinstance(tag, dict) else str(tag)
                name = str(name or '').strip()
                if name and name not in tags:
                    tags.append(name)
        cover = self.client.image_url(str(first_item.get('cover') or
                                          first_item.get('horizontalCover') or ''))
        year = 0
        for key in ('publishedAt',):
            match = re.match(r'(20\d{2})', str(first_item.get(key) or ''))
            if match:
                year = int(match.group(1))
                break
        plot = ''
        detail0 = None
        try:
            detail0 = self.client.video_detail(first['video_id'])
        except Exception as exc:
            LOG.debug('album=%s load first video detail failed: %s', group['id'], exc)
        if detail0:
            plot = str(detail0.get('description') or detail0.get('seoDescription') or '').strip()
            for tag in detail0.get('tags') or []:
                name = tag.get('name') if isinstance(tag, dict) else str(tag)
                name = str(name or '').strip()
                if name and name not in tags:
                    tags.append(name)
        all_numbers = [int(entry['episode']) for entry in group['episodes']]
        album = Album(group['id'], category['name'], group['title'], plot, year,
                      tags, len(all_numbers), False, cover, all_numbers)
        album_dir = self._album_dir(album, category)
        self.state.upsert_album(album.id, album.category, album.title,
                                album.episode_count, album.ended,
                                str(album_dir))
        season_dir = album_dir / 'Season 01'
        season_dir.mkdir(parents=True, exist_ok=True)
        write_tvshow_nfo(album_dir / 'tvshow.nfo', album)
        poster = album_dir / 'poster.jpg'
        if not valid_cover(poster):
            self._sync_cover(album, poster)
        limit = len(entries)
        done = 0
        failed_episodes: list[int] = []
        pending = [e for e in entries if not self.state.episode_done(album.id, e['episode'])]
        if pending and not metadata_only:
            LOG.info('album=%s [%s] 开始同步: 待下载 %d/%d 集', album.id, album.title, len(pending), limit)
        for entry in entries:
            number = int(entry['episode'])
            video_id = str(entry['video_id'])
            video = season_dir / build_episode_filename(album.title, number)
            ep = Episode(album.id, number, f'S01E{number:02d}', album.plot)
            if metadata_only:
                write_episode_nfo(video.with_suffix('.nfo'), album, ep)
                continue
            if self.state.episode_done(album.id, number):
                recorded = self._recorded_video_path(album.id, number) or video
                if not recorded.with_suffix('.nfo').exists():
                    write_episode_nfo(recorded.with_suffix('.nfo'), album, ep)
                done += 1
                continue
            existing = self._find_episode_video(season_dir, number)
            if existing is None:
                existing = self._claim_legacy_episode(album, number, category['library'], season_dir)
            if existing is None:
                write_episode_nfo(video.with_suffix('.nfo'), album, ep)
                if video.exists():
                    existing = video
            if existing is not None:
                try:
                    info = probe_media(existing)
                    if validate_media(info, self.minimum_duration):
                        self.state.mark_episode(album.id, number, str(existing), 'done',
                                                info.get('size', 0))
                        if not existing.with_suffix('.nfo').exists():
                            write_episode_nfo(existing.with_suffix('.nfo'), album, ep)
                        done += 1
                        continue
                except Exception:
                    pass
            if not force:
                failed_at = self.state.episode_failed_at(album.id, number)
                if failed_at:
                    try:
                        age = datetime.now(timezone.utc) - datetime.fromisoformat(failed_at)
                    except ValueError:
                        age = None
                    if age is not None and age.total_seconds() < self.failure_cooldown_hours * 3600:
                        LOG.info('album=%s ep=%s in cooldown, skipping', album.id, number)
                        continue
            LOG.info('album=%s [%s] 第 %d/%d 集 开始下载 (video=%s)...',
                     album.id, album.title, number, limit, video_id)
            last = None
            succeeded = False
            for attempt in range(1, self.retries + 1):
                try:
                    source = self.client.play_video(video_id)
                    info = download_hls(source.url, video, self.client.page_referer(video_id),
                                        self.minimum_duration, timeout=self.episode_timeout,
                                        session=self.client.session, headers=source.headers)
                    self.state.mark_episode(album.id, number, str(video), 'done',
                                            info.get('size', 0))
                    done += 1
                    succeeded = True
                    size_mb = (info.get('size', 0) or 0) / (1024 * 1024)
                    LOG.info('album=%s [%s] 第 %d/%d 集 下载完成 (时长 %.0f秒, 大小 %.1fMB)',
                             album.id, album.title, number, limit, info.get('duration', 0), size_mb)
                    break
                except Exception as exc:
                    last = exc
                    err_msg = str(exc).lower()
                    if any(k in err_msg for k in (
                            'm3u8', '播放清单', 'parameters error', '参数错误',
                            '分片不是有效媒体数据')):
                        # 可能是接口下发的播放地址过期/换了，下次重试前重拉一次详情
                        self.client.forget_detail(video_id)
                    transient = any(k in err_msg for k in (
                        'http 5', '502', '503', '504', 'timeout', 'timed out',
                        'connection', 'reset', 'eof', 'broken pipe'))
                    is_permanent = (not transient) and any(k in err_msg for k in (
                        'empty video_url', 'play endpoint failed', 'not found', '404', '403',
                        '不存在', '已下架', '下架', '加密通道未启用', '不在官网开放列表',
                        '没有官网开放的可播放集'
                    ))
                    LOG.warning('album=%s ep=%s attempt=%s failed=%s',
                                album.id, number, attempt, exc)
                    if is_permanent:
                        LOG.error('album=%s ep=%s permanent failure, skipping retries: %s',
                                  album.id, number, exc)
                        break
                    if attempt < self.retries:
                        time.sleep([5, 15, 30][min(attempt - 1, 2)])
            if not succeeded:
                self.state.mark_episode(album.id, number, str(video), 'failed')
                failed_episodes.append(number)
                LOG.error('album=%s ep=%s giving up after %s attempt(s): %s',
                          album.id, number, attempt, last)
        if pending and done == limit and not metadata_only:
            LOG.info('album=%s [%s] 全部 %d 集已下载完毕', album.id, album.title, limit)
        result = {'album': asdict(album), 'directory': str(album_dir),
                  'episodes_done': done, 'metadata_only': metadata_only}
        if failed_episodes:
            result['failed_episodes'] = failed_episodes
            LOG.error('album=%s finished with %d failed episodes: %s',
                      album.id, len(failed_episodes), failed_episodes)
        return result

    def scan(self, *, metadata_only=False, only_id=None,
             max_albums=None, max_episodes=None):
        force = bool(only_id)
        if only_id:
            # 单部同步时沿用状态库里原来的分类配置（决定归档媒体库），
            # 没有记录才退回第一个分类。
            row = self.state.album_row(str(only_id))
            want = row['category'] if row else ''
            category = next((c for c in self.config['site']['categories']
                             if c['name'] == want), None) \
                or self.config['site']['categories'][0]
            found = [(str(only_id), category)]
        else:
            found = self.discover()
        if max_albums:
            found = found[:max_albums]
        results = []
        failures = 0
        skipped_complete = 0
        for album_id, category in found:
            if not force and self._complete_and_fresh(album_id):
                skipped_complete += 1
                continue
            try:
                result = self.sync_album(
                    album_id, category, metadata_only=metadata_only,
                    max_episodes=max_episodes, force=force)
                results.append(result)
                if result.get('failed_episodes'):
                    failures += 1
            except Exception as exc:
                failures += 1
                LOG.exception('sync album %s failed: %s', album_id, exc)
        episodes_done = sum(r.get('episodes_done', 0) for r in results)
        LOG.info('sync finished synced=%d failures=%d skipped=%d episodes=%d',
                 len(results), failures, skipped_complete, episodes_done)
        return results, failures


class ConfigError(RuntimeError):
    """配置文件缺失或写错，用一句人话代替 traceback。"""


_REQUIRED_PATHS = (
    ('site', 'base_url'),
    ('download', 'root'),
    ('state', 'database'),
)


def load_config(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(
            f'配置文件不存在: {path}\n'
            '  Docker 部署要多做一步：把仓库里的 config.example.json 复制到宿主机上\n'
            '  挂载到 /config 的那个目录，并改名为 config.json，然后重启容器。\n'
            '  也请顺手确认 compose 的 volumes 里确实有 "<宿主目录>:/config"。')
    try:
        config = json.loads(path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f'配置文件 JSON 语法错误: {path} 第 {exc.lineno} 行第 {exc.colno} 列 — {exc.msg}\n'
            '  JSON 不允许多余的逗号、注释和单引号，改完再重启。') from None
    if not isinstance(config, dict):
        raise ConfigError(f'配置文件顶层必须是一个 JSON 对象: {path}')
    for section, key in _REQUIRED_PATHS:
        block = config.get(section)
        if not isinstance(block, dict) or not block.get(key):
            raise ConfigError(
                f'配置文件缺少必填项 {section}.{key}: {path}\n'
                '  直接对照 config.example.json 补齐即可。')
    return config


def run_daemon(config: dict, schedule: str, web_port: int = 8099) -> int:
    from .web.app import (create_app, mark_sync_finished, release_sync,
                          set_shared_state, try_acquire_sync)
    from .web.log_handler import LogBuffer
    import uvicorn

    log_buf = LogBuffer()
    formatter = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    log_buf.setFormatter(formatter)
    root_logger = logging.getLogger('HGXZ')
    root_logger.addHandler(log_buf)

    log_dir_str = config.get('log', {}).get('directory', '')
    if log_dir_str:
        log_dir = Path(log_dir_str)
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.TimedRotatingFileHandler(
            log_dir / 'hgxz.log', when='midnight', backupCount=30,
            encoding='utf-8')
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    # 必须放在 handler 装好之后：这样横幅既能进日志文件，也能进 WebUI 的日志面板，
    # 成为启动后的第一行，方便确认容器跑的是哪一次构建。
    LOG.info('HGXZ %s', build_label())

    archiver = Archiver(config)
    # 让「指纹版本 / 出站代理」紧跟版本横幅出现在启动日志里，别等第一次同步
    try:
        archiver.client.session.warmup()
    except Exception as exc:  # 传输层起不来也要把原因说清楚，而不是静默
        LOG.warning('HTTP 传输层初始化失败: %s', exc)
    # 把每个分类要抓的地址原样打出来：path 写错（比如多带了页码）是 404 的
    # 头号原因，写在启动日志里就不用再翻 config.json 对照。
    for category in config['site']['categories']:
        LOG.info('分类: %s -> %s（媒体库 %s）', category.get('name'),
                 category.get('path'), category.get('library', '-'))
    archiver_ref = [archiver]
    set_shared_state(archiver.state, log_buf, archiver_ref)

    from .web.app import _sync_status

    try:
        hour, minute = (int(part) for part in schedule.split(':'))
    except ValueError:
        LOG.error('invalid --schedule %r, expected HH:MM', schedule)
        return 1

    def sync_loop():
        while True:
            # Manual syncs (WebUI) and this loop must never run concurrently:
            # they would download the same episode into the same .part file.
            if not try_acquire_sync():
                LOG.warning('scheduled sync skipped: another sync is already running')
            else:
                try:
                    archiver.scan()
                    mark_sync_finished()
                except Exception as exc:
                    _sync_status['last_error'] = str(exc)
                    LOG.exception('sync failed')
                finally:
                    release_sync()

            now = datetime.now()
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            wait_seconds = (target - now).total_seconds()
            LOG.info('next sync at %s (%.0f seconds from now)',
                     target.strftime('%Y-%m-%d %H:%M:%S'), wait_seconds)
            deadline = time.monotonic() + wait_seconds
            while time.monotonic() < deadline:
                time.sleep(30)

    sync_thread = threading.Thread(target=sync_loop, daemon=True, name='sync-daemon')
    sync_thread.start()

    def _handle_stop(signum, _frame):
        # docker stop / 面板上的“停止”先发 SIGTERM，10 秒内没退出就升级成 SIGKILL，
        # 容器层面显示为 137（128+9）。同步线程可能正卡在 libcurl 的 C 调用或
        # ffmpeg 子进程上，等它自然收尾往往超过 10 秒，所以这里记一行日志就退出：
        # 停止动作干脆，日志里也能看出是“被人叫停”而不是“崩了”。
        # 未下完的分片只是 .part，下次同步会重下这一段，不会污染成片。
        name = signal.Signals(signum).name
        LOG.info('收到 %s，退出（未完成的下载会在下次同步时续上）', name)
        logging.shutdown()
        os._exit(0)

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _handle_stop)
        except (ValueError, OSError):
            # 非主线程或环境不支持时忽略，不影响正常跑
            pass
    if hasattr(signal, 'SIGBREAK'):
        # Windows 上 Ctrl+Break / 停止进程走这条，本地调试时也能干净退出
        try:
            signal.signal(signal.SIGBREAK, _handle_stop)
        except (ValueError, OSError):
            pass

    LOG.info('WebUI starting on port %s', web_port)
    app = create_app()
    uvicorn.run(app, host='0.0.0.0', port=web_port, log_level='warning')
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog='HGXZ', description='黄果下载')
    parser.add_argument('--config', default='/config/config.json')
    parser.add_argument('--metadata-only', action='store_true')
    parser.add_argument('--only-id', type=str)
    parser.add_argument('--max-albums', type=int)
    parser.add_argument('--max-episodes', type=int)
    parser.add_argument('--rebuild-covers', action='store_true')
    parser.add_argument('--scan-existing', action='store_true',
                        help='扫描媒体目录，将已有视频注册到状态库')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--daemon', action='store_true',
                        default=os.environ.get('DAEMON', '').lower() in ('1', 'true', 'yes'),
                        help='常驻运行：启动后同步一次，之后每天定时同步，同时开启 WebUI')
    parser.add_argument('--schedule', default=os.environ.get('SCHEDULE', '03:30'),
                        help='--daemon 模式下的每日同步时间 HH:MM')
    parser.add_argument('--port', type=int, default=8099,
                        help='WebUI 端口（默认 8099）')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    if not args.daemon:
        # --daemon 由 run_daemon 在装好 handler 之后再打横幅，这里不重复打。
        logging.getLogger('HGXZ').info('HGXZ %s', build_label())
    umask_val = os.environ.get('UMASK')
    if umask_val:
        try:
            os.umask(int(umask_val, 8))
        except Exception as exc:
            logging.getLogger('HGXZ').warning('failed to set umask=%s: %s', umask_val, exc)
    try:
        config = load_config(Path(args.config))
    except ConfigError as exc:
        LOG.error('%s', exc)
        return 2

    if args.daemon:
        return run_daemon(config, args.schedule, args.port)

    if args.scan_existing:
        from .scanner import scan_existing
        state = StateDB(Path(config['state']['database']))
        try:
            result = scan_existing(
                Path(config['download']['root']), state,
                float(config['download'].get('minimum_duration', 3)))
        finally:
            state.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.rebuild_covers:
        from .rebuild_covers import rebuild
        client = make_client(config['site'])
        result = rebuild(Path(config['download']['root']), client)
        client.close()
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result['failed'] == 0 else 1

    archiver = Archiver(config)
    try:
        results, failures = archiver.scan(
            metadata_only=args.metadata_only, only_id=args.only_id,
            max_albums=args.max_albums, max_episodes=args.max_episodes)
    finally:
        archiver.close()
    if args.json:
        print(json.dumps({'results': results, 'failures': failures},
                         ensure_ascii=False, indent=2))
    return 0 if failures == 0 else 2


if __name__ == '__main__':
    raise SystemExit(main())
