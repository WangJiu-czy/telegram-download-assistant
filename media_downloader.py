"""Downloads media from telegram."""
import asyncio
import ctypes
import logging
import os
import re
import shutil
import sys
import time
from collections import Counter
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from ctypes import wintypes
from typing import List, Optional, Tuple, Union

import pyrogram
from loguru import logger
from pyrogram.types import Audio, Document, Photo, Video, VideoNote, Voice
from rich.logging import RichHandler

from module.app import Application, ChatDownloadConfig, DownloadStatus, TaskNode
from module.bot import start_download_bot, stop_download_bot
from module.download_stat import DownloadState, get_download_state, update_download_status
from module.download_queue import DownloadQueue
from module.engine_v2 import BLOCK, FLOOD, Engine, SlowTransfer
from module.launcher_bridge import ManualRequest, apply_profile, supervise
from module.link_resolver import LinkResolver
from module.media_routes import party_routes
from module.get_chat_history_v2 import get_chat_history_v2
from module.language import _t
from module.pyrogram_extension import (
    HookClient,
    fetch_message,
    get_extension,
    record_download_status,
    report_bot_download_status,
    set_max_concurrent_transmissions,
    set_meta_data,
    update_cloud_upload_stat,
    upload_telegram_chat,
)
from module.web import init_web
from utils.format import extract_info_from_link, truncate_filename, validate_title
from utils.log import LogFilter
from utils.meta import print_meta
from utils.meta_data import MetaData

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler()],
)

CONFIG_NAME = "config.yaml"
DATA_FILE_NAME = "data.yaml"
APPLICATION_NAME = "media_downloader"
app = Application(CONFIG_NAME, DATA_FILE_NAME, APPLICATION_NAME)

queue = DownloadQueue()
engine = None
RETRY_TIME_OUT = 3
_single_instance_mutex = None


def _acquire_single_instance() -> bool:
    """Prevent simultaneous clients from locking the same Telegram session."""
    global _single_instance_mutex

    if os.name != "nt":
        return True

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_mutex = kernel32.CreateMutexW
    create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    create_mutex.restype = wintypes.HANDLE
    ctypes.set_last_error(0)
    _single_instance_mutex = create_mutex(
        None, True, "Local\\TelegramMediaDownloader_single_instance"
    )
    if not _single_instance_mutex:
        raise ctypes.WinError(ctypes.get_last_error())

    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(_single_instance_mutex)
        _single_instance_mutex = None
        return False

    return True

logging.getLogger("pyrogram.session.session").addFilter(LogFilter())
logging.getLogger("pyrogram.client").addFilter(LogFilter())

logging.getLogger("pyrogram").setLevel(logging.WARNING)


def _check_download_finish(media_size: int, download_path: str, ui_file_name: str):
    """Check download task if finish

    Parameters
    ----------
    media_size: int
        The size of the downloaded resource
    download_path: str
        Resource download hold path
    ui_file_name: str
        Really show file name

    """
    download_size = os.path.getsize(download_path)
    if media_size == download_size:
        logger.success(f"{_t('Successfully downloaded')} - {ui_file_name}")
    else:
        logger.warning(
            f"{_t('Media downloaded with wrong size')}: "
            f"{download_size}, {_t('actual')}: "
            f"{media_size}, {_t('file name')}: {ui_file_name}"
        )
        os.remove(download_path)
        raise OSError(f"Incomplete download: received {download_size}/{media_size} bytes")


def _move_to_download_path(temp_download_path: str, download_path: str):
    """Move file to download path

    Parameters
    ----------
    temp_download_path: str
        Temporary download path

    download_path: str
        Download path

    """

    directory, _ = os.path.split(download_path)
    os.makedirs(directory, exist_ok=True)
    shutil.move(temp_download_path, download_path)


def _check_timeout(retry: int, _: int):
    """Check if message download timeout, then add message id into failed_ids

    Parameters
    ----------
    retry: int
        Retry download message times

    message_id: int
        Try to download message 's id

    """
    if retry == 2:
        return True
    return False


def _can_download(_type: str, file_formats: dict, file_format: Optional[str]) -> bool:
    """
    Check if the given file format can be downloaded.

    Parameters
    ----------
    _type: str
        Type of media object.
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types
    file_format: str
        Format of the current file to be downloaded.

    Returns
    -------
    bool
        True if the file format can be downloaded else False.
    """
    if _type in ["audio", "document", "video"]:
        allowed_formats: list = file_formats[_type]
        if not file_format in allowed_formats and allowed_formats[0] != "all":
            return False
    return True


def _is_exist(file_path: str) -> bool:
    """
    Check if a file exists and it is not a directory.

    Parameters
    ----------
    file_path: str
        Absolute path of the file to be checked.

    Returns
    -------
    bool
        True if the file exists else False.
    """
    return not os.path.isdir(file_path) and os.path.exists(file_path)


# pylint: disable = R0912


