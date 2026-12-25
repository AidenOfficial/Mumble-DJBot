# coding=utf-8
import audioop
import math
import struct
import subprocess as sp
import threading
import time

import variables as var
from constants import tr_cli as tr
from media import lyrics, sponsorblock
from media.cache import ItemNotCachedError
from media.item import ValidationFailedError, PreparationFailedError


class PlayerMixin:
    """Playback half of MumbleBot: ffmpeg decoding, the send loop,
    download orchestration, volume/ducking and transport control."""

    # Hard cap on concurrent downloads started by the prefetcher, so a long
    # queue cannot saturate bandwidth or disk.
    PREFETCH_MAX_CONCURRENT = 2

    # Consecutive dead reconnect attempts before a live stream is given up on.
    LIVESTREAM_MAX_RETRIES = 3

    def _livestream_retry(self, ffmpeg_rc):
        """Live streams drop for reasons that have nothing to do with the
        broadcast being over (expired segment URLs, network hiccups). Return
        True to relaunch the current livestream item - uri() resolves a fresh
        stream URL - instead of letting the loop discard it as a dead track."""
        if var.playlist.current_index == -1:
            return False
        current = var.playlist.current_item()
        if not current:
            return False
        try:
            item = current.item()
        except Exception:
            return False
        if getattr(item, 'type', '') != 'livestream':
            return False

        channels = 2 if self.stereo else 1
        played_secs = self.read_pcm_size / 2.0 / 48000 / channels
        if ffmpeg_rc == 0 and played_secs >= 10:
            return False  # the broadcast simply ended - move on

        if getattr(self, '_live_retry_id', None) != item.id:
            self._live_retry_id = item.id
            self._live_retries = 0
        if played_secs >= 10:
            self._live_retries = 0  # mid-play drop, not a dead stream
        self._live_retries += 1
        if self._live_retries > self.LIVESTREAM_MAX_RETRIES:
            return False

        self.log.info("bot: live stream dropped (ffmpeg exit %s after %.0fs), "
                      "reconnecting (attempt %d/%d)", ffmpeg_rc, played_secs,
                      self._live_retries, self.LIVESTREAM_MAX_RETRIES)
        # a reconnect is not a new play - keep it out of the statistics
        self._skip_history_once = True
        self.playhead = 0
        self.song_start_at = -1
        self.wait_for_ready = True
        return True

    # =======================
    #   Launch and Download
    # =======================

    # =======================
    #   SponsorBlock
    # =======================

    def _sponsorblock_categories(self):
        return sponsorblock.configured_categories()

    def _sponsorblock_prefetch(self, wrapper):
        """后台查询这首歌要跳过的片段(结果按条目 id 缓存,重播/续播复用)。"""
        categories = self._sponsorblock_categories()
        if not categories:
            return
        if not hasattr(self, '_sb_segments'):
            self._sb_segments = {}
        try:
            item = wrapper.item() if hasattr(wrapper, 'item') else wrapper
            url = getattr(item, 'url', '')
            item_id = item.id
        except Exception:
            return
        if getattr(item, 'type', '') not in ('url', 'url_from_playlist') or not url:
            return
        if item_id in self._sb_segments:
            return
        self._sb_segments[item_id] = None  # 查询中

        def run():
            self._sb_segments[item_id] = sponsorblock.fetch_segments(url, categories)

        threading.Thread(target=run, name="SponsorBlock-" + item_id[:7], daemon=True).start()

    def skip_segments_for(self, item_id):
        return (getattr(self, '_sb_segments', {}) or {}).get(item_id) or []

    def _sponsorblock_skip(self):
        """当前播放位置落在要跳过的片段里:杀掉 ffmpeg,从片段结尾静默重启;
        片段一直到曲尾的话直接切下一首。返回 True 表示这一轮已处理。"""
        segments = self.skip_segments_for(getattr(self, '_playing_id', None))
        if not segments:
            return False
        hit = sponsorblock.segment_at(segments, self.playhead)
        if not hit:
            return False
        start, end = hit
        try:
            self.thread.kill()
        except Exception:
            pass
        self.thread = None
        self.read_pcm_size = 0
        duration = getattr(self, '_playing_duration', 0) or 0
        if duration and end >= duration - 1.5:
            self.log.info("bot: sponsorblock skipped %.0fs-end, moving on", start)
            self.wait_for_ready = False  # 下一轮主循环会切到下一首
        else:
            self.log.info("bot: sponsorblock skipped %.0fs-%.0fs", start, end)
            self.playhead = end
            self.song_start_at = -1
            self.wait_for_ready = True
            self._quiet_relaunch = True
        return True

    def _stream_enabled(self):
        return var.config.getboolean('bot', 'stream_while_downloading', fallback=False)

    def _stream_playable(self, wrapper):
        """True if stream-while-downloading is on and enough of the (still
        downloading) current item is on disk to play from the playhead."""
        if not self._stream_enabled():
            return False
        try:
            item = wrapper.item()
        except Exception:
            return False
        min_duration = var.config.getint('bot', 'stream_min_duration', fallback=300)
        if (getattr(item, 'duration', 0) or 0) < min_duration:
            return False
        buffer_secs = var.config.getint('bot', 'stream_buffer_seconds', fallback=30)
        return wrapper.playable_from(self.playhead, buffer_secs)

    def _stream_rewait(self, ffmpeg_rc):
        """Called when ffmpeg exited while the current item is still
        downloading (only possible after a streaming launch). Decide whether
        to keep waiting on this item instead of advancing the playlist.

        A clean exit (rc 0) after producing audio means ffmpeg simply caught
        up with the download: wait for more data, then relaunch from the
        playhead. Any other outcome means this container cannot be decoded
        while growing (e.g. mp4 with a trailing moov atom): flag the item so
        it waits for the full download instead of retrying forever."""
        if not self._stream_enabled() or var.playlist.current_index == -1:
            return False
        current = var.playlist.current_item()
        if not current:
            return False
        try:
            item = current.item()
        except Exception:
            return False
        if ffmpeg_rc in (-9, -15):
            return False  # killed on purpose (skip / pause)
        downloading = getattr(item, 'downloading', False)
        # A session that started on a partial file stays a streaming session
        # even if the download finished while we were playing. Trusting only
        # item.downloading here used to cut the song mid-way and (in repeat
        # mode) restart it from zero whenever the download completed right as
        # ffmpeg drained its buffer.
        if not downloading and not getattr(self, '_partial_launch', False):
            return False  # a normal launch on a complete file
        duration = getattr(item, 'duration', 0) or 0
        if ffmpeg_rc == 0 and self.read_pcm_size > 0:
            if self.playhead >= duration - 2:
                return False  # played to the (known) end already
            self.log.info("bot: streaming caught up with the download at "
                          "%.0fs, waiting for more data" % self.playhead)
        elif downloading:
            item.no_stream = True
            self.log.info("bot: streaming attempt failed (ffmpeg exit %s), "
                          "waiting for the full download" % ffmpeg_rc)
        else:
            # file is complete and this pass produced no meaningful audio (or
            # reached the known end): the song is genuinely over
            return False
        # keep the playhead; the wait_for_ready branch relaunches from it
        self.wait_for_ready = True
        self.song_start_at = -1
        return True

    def launch_music(self, music_wrapper, start_from=0):
        assert music_wrapper.is_ready() or music_wrapper.playable_from(start_from, 0)

        # Remember whether this session started on a still-downloading file:
        # _stream_rewait must not trust item.downloading alone, because the
        # download can complete while ffmpeg is draining its last buffer.
        self._partial_launch = not music_wrapper.is_ready()
        self._kick_id = None

        uri = music_wrapper.uri()

        self.log.info("bot: play music " + music_wrapper.format_debug_string())
        self._playing_id = getattr(music_wrapper, 'id', None)
        try:
            self._playing_duration = getattr(music_wrapper.item(), 'duration', 0) or 0
        except Exception:
            self._playing_duration = 0
        self._sponsorblock_prefetch(music_wrapper)
        # 跳过 SponsorBlock 片段时的重启不算新的一首:不播报、不计入统计
        quiet = getattr(self, '_quiet_relaunch', False)
        self._quiet_relaunch = False
        if start_from == 0 and not quiet:
            try:
                lyrics.ensure(music_wrapper.item(), urgent=True)  # 没打开 lyrics_lookup 时什么都不做
            except Exception:
                self.log.debug("bot: could not queue lyrics", exc_info=True)

        # Statistics: one history row per playback start (a start_from > 0
        # is a resume or a stream-while-downloading relaunch, not a play;
        # _skip_history_once marks a livestream reconnect).
        skip_history = getattr(self, '_skip_history_once', False)
        self._skip_history_once = False
        if start_from == 0 and not skip_history and var.play_history is not None:
            try:
                item = music_wrapper.item()
                var.play_history.record(
                    item.id, item.format_title(), getattr(item, 'type', ''),
                    getattr(music_wrapper, 'user', '') or '',
                    getattr(item, 'duration', 0) or 0)
            except Exception:
                self.log.debug("bot: could not record play history", exc_info=True)

        if var.config.getboolean('bot', 'announce_current_music') and not quiet:
            self.send_channel_msg(music_wrapper.format_current_playing())

        if var.config.getboolean('debug', 'ffmpeg'):
            ffmpeg_debug = "debug"
        else:
            ffmpeg_debug = "warning"

        channels = 2 if self.stereo else 1
        self.pcm_buffer_size = 960 * channels

        command = ["ffmpeg", '-v', ffmpeg_debug, '-nostdin']
        if str(uri).lower().startswith(('http://', 'https://')):
            # 网络流(电台/直播):卡住时让 ffmpeg 自己超时退出、自动重连,
            # 而不是让主循环永远阻塞在 stdout.read 上,最后被看门狗判死重启。
            command += ['-reconnect', '1', '-reconnect_streamed', '1',
                        '-reconnect_delay_max', '10', '-rw_timeout', '30000000']
        seek = start_from
        try:
            if getattr(music_wrapper.item(), 'type', '') in ('radio', 'livestream'):
                # 直播/电台不能 seek:暂停后恢复时 playhead 可能已经很大,旧的输出端
                # -ss 会实时解码这么多秒的直播音频,主循环同样被卡到看门狗超时
                seek = 0
        except Exception:
            pass
        if seek > 0:
            # 输入端 seek(-ss 放在 -i 之前):由解复用器直接跳转。
            # 以前 -ss 放在 -i 之后,ffmpeg 要把前面的音频全部解码 + loudnorm
            # 再丢掉;长视频恢复播放/拖动进度到 2 小时处要卡几十秒到几分钟,
            # 主循环阻塞超过 watchdog_timeout 就被判定卡死,整个进程退出。
            command += ['-ss', f"{seek:f}"]
        command += ['-i', uri,
                    # Decode audio only. Without this, ffmpeg may try to handle a
                    # video / cover-art stream from a container (mp4/mkv, or a
                    # YouTube/Bilibili "best" format) and fail to produce PCM -
                    # which used to take playback (and sometimes the bot) down.
                    '-vn', '-map', '0:a:0?']

        # Loudness normalization (EBU R128): keeps loud and quiet tracks at a
        # consistent volume so the bot can serve as background music without
        # anyone adjusting the volume by hand.
        if var.config.getboolean('bot', 'normalize_volume'):
            target = var.config.get('bot', 'normalize_volume_target')
            command += ['-af', f"loudnorm=I={target}:TP=-1.5:LRA=11"]

        command += ['-ac', str(channels), '-f', 's16le', '-ar', '48000', '-']
        self.log.debug("bot: execute ffmpeg command: " + " ".join(command))

        # Always capture stderr through a pipe and drain it in a dedicated
        # thread. ffmpeg (especially with loudnorm) can be very chatty; if its
        # stderr pipe is never read, the OS buffer fills up and ffmpeg blocks
        # mid-stream - the classic "long audio freezes the bot" deadlock.
        self.last_ffmpeg_err = ""
        self._ffmpeg_stderr_lines.clear()
        self.thread = sp.Popen(command, stdout=sp.PIPE, stderr=sp.PIPE, bufsize=self.pcm_buffer_size)
        stderr_thread = threading.Thread(
            target=self._drain_ffmpeg_stderr, name="ffmpeg-stderr", args=(self.thread,))
        stderr_thread.daemon = True
        stderr_thread.start()

    def _drain_ffmpeg_stderr(self, proc):
        # Continuously read ffmpeg's stderr so its pipe can never fill up and
        # block the process. Keep the last few lines around for error reporting.
        try:
            for raw_line in iter(proc.stderr.readline, b''):
                line = raw_line.decode('utf-8', 'replace').rstrip()
                if not line:
                    continue
                self._ffmpeg_stderr_lines.append(line)
                self.last_ffmpeg_err = "\n".join(self._ffmpeg_stderr_lines)
                if self.redirect_ffmpeg_log:
                    self.log.debug("ffmpeg: " + line)
        except Exception:
            pass
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    def async_download_next(self):
        # Function start if the next music isn't ready
        # Do nothing in case the next music is already downloaded
        self.log.debug("bot: Async download next asked ")
        while var.playlist.next_item():
            # usually, all validation will be done when adding to the list.
            # however, for performance consideration, youtube playlist won't be validate when added.
            # the validation has to be done here.
            next = var.playlist.next_item()
            try:
                if not next.is_ready():
                    self.async_download(next)

                break
            except ValidationFailedError as e:
                self.send_channel_msg(e.msg)
                var.playlist.remove_by_id(next.id)
                var.cache.free_and_delete(next.id)
            except ItemNotCachedError:
                var.playlist.remove_by_id(next.id)

        self._prefetch_upcoming()

    def _prefetch_upcoming(self):
        """Pre-download items beyond the immediate next one so queue
        advances don't stall on downloads. The window size comes from
        prefetch_count; at most PREFETCH_MAX_CONCURRENT downloads run at
        once (the _active_downloads guard also dedupes against the
        download the loop itself started)."""
        count = var.config.getint('bot', 'prefetch_count', fallback=2)
        if count <= 1:
            return
        for wrapper in var.playlist.upcoming_items(count)[1:]:
            with self._download_lock:
                if len(self._active_downloads) >= self.PREFETCH_MAX_CONCURRENT:
                    break
            try:
                if not wrapper.is_ready():
                    self.async_download(wrapper)
            except ValidationFailedError as e:
                # same cleanup path async_download_next uses
                self.send_channel_msg(e.msg)
                var.playlist.remove_by_id(wrapper.id)
                var.cache.free_and_delete(wrapper.id)
            except ItemNotCachedError:
                var.playlist.remove_by_id(wrapper.id)

    def async_download(self, item):
        description = item.format_debug_string()
        # Guard against the same item being downloaded twice concurrently:
        # otherwise a second call would spawn another progress-reporter thread
        # and every download message would appear twice in chat.
        with self._download_lock:
            if item.id in self._active_downloads:
                self.log.debug("bot: download already running for %s, not starting another", item.id[:7])
                return None
            self._active_downloads.add(item.id)

        th = threading.Thread(
            target=self._download, name="Prepare-" + item.id[:7], args=(item,))
        self.log.info(f"bot: start preparing item in thread: {description}")
        th.daemon = True
        try:
            th.start()
        except RuntimeError:
            self.log.exception("bot: could not start the download thread for %s", item.id[:7])
            with self._download_lock:
                self._active_downloads.discard(item.id)
            return None
        # Announce progress in chat for downloads slow enough to matter.
        reporter = threading.Thread(
            target=self._download_progress_reporter,
            name="Progress-" + item.id[:7], args=(item,))
        reporter.daemon = True
        try:
            reporter.start()
        except RuntimeError:
            self.log.warning("bot: could not start the progress reporter for %s", item.id[:7])
        return th

    def start_download(self, item):
        self._wait_started = time.time()  # "已经等了多久"从这里算
        if not item.is_ready():
            self.log.info("bot: current music isn't ready, start downloading.")
            self.async_download(item)
            self.send_channel_msg(
                tr('download_in_progress', item=item.format_title()))

    # 等待分支最多替同一首补发几次下载;再不行就当它失败,免得无限重来
    MAX_DOWNLOAD_KICKS = 3

    def _ensure_downloading(self, wrapper):
        """主循环在等当前曲,却没有线程在下载它时补发下载。

        暂停中连按跳过超出预取范围、清空后重加同一链接、缓存被手动删掉之类的
        情况都会走到这里;以前主循环只会一直等下去,!skip 也救不回来。"""
        try:
            item = wrapper.item()
        except Exception:
            return
        with self._download_lock:
            # 只认下载线程登记:item.downloading 可能因为异常一直停在 True,
            # 那样补发几次后会被判失败,而不是永远等下去
            if wrapper.id in self._active_downloads:
                return

        if getattr(self, '_kick_id', None) != wrapper.id:
            self._kick_id, self._kick_count = wrapper.id, 0
        if self._kick_count >= self.MAX_DOWNLOAD_KICKS:
            # 补发了几次还是没就绪(也没报失败):交给 is_failed 分支移出队列
            self.log.warning("bot: %s still not ready after %d download attempts, giving up",
                             wrapper.id[:7], self._kick_count)
            self.send_channel_msg(tr('unable_download', item=self._safe_title(wrapper)))
            item.ready = 'failed'
            return
        self._kick_count += 1
        self.log.info("bot: nothing is downloading the current item %s, starting it", wrapper.id[:7])
        self.async_download(wrapper)

    def drop_from_queue(self, item_id):
        """播放 / 下载 / 校验失败时把这首(含重复条目)移出队列。

        主循环没在等这首时(正在播或刚播完),接下来它会 next();删掉当前曲后
        指针已经指向原来的下一首,要让那次 next() 原地不动,否则下一首会被
        跳过(one-shot 模式下是直接被删掉)。"""
        var.playlist.remove_by_id(item_id, rewind=not self.wait_for_ready)

    def remove_from_queue(self, index):
        """用户删除队列第 index 首(聊天 !rm、Web 队列)。返回被删的条目。"""
        playlist = var.playlist
        if index != playlist.current_index:
            return playlist.remove(index)

        removed = playlist.remove_current(rewind=not self.wait_for_ready)
        if not self.is_pause:
            if self.wait_for_ready:
                # 还在等它下载:原来的下一首直接成为当前曲,开始准备它
                current = playlist.current_item()
                if current:
                    self.start_download(current)
            else:
                self.interrupt()  # 停掉正在放的,主循环随后 next() 落到原来的下一首
        return removed

    def remove_group_from_queue(self, key):
        """把队列里同一组(一次入队的整张歌单)全部删掉。返回删掉的条数。"""
        playlist = var.playlist
        with playlist.playlist_lock:
            indexes = [i for i, w in enumerate(playlist)
                       if (getattr(w, 'group', None) or {}).get('key') == key]
            if not indexes:
                return 0
            current = playlist.current_index
            # 倒序删,前面的下标不受影响;当前曲留到最后按"删当前曲"的规则处理
            for index in reversed(indexes):
                if index != current:
                    playlist.remove(index)
            removing_current = current in indexes
        if removing_current:
            self.remove_from_queue(playlist.current_index)
        return len(indexes)

    def _download(self, item):
        try:
            ver = item.version
            try:
                item.validate()
                self._sponsorblock_prefetch(item)
                if item.is_ready():
                    return True
            except ValidationFailedError as e:
                self.send_channel_msg(e.msg)
                self.drop_from_queue(item.id)
                var.cache.free_and_delete(item.id)
                return False
            except Exception:
                # yt-dlp / 网站返回的意外数据(时长为 None 等)只算这一首失败,
                # 不能让下载线程带着异常死掉。
                self.log.exception("bot: unexpected error while validating %s", item.id)
                self.send_channel_msg(tr('unable_download', item=self._safe_title(item)))
                self.drop_from_queue(item.id)
                return False

            try:
                item.prepare()
                if item.version > ver:
                    var.playlist.version += 1
                return True
            except PreparationFailedError as e:
                self.send_channel_msg(e.msg)
                return False
            except Exception:
                self.log.exception("bot: unexpected error while downloading %s", item.id)
                self.send_channel_msg(tr('unable_download', item=self._safe_title(item)))
                try:
                    item.item().ready = 'failed'
                except Exception:
                    pass
                return False
        finally:
            with self._download_lock:
                self._active_downloads.discard(item.id)

    @staticmethod
    def _safe_title(wrapper):
        try:
            return wrapper.format_title()
        except Exception:
            return getattr(wrapper, 'id', '?')

    def _download_progress_reporter(self, wrapper):
        try:
            self._report_download_progress(wrapper)
        except Exception:
            self.log.debug("bot: download progress reporter failed", exc_info=True)

    # =======================
    #   准备进度(Web 可视化 / 聊天播报)
    # =======================

    def is_waiting_for(self, item_id):
        """bot 正在等这首歌准备好(还没出声)。"""
        if self.is_pause or not self.wait_for_ready or len(var.playlist) == 0:
            return False
        current = var.playlist.current_item()
        return bool(current) and current.id == item_id

    def prep_status(self, wrapper):
        """当前曲的准备进度:阶段、已等待秒数、下载速度、缓冲进度、预计几秒后开始播放。"""
        try:
            item = wrapper.item()
        except Exception:
            return None
        now = time.time()
        stage = getattr(item, 'stage', None)
        if stage is None:  # 本地文件 / 电台:没有下载阶段
            stage = 'ready' if wrapper.is_ready() else 'starting'
        if stage in ('ready',) and self.wait_for_ready:
            stage = 'launching'  # 文件已就绪,马上开始解码
        duration = getattr(item, 'duration', 0) or 0
        buffer_secs = var.config.getint('bot', 'stream_buffer_seconds', fallback=30)
        min_duration = var.config.getint('bot', 'stream_min_duration', fallback=300)
        can_stream = (self._stream_enabled() and duration >= min_duration
                      and not getattr(item, 'no_stream', False))
        target_secs = min(duration - 1, self.playhead + buffer_secs) if can_stream and duration else duration
        eta_fn = getattr(item, 'eta_to_playable', None)
        eta = eta_fn(self.playhead, buffer_secs, can_stream) if eta_fn else None
        estimated = False
        if eta is None and hasattr(item, 'eta_estimate'):
            eta, estimated = item.eta_estimate(), True  # 没有速度数据时按近期典型耗时估
        progress = getattr(item, 'progress', 0.0) or 0.0
        return {
            'stage': stage,
            'elapsed': round(now - getattr(self, '_wait_started', now), 1),
            'stage_elapsed': round(now - getattr(item, 'stage_since', now), 1),
            'eta': None if eta is None else round(eta, 1),
            'eta_estimated': estimated,
            'speed': round(getattr(item, 'speed', 0.0) or 0.0),
            'downloaded': getattr(item, 'downloaded_bytes', 0) or 0,
            'total': getattr(item, 'total_bytes', 0) or 0,
            'progress': round(progress, 4),
            'streaming': bool(can_stream),
            'buffered_secs': round(progress * duration, 1) if duration else 0,
            'target_secs': round(max(target_secs, 0), 1),
        }

    def _prep_detail(self, wrapper):
        prep = self.prep_status(wrapper) or {}
        stage, eta = prep.get('stage'), prep.get('eta')
        if stage == 'fetching_info':
            return tr('prep_fetching')
        if stage in ('starting', 'pending'):
            return tr('prep_connecting')
        if eta is not None:
            return tr('prep_buffering_eta', eta=max(1, int(round(eta))))
        return tr('prep_buffering')

    def _report_download_progress(self, wrapper):
        # Announce download progress in chat, but only for downloads slow
        # enough to matter (e.g. a multi-hour video). Short downloads finish
        # within the grace period and produce no messages at all.
        grace = 25          # seconds of silence before the first message
        poll = 2
        min_gap = 20        # minimum seconds between progress messages
        max_wait = 7200     # safety cap

        start = time.time()
        try:
            item = wrapper.item()
        except Exception:
            return
        if not hasattr(item, 'progress'):
            return          # not a downloadable URL item

        reported_any = False
        announced_unknown = False
        announced_wait = False
        last_msg_time = 0.0
        next_milestone = 0.25
        wait_notice_after = 6  # 有人在等、6 秒还没开始放,就说一下在等什么、还要多久

        while not self.exit and time.time() - start < max_wait:
            try:
                if item.is_ready() or item.is_failed():
                    break
            except Exception:
                break

            now = time.time()
            # 只在 bot 真的在等这首时才播报:后台预下载、边下边播已经在放的,都不刷屏
            waiting = self.is_waiting_for(wrapper.id)
            if waiting and not announced_wait and now - start >= wait_notice_after:
                title = getattr(item, 'title', '') or getattr(item, 'url', '') or '...'
                self.send_channel_msg(tr('download_waiting', item=title, detail=self._prep_detail(wrapper)))
                announced_wait = True
                last_msg_time = now
            if waiting and now - start >= grace and getattr(item, 'downloading', False):
                progress = getattr(item, 'progress', 0.0) or 0.0
                title = getattr(item, 'title', '') or getattr(item, 'url', '') or '...'
                if progress <= 0.0:
                    # 已经说过"在等什么、还要多久"就不再重复"开始下载"
                    if not announced_unknown and not announced_wait and now - last_msg_time >= min_gap:
                        self.send_channel_msg(tr('download_progress_start', item=title))
                        announced_unknown = True
                        reported_any = True
                        last_msg_time = now
                elif progress + 1e-6 >= next_milestone and now - last_msg_time >= min_gap:
                    self.send_channel_msg(tr('download_progress', item=title,
                                             percent=int(progress * 100)))
                    reported_any = True
                    last_msg_time = now
                    while next_milestone <= progress:
                        next_milestone += 0.25
            time.sleep(poll)

        if reported_any:
            try:
                finished = item.is_ready()
            except Exception:
                finished = False
            if finished:
                title = getattr(item, 'title', '') or getattr(item, 'url', '') or '...'
                self.send_channel_msg(tr('download_finished', item=title))

    # =======================
    #          Loop
    # =======================

    # Main loop of the Bot
    def loop(self):
        while not self.exit and self.mumble.alive:
            self.last_loop_at = time.time()
            self._write_heartbeat()
            self._autosave_playlist()
            try:
                idle_tick = getattr(self, 'idle_tick', None)
                if idle_tick:
                    idle_tick()
            except Exception:
                self.log.debug("bot: idle check failed", exc_info=True)
            try:
                self._loop_iteration()
            except Exception:
                # A failure while playing one item must never take the whole bot
                # down. Log it, drop the current ffmpeg process and skip ahead.
                self.log.exception("bot: unexpected error in playback loop; skipping current item")
                if self.thread:
                    try:
                        self.thread.kill()
                    except Exception:
                        pass
                    self.thread = None
                self.read_pcm_size = 0
                self.wait_for_ready = False
                # Don't advance the playlist here: with thread=None and
                # wait_for_ready=False, the next normal iteration calls
                # playlist.next() exactly once, skipping the offending item.
                time.sleep(0.1)

        while self.mumble.audio_buffered > 0 and self.mumble.alive:
            # Empty the buffer before exit
            time.sleep(0.01)
        time.sleep(0.5)

        if self.exit:
            self._loop_status = "exited"
            if var.config.getboolean('bot', 'save_playlist') \
                    and var.config.get("bot", "save_music_library"):
                self.log.info("bot: save playlist into database")
                var.playlist.save()

    def _autosave_playlist(self):
        # 队列以前只在正常退出时保存:一旦崩溃/被看门狗重启,整条队列就丢了。
        # 现在队列有变化就每 15 秒落盘一次(写几行 sqlite,开销可忽略)。
        now = time.time()
        if now - getattr(self, '_last_playlist_save', 0.0) < 15:
            return
        self._last_playlist_save = now
        if not var.config.getboolean('bot', 'save_playlist', fallback=True):
            return
        version = (id(var.playlist), var.playlist.version, var.playlist.current_index)
        if version == getattr(self, '_saved_playlist_version', None):
            return
        try:
            var.playlist.save()
            self._saved_playlist_version = version
        except Exception:
            self.log.debug("bot: playlist autosave failed", exc_info=True)

    def _write_heartbeat(self):
        # Touch a heartbeat file every few seconds so an external healthcheck
        # (e.g. Docker) can confirm the main loop is still alive.
        now = time.time()
        if now - self._last_heartbeat_write < 5:
            return
        self._last_heartbeat_write = now
        try:
            with open(self.heartbeat_file, "w") as f:
                f.write(str(now))
        except Exception:
            pass

    def _send_pcm(self, pcm):
        # 发送端只缓冲 0.5 秒:写满时这里阻塞,由播放速度节流(以前是轮询缓冲大小再 sleep)。
        # 音量在发送端按帧施加,不再在这里乘,所以调音量 / 闪避当帧生效,不用等缓冲里的 0.5 秒播完。
        self._loop_status = 'Sending'
        if not self.mumble.write_audio(pcm):
            self.log.debug("bot: audio stream closed, dropping pcm")

    def _loop_iteration(self):
        raw_music = None
        if self.thread:
            # I get raw from ffmpeg thread
            # move playhead forward
            self._loop_status = 'Reading raw'
            if not self.on_interrupting:
                if self.song_start_at == -1:
                    self.song_start_at = time.time() - self.playhead
                self.playhead = time.time() - self.song_start_at

            if not self.on_interrupting and self._sponsorblock_skip():
                return

            raw_music = self.thread.stdout.read(self.pcm_buffer_size)
            # Capture whether this is the very first chunk of the song *before*
            # bumping the counter. Otherwise read_pcm_size is already > 0 by the
            # time the fade-in test runs, so the fade-in branch is dead code.
            is_first_chunk = self.read_pcm_size == 0
            self.read_pcm_size += len(raw_music)

            if raw_music:
                # Adjust the volume and send it to mumble
                self.volume_cycle()

                if is_first_chunk and not self.on_interrupting \
                        and len(raw_music) == self.pcm_buffer_size:
                    # First full chunk of a freshly started song: fade in so the
                    # attack doesn't begin on a hard discontinuity (click/pop).
                    # Must be tested before the normal full-chunk branch below,
                    # which would otherwise swallow it.
                    self._send_pcm(self._fadeout(raw_music, self.stereo, fadein=True))
                elif not self.on_interrupting and len(raw_music) == self.pcm_buffer_size:
                    self._send_pcm(raw_music)
                elif self.on_interrupting or len(raw_music) < self.pcm_buffer_size:
                    if not self.on_interrupting:
                        # 自然播完:最后一块淡出。被打断时 interrupt() 已经在发送端淡出并清空了缓冲,
                        # 这里再写一块旧歌进去反而会在静音后冒出 10 ms 的尾音
                        self._send_pcm(self._fadeout(raw_music, self.stereo, fadein=False))
                    self.thread.kill()
                    self.thread = None
                    time.sleep(0.1)
                    self.on_interrupting = False
            else:
                time.sleep(0.1)
        else:
            time.sleep(0.1)

        if self.is_pause or raw_music:
            return
        if not self._switch_lock.acquire(blocking=False):
            return
        try:
            self._after_silence()
        finally:
            self._switch_lock.release()

    def _after_silence(self):
        # bot is not paused, but the ffmpeg thread produced no audio: the
        # song finished, the bot just resumed from pause, or ffmpeg died.
        ffmpeg_rc = None
        if self.thread:
            try:
                if self.on_interrupting:
                    self.thread.kill()
                else:
                    ffmpeg_rc = self.thread.wait(timeout=1)
            except Exception:
                # Still running (e.g. an interrupt that didn't go through the
                # fadeout branch). We force-kill it ourselves, so this is not
                # a decode failure - leave ffmpeg_rc as None so it isn't
                # mistaken for a bad codec (Windows kill() returns 1, not -9).
                try:
                    self.thread.kill()
                except Exception:
                    pass
        self.thread = None
        self.on_interrupting = False

        # Stream-while-downloading: if ffmpeg exited while the current
        # item is still downloading, wait for more data instead of
        # advancing (or misreading the early EOF as a decode failure).
        if ffmpeg_rc is not None and self._stream_rewait(ffmpeg_rc):
            self.last_ffmpeg_err = ""
            return

        # A live stream dying mid-play (segment URL expired, network
        # hiccup) is not a bad file: re-resolve the stream URL and
        # relaunch, up to a few consecutive dead starts in a row.
        if ffmpeg_rc is not None and ffmpeg_rc not in (-9, -15) \
                and self._livestream_retry(ffmpeg_rc):
            return

        # A non-zero ffmpeg exit code that we didn't cause ourselves
        # (SIGKILL=-9 / SIGTERM=-15) means the track failed to decode - an
        # unsupported codec, or a corrupt / truncated file.
        if ffmpeg_rc is not None and ffmpeg_rc not in (0, -9, -15) \
                and var.playlist.current_index != -1:
            current = var.playlist.current_item()
            if current:
                self.log.error("bot: cannot play music %s (ffmpeg exit %s)",
                               current.format_debug_string(), ffmpeg_rc)
                if self.last_ffmpeg_err:
                    self.log.error("bot: ffmpeg said: %s", self.last_ffmpeg_err)
                self.send_channel_msg(tr('unable_play', item=current.format_title()))
                self.drop_from_queue(current.id)
                var.cache.free_and_delete(current.id)
        self.last_ffmpeg_err = ""

        # move to the next song.
        if not self.wait_for_ready:  # if wait_for_ready flag is not true, move to the next song.
            if var.playlist.next():
                current = var.playlist.current_item()
                self._quiet_relaunch = False  # 换了新歌,跳片段留下的静默标记作废
                self.log.debug(f"bot: next into the song: {current.format_debug_string()}")
                try:
                    self.start_download(current)
                    self.wait_for_ready = True

                    self.song_start_at = -1
                    self.playhead = 0

                except ValidationFailedError as e:
                    self.send_channel_msg(e.msg)
                    self.drop_from_queue(current.id)
                    var.cache.free_and_delete(current.id)
            else:
                self._loop_status = 'Empty queue'
        else:
            # if wait_for_ready flag is true, means the pointer is already
            # pointing to target song. start playing
            current = var.playlist.current_item()
            if current:
                if current.is_ready():
                    var.playlist._stay_once = False
                    self.wait_for_ready = False
                    self.read_pcm_size = 0

                    self.launch_music(current, self.playhead)
                    self.last_volume_cycle_time = time.time()
                    self.async_download_next()
                elif current.is_failed():
                    # 先退出等待,drop_from_queue 才知道接下来要 next()
                    self.wait_for_ready = False
                    self.drop_from_queue(current.id)
                elif self._stream_playable(current):
                    # enough of the download is on disk: start playing
                    # from the playhead while yt-dlp keeps writing
                    var.playlist._stay_once = False
                    self.wait_for_ready = False
                    self.read_pcm_size = 0

                    self.launch_music(current, self.playhead)
                    self.last_volume_cycle_time = time.time()
                    # note: no async_download_next() here - the current
                    # item is still downloading, don't compete with it
                else:
                    self._loop_status = 'Wait for the next item to be ready'
                    self._ensure_downloading(current)
            else:
                self.wait_for_ready = False

    def volume_cycle(self):
        delta = time.time() - self.last_volume_cycle_time

        if self.on_ducking and self.ducking_release < time.time():
            self.on_ducking = False
            self._max_rms = 0

        if delta > 0.001:
            if self.is_ducking and self.on_ducking:
                self.volume_helper.real_volume = \
                    (self.volume_helper.real_volume - self.volume_helper.ducking_volume_set) * math.exp(- delta / 0.2) \
                    + self.volume_helper.ducking_volume_set
            else:
                self.volume_helper.real_volume = self.volume_helper.volume_set - \
                                                 (self.volume_helper.volume_set - self.volume_helper.real_volume) * math.exp(- delta / 0.5)

            self.last_volume_cycle_time = time.time()

        # 把算好的音量交给发送端(变化很小时不发,省得每 10 ms 跨线程一次)
        real = self.volume_helper.real_volume
        if abs(real - getattr(self, '_sent_volume', -1.0)) > 0.001:
            self.mumble.volume = real
            self._sent_volume = real

    def ducking_sound_received(self, user, pcm):
        """连接层回调:pcm 是解码后的 16 位单声道 PCM。"""
        rms = audioop.rms(pcm, 2)
        self._max_rms = max(rms, self._max_rms)
        if self._display_rms:
            if rms < self.ducking_threshold:
                print('%6d/%6d  ' % (rms, self._max_rms) + '-' * int(rms / 200), end='\r')
            else:
                print('%6d/%6d  ' % (rms, self._max_rms) + '-' * int(self.ducking_threshold / 200)
                      + '+' * int((rms - self.ducking_threshold) / 200), end='\r')

        if rms > self.ducking_threshold:
            now = time.time()
            # A gap longer than the release window means this is the start
            # of a fresh burst of noise.
            if not self.on_ducking and now > self.ducking_release:
                self.ducking_loud_since = now
            self.ducking_release = now + 1  # ducking release after 1s

            # Only duck once the noise has lasted at least ducking_delay
            # seconds, so brief background noises don't dip the music.
            if now - self.ducking_loud_since >= self.ducking_delay:
                if self.on_ducking is False:
                    self.log.debug("bot: ducking triggered")
                    self.on_ducking = True

    def _fadeout(self, _pcm_data, stereo=False, fadein=False):
        pcm_data = bytearray(_pcm_data)
        # Drop any trailing bytes that don't form a complete sample frame
        # (4 bytes in stereo, 2 in mono) so the struct.unpack calls below can
        # never read past the end of a partial final buffer and raise.
        frame = 4 if stereo else 2
        pcm_data = pcm_data[:len(pcm_data) - (len(pcm_data) % frame)]
        if stereo:
            if not fadein:
                mask = [math.exp(-x / 60) for x in range(0, int(len(pcm_data) / 4))]
            else:
                mask = [math.exp(-x / 60) for x in reversed(range(0, int(len(pcm_data) / 4)))]

            for i in range(int(len(pcm_data) / 4)):
                pcm_data[4 * i:4 * i + 2] = struct.pack("<h",
                                                        round(struct.unpack("<h", pcm_data[4 * i:4 * i + 2])[0] * mask[i]))
                pcm_data[4 * i + 2:4 * i + 4] = struct.pack("<h", round(
                    struct.unpack("<h", pcm_data[4 * i + 2:4 * i + 4])[0] * mask[i]))
        else:
            if not fadein:
                mask = [math.exp(-x / 60) for x in range(0, int(len(pcm_data) / 2))]
            else:
                mask = [math.exp(-x / 60) for x in reversed(range(0, int(len(pcm_data) / 2)))]

            for i in range(int(len(pcm_data) / 2)):
                pcm_data[2 * i:2 * i + 2] = struct.pack("<h",
                                                        round(struct.unpack("<h", pcm_data[2 * i:2 * i + 2])[0] * mask[i]))

        # Return exactly the faded data. The old upstream code appended
        # bytes(len(pcm_data)) - an equal-length run of zero bytes (silence) -
        # which doubled every faded chunk and injected a ~10 ms silent gap at
        # each song start / fade edge.
        return bytes(pcm_data)

    # =======================
    #      Play Control
    # =======================

    @property
    def _switch_lock(self):
        return self.__dict__.setdefault('_switch_mutex', threading.Lock())

    def play(self, index=-1, start_at=0):
        with self._switch_lock:
            if not self.is_pause:
                self.interrupt()
            self._quiet_relaunch = False

            if index != -1:
                var.playlist.point_to(index)

            current = var.playlist.current_item()
            if not current:
                return

            self.start_download(current)
            self.is_pause = False
            self.wait_for_ready = True
            self.song_start_at = -1
            self.playhead = start_at

    def seek(self, position):
        """跳到当前曲目的 position 秒(网页拖进度条)。暂停中只改位置,恢复播放时从这里开始。
        直播/电台、没有时长的条目不能跳,返回 False。"""
        current = var.playlist.current_item() if len(var.playlist) > 0 else None
        if not current:
            return False
        item = current.item()
        duration = getattr(item, 'duration', 0) or 0
        if item.type in ('radio', 'livestream') or duration <= 0:
            return False
        position = max(0.0, min(float(position), duration - 1))
        self.log.info("bot: seek to %.1f s.", position)
        if self.is_pause:
            self.playhead = position
            self.pause_at_id = current.id  # resume() 只有 id 对得上才会从 playhead 续播
            return True
        self.play(-1, position)
        return True

    def clear(self):
        # Kill the ffmpeg thread and empty the playlist
        self.interrupt()
        var.playlist.clear()
        self.wait_for_ready = False
        self.log.info("bot: music stopped. playlist trashed.")

    def stop(self):
        self.interrupt()
        self.is_pause = True
        if len(var.playlist) > 0:
            self.wait_for_ready = True
        else:
            self.wait_for_ready = False
        self.log.info("bot: music stopped.")

    def interrupt(self):
        # Kill the ffmpeg thread
        if self.thread:
            self.on_interrupting = True
            # 以前要等发送缓冲里约 0.5 秒的旧歌播完,切歌/暂停才生效。现在发送端先淡出再清空,
            # 立即安静下来;playhead 按墙钟计,本来就约等于"已经听到的位置",暂停后续播也更准
            self.mumble.cut_audio()

            time.sleep(0.1)
            self.song_start_at = -1
            self.read_pcm_size = 0

    def pause(self):
        # Kill the ffmpeg thread
        self.interrupt()
        self.is_pause = True
        self.song_start_at = -1
        current = var.playlist.current_item() if len(var.playlist) > 0 else None
        if current:
            self.pause_at_id = current.id
            self.log.info(f"bot: music paused at {self.playhead:.2f} seconds.")

    def resume(self):
        current = var.playlist.current_item() if var.playlist.current_index != -1 else None
        if current and current.id == self.pause_at_id:
            self.wait_for_ready = True
            self.pause_at_id = ""
        else:
            self.playhead = 0
        self.is_pause = False
