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
                   series_id, title_key, update_tvshow_category,
                   write_episode_nfo, write_tvshow_nfo)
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
        self._groups.clear()
        results, _failed = self._scan_all_categories()
        if not results:
            return []
        groups = self._merge_category_groups(results)
        if self._search_fill_enabled():
            added = self._fill_groups_by_search(groups)
            if added:
                LOG.info('discover: 搜索补全 %d 集（部分旧集不在分类标签列表里）', added)
        out: list[tuple[str, dict]] = []
        for group in groups:
            self._groups[group['id']] = group
            out.append((group['id'], group['category']))
        LOG.info('discover: %d 个分类 -> %d 集 -> %d 部剧（多集 %d 部）',
                 len(results), sum(len(g['episodes']) for g in groups), len(groups),
                 sum(1 for g in groups if len(g['episodes']) > 1))
        return out

    def _search_fill_enabled(self) -> bool:
        """是否用站点搜索接口给每部剧补集（config: site.search_fill，默认开）。"""
        return bool(self.config['site'].get('search_fill', True))

    def _scan_all_categories(self) -> tuple[list[tuple[dict, list[dict]]],
                                            list[tuple[dict, Exception]]]:
        """按配置顺序拉每个分类的全部视频，返回 ``(results, failed)``。

        ``results`` 是 ``[(category, videos), ...]``，``failed`` 是
        ``[(category, error), ...]``；单个分类失败只记日志并继续（由调用方决定
        是否因此中止，重建分类就要求全部分类都成功）。
        """
        results: list[tuple[dict, list[dict]]] = []
        failed: list[tuple[dict, Exception]] = []
        for category in self.config['site']['categories']:
            path = category.get('path') or category.get('slug') or ''
            try:
                videos = self.client.category_videos(path, name=str(category.get('name') or ''))
                if not videos:
                    raise RuntimeError(f'分类 {path} 没有返回任何作品（请确认标签 slug 是否正确）')
                results.append((category, videos))
                LOG.info('category=%s videos=%d', category.get('name'), len(videos))
            except Exception as exc:
                failed.append((category, exc))
                # 单个分类挂掉（path 写错、站点改版、临时 5xx）不该把整轮同步
                # 带走：先记清楚是哪个分类、哪个地址，再继续跑下一个。
                LOG.error('category=%s failed (path=%s): %s; skipped, continuing',
                          category.get('name'), path, exc)
        return results, failed

    def _merge_category_groups(self, results: list[tuple[dict, list[dict]]]) -> list[dict]:
        """跨分类把同一部剧的集合并成一个分组。

        站点常把同一部剧的不同集挂在不同标签下（例如 EP7 只在黄果原创、EP8
        只在黄果短剧），以前按分类各自归组再按剧集 ID 去重，后一个分类里
        同一部剧的其它集会被整组丢掉。这里先按视频 ID 去重（配置顺序先到
        先得，决定视频归属分类），再把所有分类的视频放在一起按剧名归组；
        每部剧归入组内视频所属分类中最靠前的那个。
        """
        if not results:
            return []
        order = {id(category): idx for idx, (category, _videos) in enumerate(results)}
        seen: set[str] = set()
        videos: list[dict] = []
        owner: dict[str, dict] = {}
        for category, items in results:
            for item in items:
                if not isinstance(item, dict):
                    continue
                vid = str(item.get('id') or '').strip()
                if not vid or vid in seen:
                    continue
                seen.add(vid)
                videos.append(item)
                owner[vid] = category
        merged: list[dict] = []
        for group in build_series_groups(videos):
            cats = [owner[str(entry.get('video_id'))] for entry in group['episodes']
                    if str(entry.get('video_id')) in owner]
            category = (min(cats, key=lambda c: order.get(id(c), len(order))) if cats
                        else results[0][0])
            merged.append({**group, 'category': category})
        # 保持配置里的分类顺序（同一分类内维持归组时的顺序）
        merged.sort(key=lambda g: order.get(id(g['category']), len(order)))
        return merged

    def _fill_groups_by_search(self, groups: list[dict]) -> int:
        """用站点搜索接口给每部剧补集，返回新增的集数。

        分类标签只列出打了该标签的视频，有些旧集不在任何已配置分类里但仍能
        被搜索到。搜索结果里只收 series_id 与当前剧相同的条目，再按原有归组
        规则重建（同集号保留最新、没集号补空号，与分类列表里的条目一致处
        理）。搜索失败只记 debug，不影响本轮同步。
        """
        search = getattr(self.client, 'search_videos', None)
        if not callable(search):
            return 0
        known: set[str] = {str(e['video_id']) for g in groups for e in g['episodes']}
        added = 0
        for group in groups:
            if not group.get('episodes'):
                continue
            try:
                found = search(str(group.get('title') or ''))
            except Exception as exc:
                LOG.debug('album=%s 搜索补集失败: %s', group.get('id'), exc)
                continue
            fresh: list[dict] = []
            rejected: list[dict] = []
            for item in found or []:
                if not isinstance(item, dict):
                    continue
                vid = str(item.get('id') or '').strip()
                if not vid or vid in known or vid in rejected:
                    continue
                series, _ep = parse_series(str(item.get('title') or ''))
                if series_id(series) != group['id']:
                    rejected.append(item)
                    continue
                known.add(vid)
                fresh.append(item)
            if not fresh:
                continue
            base_items = [e['item'] for e in group['episodes'] if e.get('item')]
            rebuilt = [g for g in build_series_groups(base_items + fresh)
                       if g['id'] == group['id']]
            if not rebuilt:
                continue
            new_group = rebuilt[0]
            grown = len(new_group['episodes']) - len(group['episodes'])
            group.update({k: v for k, v in new_group.items() if k != 'category'})
            if grown > 0:
                added += grown
                LOG.info('album=%s [%s] 搜索补到 %d 集，现共 %d 集',
                         group['id'], group['title'], grown, len(group['episodes']))
        return added

    def _group_for(self, album_id: str, category: dict) -> dict | None:
        """取剧集分组；手动同步单部剧（WebUI/--only-id）时状态里没有，重新扫分类补。"""
        gid = str(album_id)
        if gid in self._groups:
            return self._groups[gid]
        results, _failed = self._scan_all_categories()
        if not results:
            return None
        groups = self._merge_category_groups(results)
        for group in groups:
            self._groups[group['id']] = group
        target = self._groups.get(gid)
        if target is not None and self._search_fill_enabled():
            self._fill_groups_by_search([target])
        return target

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
    def _cleanup_legacy_album_dir(folder: Path) -> bool:
        """清掉旧版单集目录里我们生成的元数据壳；有未知文件时留着不删。

        返回 True 表示目录已被清空删除。
        """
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
        return not folder.exists()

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

    # ---------------------------------------------------------- 重建本地分类

    _VIDEO_SUFFIXES = ('.mp4', '.mkv', '.ts')
    _EPISODE_FILE_RE = re.compile(r'\.S01E(\d+)\.(?:mp4|mkv|ts)$', re.I)

    def _iter_album_dirs(self) -> list[dict]:
        """列出媒体根下每个库目录里的 [huangguo-*] 剧集目录。"""
        found: list[dict] = []
        try:
            libraries = sorted(p for p in self.root.iterdir()
                               if p.is_dir() and not p.name.startswith('.'))
        except OSError:
            return found
        for library in libraries:
            try:
                entries = sorted(library.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_dir() or entry.name.startswith('.'):
                    continue
                match = ALBUM_DIR_RE.match(entry.name)
                if not match:
                    continue
                found.append({'path': entry, 'library': library.name,
                              'title': match.group(1).strip(),
                              'raw_id': match.group(2)})
        return found

    @classmethod
    def _video_files(cls, folder: Path) -> list[Path]:
        files: list[Path] = []
        for search in (folder / 'Season 01', folder):
            if not search.is_dir():
                continue
            try:
                children = sorted(search.iterdir())
            except OSError:
                continue
            for child in children:
                if child.is_file() and child.suffix.lower() in cls._VIDEO_SUFFIXES \
                        and not child.name.startswith('.'):
                    files.append(child)
        return files

    @staticmethod
    def _episode_of_video(group: dict, video_id: str) -> int | None:
        for entry in group.get('episodes') or []:
            if str(entry.get('video_id')) == str(video_id):
                try:
                    return int(entry.get('episode') or 0) or None
                except (TypeError, ValueError):
                    return None
        return None

    @staticmethod
    def _match_group_id(title: str, raw_id: str, groups: dict,
                        video_map: dict[str, str],
                        title_keys: dict[str, set[str]]) -> str | None:
        """把本地剧集目录匹配到当前站点的剧集分组（返回分组 ID 或 None）。"""
        if raw_id in groups:
            return raw_id
        if raw_id in video_map:
            # 1.3.0 的单集目录：目录 ID 就是某条视频的 24 位 ID
            return video_map[raw_id]
        series_text, _ = parse_series(title)
        sid = series_id(series_text)
        if sid in groups:
            return sid
        key = title_key(title)
        exact = title_keys.get(key)
        if exact:
            return next(iter(exact)) if len(exact) == 1 else None
        if len(key) >= 4:
            candidates: set[str] = set()
            for gid, group in groups.items():
                gkey = title_key(group['title'])
                if len(gkey) < 4:
                    continue
                if key.startswith(gkey) or gkey.startswith(key):
                    candidates.add(gid)
            if len(candidates) == 1:
                return candidates.pop()
        return None

    def _merge_album_dir_into(self, source: dict, group: dict, dest_dir: Path,
                              dest_season: Path, video_map: dict[str, str],
                              dry_run: bool, summary: dict) -> None:
        """把一个旧剧集目录里的视频移进目标剧集目录（按 S01EXX 改名）。"""
        src_dir: Path = source['path']
        raw_id = source['raw_id']
        gid = group['id']
        videos = self._video_files(src_dir)
        if not videos:
            if dry_run:
                summary['removed_dirs'] += 1
                return
            if self._cleanup_legacy_album_dir(src_dir):
                summary['removed_dirs'] += 1
                if raw_id != gid:
                    self.state.delete_album(raw_id)
            return
        legacy = raw_id in video_map
        moved_any = False
        moved_all = True
        for video in videos:
            number: int | None = None
            if legacy:
                number = self._episode_of_video(group, raw_id)
            if number is None:
                match = self._EPISODE_FILE_RE.search(video.name)
                if match:
                    number = int(match.group(1))
            if number is None and len(videos) == 1:
                _, parsed_ep = parse_series(source['title'])
                number = parsed_ep
            if not number:
                LOG.warning('reorganize: 无法判断集号，保留原文件 %s/%s',
                            src_dir.name, video.name)
                moved_all = False
                continue
            target = dest_season / build_episode_filename(group['title'], number,
                                                          video.suffix.lower())
            if not dry_run and target.exists():
                LOG.warning('reorganize: 目标已存在，保留原文件 %s/%s（未覆盖）',
                            src_dir.name, video.name)
                moved_all = False
                continue
            LOG.info('reorganize: 合并 %s/%s -> %s/%s', src_dir.parent.name, src_dir.name,
                     dest_dir.parent.name, target.name)
            if dry_run:
                moved_any = True
                summary['merged_files'] += 1
                continue
            try:
                dest_season.mkdir(parents=True, exist_ok=True)
                shutil.move(str(video), str(target))
            except OSError as exc:
                LOG.warning('reorganize: 移动失败 %s: %s', video, exc)
                moved_all = False
                continue
            moved_any = True
            summary['merged_files'] += 1
            old_nfo = video.with_suffix('.nfo')
            new_nfo = target.with_suffix('.nfo')
            try:
                if old_nfo.is_file() and not new_nfo.exists():
                    shutil.move(str(old_nfo), str(new_nfo))
                elif not new_nfo.exists():
                    stub = Album(gid, group['category']['name'], group['title'],
                                 '', 0, [], len(group['episodes']), False, '')
                    write_episode_nfo(new_nfo, stub,
                                      Episode(gid, number, f'S01E{number:02d}', ''))
            except Exception as exc:
                LOG.debug('reorganize: 剧集 nfo 处理失败 %s: %s', new_nfo, exc)
        if not moved_all:
            if moved_any:
                LOG.warning('reorganize: %s 还有未移走的文件，保留目录', src_dir)
            return
        if moved_any:
            summary['merged_dirs'] += 1
        if dry_run:
            summary['removed_dirs'] += 1
            return
        if self._cleanup_legacy_album_dir(src_dir):
            summary['removed_dirs'] += 1
            if raw_id != gid:
                self.state.delete_album(raw_id)
        else:
            LOG.info('reorganize: %s 仍有其他文件，保留目录', src_dir)

    def _rebuild_group_state(self, group: dict, found: list[dict],
                             dest_dir: Path) -> None:
        """按目标目录里的实际文件重建该剧集的 albums/episodes 状态记录。"""
        gid = group['id']
        category = group['category']
        for entry in found:
            rid = entry['raw_id']
            if rid == gid or self.state.album_row(rid) is None:
                continue
            if self.state.album_row(gid) is None and self.state.rekey_album(rid, gid):
                continue
            self.state.delete_album(rid)
        self.state.clear_episodes(gid)
        for video in self._video_files(dest_dir):
            match = self._EPISODE_FILE_RE.search(video.name)
            if not match:
                continue
            try:
                size = video.stat().st_size
            except OSError:
                size = 0
            self.state.mark_episode(gid, int(match.group(1)), str(video), 'done', size)
        row = self.state.album_row(gid)
        episode_count = len(group['episodes'])
        ended = False
        if row is not None:
            episode_count = max(int(row['episode_count'] or 0), episode_count)
            ended = bool(row['ended'])
        self.state.upsert_album(gid, category['name'], group['title'],
                                episode_count, ended, str(dest_dir))
        nfo = dest_dir / 'tvshow.nfo'
        if nfo.is_file():
            update_tvshow_category(nfo, category['name'])
        else:
            stub = Album(gid, category['name'], group['title'], '', 0, [],
                         episode_count, ended, '')
            write_tvshow_nfo(nfo, stub)

    def reorganize(self, *, dry_run: bool = False) -> dict:
        """按当前配置的分类重建媒体库目录结构。

        - 先按配置顺序拉全部分类；任一分类失败就中止，避免半套分类把剧集
          挪到错误的库目录。
        - 扫描媒体根下所有库目录里的 ``[huangguo-*]`` 剧集目录，按 剧集 ID /
          视频 ID / 剧名 匹配到当前分类。
        - 把剧集目录移进配置的 ``library`` 目录；同一部剧的多个旧目录（旧站
          数字 ID 目录、1.3.0 单集目录、新目录）合并为一个，视频按 S01EXX
          改名，状态库按实际文件重建。
        - 匹配不到当前任何分类的目录保持原位不动，只在日志里列出。
        """
        self._groups.clear()
        results, failed = self._scan_all_categories()
        if failed:
            raise RuntimeError('重建分类中止：有分类获取失败，为避免把剧集归错类，'
                               '本次没有移动任何文件。' + '；'.join(
                                   f"{c.get('name')}（{c.get('path')}）: {e}"
                                   for c, e in failed))
        groups_list = self._merge_category_groups(results)
        if self._search_fill_enabled():
            added = self._fill_groups_by_search(groups_list)
            if added:
                LOG.info('reorganize: 搜索补全 %d 集', added)
        self._groups = {g['id']: g for g in groups_list}
        for category in self.config['site']['categories']:
            count = sum(1 for g in groups_list if g.get('category') is category)
            LOG.info('reorganize: 分类 %s（%s）-> %d 部剧',
                     category.get('name'), category.get('path'), count)

        groups = dict(self._groups)
        video_map: dict[str, str] = {}
        title_keys: dict[str, set[str]] = {}
        for gid, group in groups.items():
            for entry in group['episodes']:
                video_map[str(entry['video_id'])] = gid
            for text in [group['title'], *(e.get('series_text') or ''
                                           for e in group['episodes'])]:
                key = title_key(text)
                if key:
                    title_keys.setdefault(key, set()).add(gid)

        dirs = self._iter_album_dirs()
        by_group: dict[str, list[dict]] = {}
        unmatched: list[dict] = []
        for entry in dirs:
            gid = self._match_group_id(entry['title'], entry['raw_id'], groups,
                                       video_map, title_keys)
            if gid is None:
                unmatched.append(entry)
            else:
                by_group.setdefault(gid, []).append(entry)

        summary = {
            'dry_run': dry_run,
            'groups': len(groups),
            'dirs': len(dirs),
            'moved_dirs': 0,
            'merged_dirs': 0,
            'merged_files': 0,
            'removed_dirs': 0,
            'unmatched': [f"{d['library']}/{d['path'].name}" for d in unmatched],
            'categories': {},
        }

        for gid, found in by_group.items():
            group = groups[gid]
            category = group['category']
            lib_name = sanitize_filename(category['library'])
            target_lib = self.root / lib_name
            series_dirs = [d for d in found if d['raw_id'] not in video_map]
            in_target = [d for d in series_dirs if d['path'].parent == target_lib]
            if in_target:
                canonical = in_target[0]
            elif series_dirs:
                canonical = max(series_dirs,
                                key=lambda d: (len(self._video_files(d['path'])),
                                               title_key(d['title']) == title_key(group['title'])))
            else:
                canonical = None

            if canonical is not None:
                dest_dir = target_lib / canonical['path'].name
                if canonical['path'] == dest_dir:
                    sources = [d for d in found if d is not canonical]
                elif dest_dir.exists():
                    # 目标库已有同名目录（异常情况）：已存在的当目标，canonical 也并入
                    LOG.warning('reorganize: 目标目录已存在，改为合并 %s', dest_dir)
                    sources = [d for d in found if d is not canonical] + [canonical]
                else:
                    LOG.info('reorganize: 归类目录 %s/%s -> %s/%s',
                             canonical['library'], canonical['path'].name,
                             lib_name, dest_dir.name)
                    summary['moved_dirs'] += 1
                    if not dry_run:
                        target_lib.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(canonical['path']), str(dest_dir))
                    sources = [d for d in found if d is not canonical]
            else:
                dest_dir = target_lib / f'{sanitize_filename(group["title"])} [huangguo-{gid}]'
                LOG.info('reorganize: 新建剧集目录 %s/%s', lib_name, dest_dir.name)
                if not dry_run:
                    (dest_dir / 'Season 01').mkdir(parents=True, exist_ok=True)
                sources = list(found)

            dest_season = dest_dir / 'Season 01'
            for source in sources:
                if source['path'] == dest_dir:
                    continue
                self._merge_album_dir_into(source, group, dest_dir, dest_season,
                                           video_map, dry_run, summary)
            if not dry_run:
                self._rebuild_group_state(group, found, dest_dir)
            summary['categories'][category['name']] = \
                summary['categories'].get(category['name'], 0) + 1

        if unmatched:
            sample = '、'.join(f"{d['library']}/{d['path'].name}" for d in unmatched[:8])
            LOG.warning('reorganize: %d 个目录不在当前配置的分类里，保持原位: %s%s',
                        len(unmatched), sample, ' …' if len(unmatched) > 8 else '')
        LOG.info('reorganize%s finished: groups=%d dirs=%d moved=%d merged_dirs=%d '
                 'merged_files=%d removed_dirs=%d unmatched=%d per_category=%s',
                 ' (dry-run)' if dry_run else '', summary['groups'], summary['dirs'],
                 summary['moved_dirs'], summary['merged_dirs'], summary['merged_files'],
                 summary['removed_dirs'], len(summary['unmatched']), summary['categories'])
        return summary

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
    parser.add_argument('--reorganize', action='store_true',
                        help='按当前分类重建本地媒体库：旧目录归类、合并重复剧集目录、重建状态')
    parser.add_argument('--dry-run', action='store_true',
                        help='配合 --reorganize 只打印计划，不移动文件也不改状态库')
    parser.add_argument('--scan-existing', action='store_true',
                        help='扫描媒体目录，将已有视频注册到状态库')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--daemon', action='store_true',
                        default=False,
                        help='常驻运行：启动后同步一次，之后每天定时同步，同时开启 WebUI')
    parser.add_argument('--schedule', default=os.environ.get('SCHEDULE', '03:30'),
                        help='--daemon 模式下的每日同步时间 HH:MM')
    parser.add_argument('--port', type=int, default=8099,
                        help='WebUI 端口（默认 8099）')
    args = parser.parse_args()
    # 镜像里 ENV DAEMON=true 是为了「不传参数」时也常驻；但只要命令行给了子命令
    # （--reorganize / --scan-existing / --only-id ...），就必须执行子命令，不能被
    # 环境变量拖进 daemon 模式。1.4.1 修复：此前 docker run 镜像 --reorganize
    # 会被默认值带进 daemon，等于又起一个常驻实例并触发整轮同步。
    action_requested = (
        args.reorganize or args.scan_existing or args.rebuild_covers
        or args.metadata_only or args.only_id is not None
        or args.max_albums is not None or args.max_episodes is not None
    )
    if not args.daemon and not action_requested and \
            os.environ.get('DAEMON', '').lower() in ('1', 'true', 'yes'):
        args.daemon = True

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

    if args.reorganize:
        archiver = Archiver(config)
        try:
            summary = archiver.reorganize(dry_run=args.dry_run)
        finally:
            archiver.close()
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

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