async def _get_media_meta(
    chat_id: Union[int, str],
    message: pyrogram.types.Message,
    media_obj: Union[Audio, Document, Photo, Video, VideoNote, Voice],
    _type: str,
) -> Tuple[str, str, Optional[str]]:
    """Extract file name and file id from media object.

    Parameters
    ----------
    media_obj: Union[Audio, Document, Photo, Video, VideoNote, Voice]
        Media object to be extracted.
    _type: str
        Type of media object.

    Returns
    -------
    Tuple[str, str, Optional[str]]
        file_name, file_format
    """
    if _type in ["audio", "document", "video"]:
        # pylint: disable = C0301
        file_format: Optional[str] = media_obj.mime_type.split("/")[-1]  # type: ignore
    else:
        file_format = None

    file_name = None
    temp_file_name = None
    dirname = validate_title(f"{chat_id}")
    if message.chat and message.chat.title:
        dirname = validate_title(f"{message.chat.title}")

    if message.date:
        datetime_dir_name = message.date.strftime(app.date_format)
    else:
        datetime_dir_name = "0"

    if _type in ["voice", "video_note"]:
        # pylint: disable = C0209
        file_format = media_obj.mime_type.split("/")[-1]  # type: ignore
        file_save_path = app.get_file_save_path(_type, dirname, datetime_dir_name)
        file_name = "{} - {}_{}.{}".format(
            message.id,
            _type,
            media_obj.date.isoformat(),  # type: ignore
            file_format,
        )
        file_name = validate_title(file_name)
        temp_file_name = os.path.join(app.temp_save_path, dirname, file_name)

        file_name = os.path.join(file_save_path, file_name)
    else:
        file_name = getattr(media_obj, "file_name", None)
        caption = getattr(message, "caption", None)

        file_name_suffix = ".unknown"
        if not file_name:
            file_name_suffix = get_extension(
                media_obj.file_id, getattr(media_obj, "mime_type", "")
            )
        else:
            # file_name = file_name.split(".")[0]
            _, file_name_without_suffix = os.path.split(os.path.normpath(file_name))
            file_name, file_name_suffix = os.path.splitext(file_name_without_suffix)
            if not file_name_suffix:
                file_name_suffix = get_extension(
                    media_obj.file_id, getattr(media_obj, "mime_type", "")
                )

        if caption:
            caption = validate_title(caption)
            app.set_caption_name(chat_id, message.media_group_id, caption)
            app.set_caption_entities(
                chat_id, message.media_group_id, message.caption_entities
            )
        else:
            caption = app.get_caption_name(chat_id, message.media_group_id)

        if not file_name and message.photo:
            file_name = f"{message.photo.file_unique_id}"

        gen_file_name = (
            app.get_file_name(message.id, file_name, caption) + file_name_suffix
        )

        file_save_path = app.get_file_save_path(_type, dirname, datetime_dir_name)

        temp_file_name = os.path.join(app.temp_save_path, dirname, gen_file_name)

        file_name = os.path.join(file_save_path, gen_file_name)
    return truncate_filename(file_name), truncate_filename(temp_file_name), file_format


async def add_download_task(
    message: pyrogram.types.Message,
    node: TaskNode,
):
    """Add Download task"""
    if message.empty:
        return False
    node.download_status[message.id] = DownloadStatus.Downloading
    if not node.bot and node.chat_id in ("me", "self") and next(saved_posts(message), None):
        if not await queue.put_link((message, node)):
            return False
        logger.info("收藏 {} 已进入链接下载队列", message.id)
    else:
        await queue.put((message, node))
    node.total_task += 1
    return True


async def add_backfill_task(message, source_node, delay=0):
    """Keep failed configured downloads separate from normal task counters."""
    if message.empty or source_node.bot:
        return False
    node = TaskNode(
        chat_id=source_node.chat_id,
        upload_telegram_chat_id=source_node.upload_telegram_chat_id,
        has_protected_content=source_node.has_protected_content,
        topic_id=source_node.topic_id,
    )
    node.client = source_node.client
    node.upload_user = source_node.upload_user
    node.is_backfill = True
    node.is_running = True
    node.total_task = 1
    node.download_status[message.id] = DownloadStatus.Downloading
    if engine is not None:
        delay = engine.retry_delay(node.chat_id, message.id, delay)
    if await queue.put_backfill((message, node), delay=delay):
        logger.info("消息 {} 已加入独立补下载队列，主队列优先，最早 {} 秒后补下",
                    message.id, delay)
        return True
    return False


async def save_msg_to_file(
    app, chat_id: Union[int, str], message: pyrogram.types.Message
):
    """Write message text into file"""
    dirname = validate_title(
        message.chat.title if message.chat and message.chat.title else str(chat_id)
    )
    datetime_dir_name = message.date.strftime(app.date_format) if message.date else "0"

    file_save_path = app.get_file_save_path("msg", dirname, datetime_dir_name)
    file_name = os.path.join(
        app.temp_save_path,
        file_save_path,
        f"{app.get_file_name(message.id, None, None)}.txt",
    )

    os.makedirs(os.path.dirname(file_name), exist_ok=True)

    if _is_exist(file_name):
        return DownloadStatus.SkipDownload, None

    with open(file_name, "w", encoding="utf-8") as f:
        f.write(message.text or "")

    return DownloadStatus.SuccessDownload, file_name


_POST_LINK = re.compile(
    r"(?<![\w./@-])(?:(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/"
    r"(?:c/[1-9]\d*|(?:s/)?[a-z][\w]*)/(?:[1-9]\d*/)?[1-9]\d*/?(?![\w/])"
    r"(?:\?[^\s，。；、<>]*)?|tg://(?:resolve|privatepost)\?[^\s，。；、<>]+)",
    re.I | re.ASCII,
)


def saved_posts(message):
    """Read only Telegram post URLs. Hidden anchors expose their URL via entities."""
    sources = [getattr(message, attr, None) for attr in ("text", "caption")]
    for attr in ("entities", "caption_entities"):
        sources.extend(getattr(e, "url", None) for e in getattr(message, attr, None) or [])
    seen = set()
    for source in sources:
        if not isinstance(source, str):
            continue
        for match in _POST_LINK.finditer(source):
            url = match.group().rstrip(".,;)]）】")
            link = urlsplit(url if "://" in url else "https://" + url)
            params = parse_qs(link.query, keep_blank_values=True)
            if "comment" in params:
                continue
            if link.scheme == "tg":
                private = link.hostname == "privatepost"
                peer = params.get("channel" if private else "domain", [""])[0]
                post = params.get("post", [""])[0]
                if not re.fullmatch(r"[1-9][0-9]{0,9}", post):
                    continue
                if private:
                    if not re.fullmatch(r"[1-9][0-9]{0,13}", peer):
                        continue
                    peer = int("-100" + peer)
                post = int(post)
            else:
                path = link.path.lower().lstrip("/").removeprefix("s/")
                if len(path) > 96:
                    continue
                info = extract_info_from_link("https://t.me/" + path)
                peer, post = info.group_id, info.post_id
            if isinstance(peer, str):
                peer = peer.lower()
                if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", peer):
                    continue
                if peer in ("me", "self", "share", "joinchat", "addstickers", "proxy", "iv"):
                    continue
            if not post or post > 2147483647 or not peer:
                continue
            key = peer, post, "single" in params
            if key not in seen:
                seen.add(key)
                yield key


async def download_manual(client, request):
    """Validate the entire batch before issuing any Telegram request."""
    links = request.text.split()
    request.text = ""
    if not links or len(links) > 50:
        request.status = "请粘贴 1 至 50 条消息链接，每行一条"
        return
    posts = []
    for index, link in enumerate(links, 1):
        post = next(saved_posts(SimpleNamespace(text=link)), None)
        if not _POST_LINK.fullmatch(link) or not post:
            request.status = f"第 {index} 条无效，请复制具体消息链接，邀请或评论链接不支持"
            return
        posts.append(post)
    await download_saved_posts(client, posts, None, manual=request)


async def download_saved_posts(client, posts, saved_id, manual=None):
    seen = set()
    source = "手动下载" if manual else f"收藏 {saved_id}"
    counts = Counter()
    result = DownloadStatus.SkipDownload
    unique = list(dict.fromkeys(posts))
    resolver = LinkResolver(client, unique)
    covered = set()
    for index, (peer, post, single) in enumerate(unique, 1):
        # Already processed via an earlier album, even if its metadata has
        # expired. A ?single result alone must never cover the whole album.
        if (peer, post) in covered:
            continue
        progress = f"{index}/{len(unique)}"
        if manual:
            if (index > 1 and not queue.links.empty()
                    and get_download_state() is not DownloadState.StopDownload):
                # A long manual batch must not monopolise the link worker.
                # Yield one turn at an input boundary, never mid-transfer.
                resolver.invalidate()
                manual.status = f"消息 {progress}  ·  正在处理排队的收藏"
                await _serve_saved_turn(client)
            while get_download_state() is DownloadState.StopDownload:
                resolver.invalidate()
                await asyncio.sleep(0.5)
            manual.status = f"正在解析第 {progress} 条消息…"
        try:
            target = await resolver.get(index - 1)
            if not target or target.empty:
                logger.warning("{} 的目标消息 {} 已删除或不可见", source, post)
                counts["已删除或不可见"] += 1
                continue
            logger.info("{} 已解析目标消息 {}，频道保护 {}，消息保护 {}，仅本地保存",
                        source, post, getattr(target.chat, "has_protected_content", None),
                        getattr(target, "has_protected_content", None))
            items = [target]
            resolved = True
            album = False
            if target.media_group_id and not single:
                try:
                    items = await client.get_media_group(target.chat.id, post)
                    if not any(item.id == post and item.chat.id == target.chat.id
                               and item.media_group_id == target.media_group_id for item in items):
                        raise ValueError("Album no longer contains the requested message")
                    album = True
                except ValueError:
                    logger.warning("{} 无法展开相册，先保存当前消息", source)
                    counts["相册未展开"] += 1
                    items = [target]
                    resolved = False
            for position, item in enumerate(items, 1):
                key = (item.chat.id, item.id)
                if key in seen:
                    continue
                seen.add(key)
                if not any(getattr(item, kind, None) for kind in app.media_types):
                    logger.info("{} 的目标消息 {} 无匹配媒体", source, item.id)
                    counts["无匹配媒体"] += 1
                    continue
                node = TaskNode(item.chat.id, has_protected_content=bool(
                    getattr(item, "has_protected_content", False)
                    or getattr(item.chat, "has_protected_content", False)))
                if manual:
                    manual.status = f"消息 {progress}  ·  文件 {position}/{len(items)}"
                    node.manual_request = manual
                # Only the first item is consumed directly after resolution.
                # Later album members and retries always refresh references.
                status, _ = await download_media(
                    client, item, app.media_types, app.file_formats, node,
                    resolved=resolved and position == 1)
                if manual:
                    if status is DownloadStatus.SuccessDownload:
                        app.total_download_task += 1
                        counts["已下载"] += 1
                    elif status is DownloadStatus.SkipDownload:
                        counts["已存在或过滤"] += 1
                    elif status is DownloadStatus.Downloading:
                        counts["已在下载"] += 1
                    else:
                        counts["下载失败"] += 1
                if status in (DownloadStatus.FailedDownload, DownloadStatus.Downloading):
                    result = DownloadStatus.FailedDownload
                elif result is DownloadStatus.SkipDownload:
                    result = status
            if album:
                covered.update((peer, item.id) for item in items)
        except FLOOD as error:
            if manual:
                manual.status = f"Telegram 限速，请在 {error.value} 秒后重新提交，已下载 {counts['已下载']} 个"
                return DownloadStatus.FailedDownload
            logger.warning("收藏 {} 解析受限，等待 {} 秒后补下", saved_id, error.value)
            await asyncio.sleep(error.value)
            return DownloadStatus.FailedDownload
        except (pyrogram.errors.ChannelPrivate, pyrogram.errors.PeerIdInvalid,
                pyrogram.errors.UsernameNotOccupied, pyrogram.errors.UsernameInvalid,
                pyrogram.errors.MessageIdInvalid) as error:
            logger.warning("{} 的链接无法访问，跳过：{}", source, error)
            counts["无权访问或链接失效"] += 1
        except Exception as error:
            logger.warning("{} 解析或下载失败：{}", source, error)
            counts["解析或下载失败"] += 1
            result = DownloadStatus.FailedDownload
    if manual:
        manual.status = "  ·  ".join(f"{key} {n}" for key, n in counts.items()) or "无匹配媒体"
        logger.info("手动下载结束，{}", manual.status)
    return result


async def download_task(
    client: pyrogram.Client, message: pyrogram.types.Message, node: TaskNode
):
    """Download and Forward media"""

    linked = DownloadStatus.SkipDownload
    if not node.bot and node.chat_id in ("me", "self"):
        posts = list(saved_posts(message))
        if posts:
            linked = await download_saved_posts(client, posts, message.id)
            if not any(getattr(message, kind, None) for kind in app.media_types):
                app.set_download_id(node, message.id, linked)
                node.download_status[message.id] = linked
                return

    download_status, file_name = await download_media(
        client, message, app.media_types, app.file_formats, node
    )

    if app.enable_download_txt and message.text and not message.media:
        download_status, file_name = await save_msg_to_file(app, node.chat_id, message)

    combined = download_status
    if linked is DownloadStatus.FailedDownload or download_status is DownloadStatus.SkipDownload:
        combined = linked
    if not node.bot:
        app.set_download_id(node, message.id, combined)

    node.download_status[message.id] = combined

    file_size = os.path.getsize(file_name) if file_name else 0

    await upload_telegram_chat(
        client,
        node.upload_user if node.upload_user else client,
        app,
        node,
        message,
        download_status,
        file_name,
    )

    # rclone upload
    if (
        not node.upload_telegram_chat_id
        and download_status is DownloadStatus.SuccessDownload
    ):
        ui_file_name = file_name
        if app.hide_file_name:
            ui_file_name = f"****{os.path.splitext(file_name)[-1]}"
        if await app.upload_file(
            file_name, update_cloud_upload_stat, (node, message.id, ui_file_name)
        ):
            node.upload_success_count += 1

    await report_bot_download_status(
        node.bot,
        node,
        download_status,
        file_size,
    )


# pylint: disable = R0915,R0914


@record_download_status
async def download_media(
    client: pyrogram.client.Client,
    message: pyrogram.types.Message,
    media_types: List[str],
    file_formats: dict,
    node: TaskNode,
    *,
    resolved: bool = False,
):
    """
    Download media from Telegram.

    Each file gets at most 3 attempts, with a 3-second retry delay.
    Refresh the source message before retrying to renew its file reference.

    Parameters
    ----------
    client: pyrogram.client.Client
        Client to interact with Telegram APIs.
    message: pyrogram.types.Message
        Message object retrieved from telegram.
    media_types: list
        List of strings of media types to be downloaded.
        Ex : `["audio", "photo"]`
        Supported formats:
            * audio
            * document
            * photo
            * video
            * voice
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types.

    Returns
    -------
    int
        Current message id.
    """

    # pylint: disable = R0912

    file_name: str = ""
    ui_file_name: str = ""
    task_start_time: float = time.time()
    media_size = 0
    _media = None
    manual = getattr(node, "manual_request", None)
    if not resolved:
        message = await fetch_message(client, message)
    try:
        for _type in media_types:
            _media = getattr(message, _type, None)
            if _media is None:
                continue
            file_name, temp_file_name, file_format = await _get_media_meta(
                node.chat_id, message, _media, _type
            )
            media_size = getattr(_media, "file_size", 0)

            ui_file_name = file_name
            if app.hide_file_name:
                ui_file_name = f"****{os.path.splitext(file_name)[-1]}"

            if _can_download(_type, file_formats, file_format):
                if _is_exist(file_name):
                    file_size = os.path.getsize(file_name)
                    # A permanent local conflict must not start an endless
                    # automatic backfill. Keep its existing skip policy.
                    if manual and file_size and media_size and file_size != media_size:
                        logger.error("消息 {} 的本地文件长度不符，保留原文件并报告失败", message.id)
                        return DownloadStatus.FailedDownload, None
                    if file_size or file_size == media_size:
                        logger.info(
                            f"id={message.id} {ui_file_name} "
                            f"{_t('already download,download skipped')}.\n"
                        )

                        return DownloadStatus.SkipDownload, None
            else:
                return DownloadStatus.SkipDownload, None

            break
    except Exception as e:
        logger.error(
            f"Message[{message.id}]: "
            f"{_t('could not be downloaded due to following exception')}:\n[{e}].",
            exc_info=True,
        )
        return DownloadStatus.FailedDownload, None
    if _media is None:
        return DownloadStatus.SkipDownload, None

    message_id = message.id

    logger.info("开始下载消息 {}，大小 {:.1f} MB", message_id, media_size / 1024 / 1024)

    use_v2 = engine is not None and isinstance(client, HookClient) and media_size > 0
    progress_args = (message_id, ui_file_name, task_start_time, node, client)

    first_update = True
    label = manual.status if manual else ""

    async def progress(current, total):
        nonlocal first_update
        if manual and total:
            manual.status = (f"{label}  ·  {current / BLOCK:.1f} / {total / BLOCK:.1f} MiB"
                             f"  ·  {current / total:.1%}")
        await update_download_status(current, total, *progress_args, baseline=first_update)
        first_update = False

    for retry in range(3):
        try:
            if retry:
                # Pyrogram can swallow FILE_REFERENCE_EXPIRED and return an
                # empty/partial file or None. Refresh for every retry, including
                # those reported as transfer errors by the size check below.
                message = await fetch_message(client, message)
            if use_v2:
                fresh = getattr(message, _type, None)
                if (not fresh or fresh.file_unique_id != _media.file_unique_id
                        or fresh.file_size != media_size):
                    logger.warning("消息 {} 的媒体已更换，重新入队", message_id)
                    break
                first_update = True
                await engine.download(client, fresh, file_name, message_id, progress)
                logger.success(f"{_t('Successfully downloaded')} - {ui_file_name}")
                return DownloadStatus.SuccessDownload, file_name

            temp_download_path = await client.download_media(
                message, file_name=temp_file_name, progress=update_download_status,
                progress_args=progress_args,
            )

            if temp_download_path and isinstance(temp_download_path, str):
                _check_download_finish(media_size, temp_download_path, ui_file_name)
                await asyncio.sleep(0.5)
                _move_to_download_path(temp_download_path, file_name)
                # TODO: if not exist file size or media
                return DownloadStatus.SuccessDownload, file_name
            raise OSError("Media transfer returned no downloaded file")
        except pyrogram.errors.exceptions.bad_request_400.BadRequest:
            logger.warning(
                f"Message[{message.id}]: {_t('file reference expired, refetching')}..."
            )
            await asyncio.sleep(RETRY_TIME_OUT)
            if _check_timeout(retry, message.id):
                # pylint: disable = C0301
                logger.error(
                    f"Message[{message.id}]: "
                    f"{_t('file reference expired for 3 retries, download skipped.')}"
                )
        except SlowTransfer as error:
            if manual and retry < 2:
                logger.warning("手动下载传输过慢，将从已验证的分片继续，{}", error)
                manual.status = f"{label}  ·  连接超时，正在断点续传（{retry + 1}/2）"
                await asyncio.sleep(RETRY_TIME_OUT)
                continue
            logger.warning("V2 消息 {} 暂停并保留分片，等待补下 {}", message_id, error)
            break
        except pyrogram.StopTransmission:
            break
        except FLOOD as wait_err:
            await asyncio.sleep(wait_err.value)
            logger.warning("Message[{}]: FlowWait {}", message.id, wait_err.value)
            _check_timeout(retry, message.id)
        except (TypeError, OSError, asyncio.TimeoutError):
            # pylint: disable = C0301
            logger.warning(
                f"{_t('Timeout Error occurred when downloading Message')}[{message.id}], "
                f"{_t('retrying after')} {RETRY_TIME_OUT} {_t('seconds')}"
            )
            await asyncio.sleep(RETRY_TIME_OUT)
            if _check_timeout(retry, message.id):
                logger.error(
                    f"Message[{message.id}]: {_t('Timing out after 3 reties, download skipped.')}"
                )
        except Exception as e:
            # pylint: disable = C0301
            logger.error(
                f"Message[{message.id}]: "
                f"{_t('could not be downloaded due to following exception')}:\n[{e}].",
                exc_info=True,
            )
            break

    return DownloadStatus.FailedDownload, None


def _load_config():
    """Load config"""
    app.load_config()


def _check_config() -> bool:
    """Check config"""
    print_meta(logger)
    try:
        _load_config()
        if app.config.get("watch_new_messages"):
            for chat_config in app.chat_download_config.values():
                chat_config.last_read_message_id = max(
                    0, chat_config.last_read_message_id - 1
                )
        logger.add(
            os.path.join(app.log_file_path, "tdl.log"),
            rotation="10 MB",
            retention="10 days",
            level=app.log_level,
        )
    except Exception as e:
        logger.exception(f"load config error: {e}")
        return False

    return True


async def worker(client: pyrogram.client.Client, links_only=False):
    """Prefer normal jobs, then use spare capacity for backfill."""
    while app.is_running:
        if links_only:
            item, is_backfill = await queue.links.get(), False
            if isinstance(item, ManualRequest):
                try:
                    await download_manual(client, item)
                except Exception:
                    logger.exception("手动下载任务异常")
                    item.status = "手动下载失败，请查看运行日志"
                finally:
                    item.done = True
                    queue.links.task_done()
                continue
        else:
            item, is_backfill = await queue.get()
        await _run_queued_item(client, item, links_only, is_backfill)


async def _serve_saved_turn(client):
    """Use the same worker and completion path, without extra file slots."""
    item = queue.links.get_nowait()
    if isinstance(item, ManualRequest):
        # The launcher normally accepts only one outstanding manual request.
        queue.links.put_nowait(item)
        queue.links.task_done()
        return
    await _run_queued_item(client, item, links_only=True, is_backfill=False)


async def _run_queued_item(client, item, links_only, is_backfill):
    message, node = item
    try:
        if node.is_stop_transmission:
            return
        if is_backfill:
            logger.info("补下载队列开始处理消息 {}", message.id)
        if node.client:
            await download_task(node.client, message, node)
        else:
            await download_task(client, message, node)
    except Exception as e:
        logger.exception(f"{e}")
        if node.download_status.get(message.id) is DownloadStatus.Downloading:
            app.set_download_id(node, message.id, DownloadStatus.FailedDownload)
            node.download_status[message.id] = DownloadStatus.FailedDownload
    finally:
        if links_only:
            queue.link_done(item)
        else:
            queue.task_done(item, is_backfill)
        if not node.bot and node.chat_id in app.chat_download_config:
            if node.download_status.get(message.id) is DownloadStatus.FailedDownload:
                await add_backfill_task(
                    message, node,
                    delay=max(0, int(app.config.get("backfill_retry_delay_seconds", 60))),
                )
            elif engine is not None and is_backfill:
                engine.clear_retry(node.chat_id, message.id)
            # Save pending IDs promptly, including interrupted transfers.
            try:
                app.update_config()
            except OSError as error:
                logger.warning("保存下载/补下队列失败，保留内存任务等待下次保存：{}", error)


async def download_chat_task(
    client: pyrogram.Client,
    chat_download_config: ChatDownloadConfig,
    node: TaskNode,
    new_only: bool = False,
):
    """Prevent backfill starting while main history is still being scanned."""
    queue.begin_scan()
    try:
        return await _download_chat_task(client, chat_download_config, node, new_only)
    finally:
        queue.end_scan()


async def _download_chat_task(client, chat_download_config, node, new_only=False):
    """Download all task"""
    if new_only:
        async def get_new_messages():
            messages = []
            cursor = max(chat_download_config.last_read_message_id, getattr(node, "scan_cursor", 0))
            async for message in client.get_chat_history(node.chat_id, limit=0):
                if message.id <= cursor:
                    break
                messages.append(message)
            for message in reversed(messages):
                yield message

        messages_iter = get_new_messages()
    else:
        messages_iter = get_chat_history_v2(
            client,
            node.chat_id,
            limit=node.limit,
            max_id=node.end_offset_id,
            offset_id=chat_download_config.last_read_message_id,
            reverse=True,
        )

    chat_download_config.node = node

    missing = [
        mid for mid in chat_download_config.ids_to_retry
        if not queue.contains_backfill(node.chat_id, mid)
        and not queue.contains_link(node.chat_id, mid)
        and node.download_status.get(mid) is not DownloadStatus.Downloading
    ]
    for offset in range(0, len(missing), 200):
        skipped_messages: list = await client.get_messages(  # type: ignore
            chat_id=node.chat_id, message_ids=missing[offset:offset + 200], replies=0
        )

        for message in skipped_messages:
            if message.id in chat_download_config.ids_to_retry:
                # A checkpoint includes in-flight links even when they did not fail.
                if (new_only and node.chat_id in ("me", "self")
                        and message.id > chat_download_config.last_read_message_id
                        and next(saved_posts(message), None)
                        and (not engine or not engine.retry_delay(node.chat_id, message.id))):
                    await add_download_task(message, node)
                else:
                    await add_backfill_task(message, node)

    async for message in messages_iter:  # type: ignore
        if new_only:
            node.scan_cursor = message.id
        meta_data = MetaData()

        caption = message.caption
        if caption:
            caption = validate_title(caption)
            app.set_caption_name(node.chat_id, message.media_group_id, caption)
            app.set_caption_entities(
                node.chat_id, message.media_group_id, message.caption_entities
            )
        else:
            caption = app.get_caption_name(node.chat_id, message.media_group_id)
        set_meta_data(meta_data, message, caption)

        if app.need_skip_message(chat_download_config, message.id):
            continue

        if app.exec_filter(chat_download_config, meta_data):
            await add_download_task(message, node)
        else:
            node.download_status[message.id] = DownloadStatus.SkipDownload
            if message.media_group_id:
                await upload_telegram_chat(
                    client,
                    node.upload_user,
                    app,
                    node,
                    message,
                    DownloadStatus.SkipDownload,
                )

    chat_download_config.need_check = True
    chat_download_config.total_task = node.total_task
    node.is_running = True


async def download_all_chat(client: pyrogram.Client):
    """Download All chat"""
    for key, value in app.chat_download_config.items():
        value.node = TaskNode(chat_id=key)
        try:
            await download_chat_task(
                client,
                value,
                value.node,
                new_only=app.config.get("watch_new_messages", False),
            )
        except Exception as e:
            logger.warning(f"Download {key} error: {e}")
        finally:
            value.need_check = True


async def run_until_all_task_finish(client: pyrogram.Client):
    """Wait for one-time jobs or poll configured chats for new messages."""
    watch_new_messages = app.config.get("watch_new_messages", False)
    watch_interval = max(5, int(app.config.get("watch_interval_seconds", 15)))
    base_filters = {
        item["chat_id"]: item.get("download_filter")
        for item in app.config.get("chat", [])
        if "chat_id" in item
    }

    while True:
        finish: bool = True
        for _, value in app.chat_download_config.items():
            if not value.need_check or value.total_task != value.finish_task:
                finish = False

        if app.restart_program:
            break

        if not finish and watch_new_messages:
            # Keep polling Saved Messages while an earlier album/file is still running.
            await asyncio.sleep(watch_interval)
            for key, value in app.chat_download_config.items():
                if key not in ("me", "self") or not value.need_check or value.total_task == value.finish_task:
                    continue
                try:
                    await download_chat_task(client, value, value.node, new_only=True)
                except FLOOD as exc:
                    await asyncio.sleep(exc.value)
                except OSError as exc:
                    logger.warning("收藏轮询连接异常，将重试 {}", exc)
                finally:
                    value.total_task = value.node.total_task
            continue

        if finish and watch_new_messages:
            await asyncio.sleep(watch_interval)
            for key, value in app.chat_download_config.items():
                pending_ids = set(value.ids_to_retry)
                for message_id, status in value.node.download_status.items():
                    if status in (
                        DownloadStatus.SuccessDownload,
                        DownloadStatus.SkipDownload,
                    ):
                        pending_ids.discard(message_id)
                    else:
                        pending_ids.add(message_id)
                value.ids_to_retry = list(pending_ids)
                value.ids_to_retry_dict = {
                    message_id: True for message_id in value.ids_to_retry
                }
                value.need_check = False
                value.total_task = 0
                value.finish_task = 0

                cursor_filter = f"message_id > {value.last_read_message_id}"
                base_filter = base_filters.get(key)
                value.download_filter = (
                    f"({base_filter}) and ({cursor_filter})"
                    if base_filter
                    else cursor_filter
                )
                node = TaskNode(chat_id=key)
                try:
                    await download_chat_task(
                        client, value, node, new_only=True
                    )
                except OSError as error:
                    # A dropped Telegram socket should not terminate the long-
                    # running watcher. Keep any queued work and retry on the
                    # next polling interval from the last completed message.
                    logger.warning(
                        "Telegram connection interrupted while checking {}: {}. "
                        "Retrying after {} seconds.",
                        key,
                        error,
                        watch_interval,
                    )
                    value.node = node
                    value.total_task = node.total_task
                    value.need_check = True
            # Checkpoint the cursor and retry queue after each completed watch
            # cycle so restarts do not rescan media that was already handled.
            app.update_config()
            continue

        # With no configured chats, keep the web monitor alive instead of
        # treating the empty task list as a completed one-time download.
        if (not app.bot_token and finish and app.chat_download_config
                and not queue.has_backfill) or app.restart_program:
            break

        await asyncio.sleep(1)


def _exec_loop(client: pyrogram.Client):
    """Exec loop"""

    watcher = run_until_all_task_finish(client)
    if os.name == "nt":
        watcher = supervise(app, queue, engine, watcher)
    app.loop.run_until_complete(watcher)


async def start_server(client: pyrogram.Client):
    """
    Start the server using the provided client.
    """
    await client.start()


async def stop_server(client: pyrogram.Client):
    """
    Stop the server using the provided client.
    """
    await client.stop()


def run_desktop(login_only):
    """Authenticate before starting the web server, bot or download queues."""
    from module import desktop_login as login

    try:
        if login_only:
            _load_config()
        elif not _check_config():
            return login.CONFIG_ERROR
        if not str(app.api_id).isdigit() or not app.api_hash:
            return login.CONFIG_ERROR
    except Exception:
        return login.CONFIG_ERROR
    try:
        client = app.loop.run_until_complete(login.desktop_session(app, login_only))
    except login.LoginCancelled:
        return login.CANCELLED
    except Exception as error:
        # Avoid exception tracebacks with locals from account verification.
        logger.warning("Telegram 登录未完成 ({})", type(error).__name__)
        if isinstance(error, (OSError, asyncio.TimeoutError)):
            return login.NETWORK_ERROR
        if isinstance(error, pyrogram.errors.ApiIdInvalid):
            return login.CONFIG_ERROR
        return login.LOGIN_ERROR
    if not login_only:
        main(client)
    return 0


def main(connected_client=None):
    """Main function of the downloader."""
    global engine
    tasks = []
    engine = None
    queue.backfill_limit = 1
    if app.config.get("download_engine") == "v2":
        lanes, limit = apply_profile(app)
        queue.backfill_limit = app.max_download_task
        engine = Engine(os.path.join(app.temp_save_path, "v2"),
                        lanes=lanes,
                        threshold=app.config.get("v2_parallel_mib", 32) * BLOCK,
                        limit=limit)
        logger.info("下载引擎 V2 已启用，文件并发 {}，单文件最多 {} 路", app.max_download_task, engine.lanes)
    client = connected_client or HookClient(
        "media_downloader",
        api_id=app.api_id,
        api_hash=app.api_hash,
        proxy=app.proxy,
        workdir=app.session_file_path,
        start_timeout=app.start_timeout,
        no_updates=True,
    )
    routes = party_routes(app, engine)
    if routes is not None:
        client.connection_factory.routes = routes
    try:
        app.pre_run()
        init_web(app)

        set_max_concurrent_transmissions(client, app.max_concurrent_transmissions)

        if connected_client is None:
            app.loop.run_until_complete(start_server(client))
        logger.success(_t("Successfully started (Press Ctrl+C to stop)"))

        tasks.append(app.loop.create_task(download_all_chat(client)))
        tasks.append(app.loop.create_task(worker(client, links_only=True)))
        for _ in range(app.max_download_task):
            task = app.loop.create_task(worker(client))
            tasks.append(task)

        if app.bot_token:
            app.loop.run_until_complete(
                start_download_bot(app, client, add_download_task, download_chat_task)
            )
        _exec_loop(client)
    except KeyboardInterrupt:
        logger.info(_t("KeyboardInterrupt"))
    except Exception as e:
        logger.exception("{}", e)
    finally:
        app.is_running = False
        for task in tasks:
            task.cancel()
        if tasks:
            app.loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        if app.bot_token:
            app.loop.run_until_complete(stop_download_bot())
        try:
            app.loop.run_until_complete(stop_server(client))
        except ConnectionError as error:
            logger.debug("Telegram client was already terminated: {}", error)
        if routes is not None and routes.dirty:
            routes.save()
        logger.info(_t("Stopped!"))
        # check_for_updates(app.proxy)
        logger.info(f"{_t('update config')}......")
        app.update_config()
        logger.success(
            f"{_t('Updated last read message_id to config file')},"
            f"{_t('total download')} {app.total_download_task}, "
            f"{_t('total upload file')} "
            f"{app.cloud_drive_config.total_upload_success_file_count}"
        )


if __name__ == "__main__":
    if not _acquire_single_instance():
        logger.warning("下载器已经在运行，请使用现有窗口。")
        raise SystemExit(10)
    elif sys.argv[1:] == ["--watch"]:
        from module.watch_settings import run_settings
        raise SystemExit(run_settings(app))
    elif sys.argv[1:] in (["--login"], ["--desktop"]):
        raise SystemExit(run_desktop(sys.argv[1] == "--login"))
    elif _check_config():
        main()
