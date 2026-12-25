# coding=utf-8
import threading
from unittest import mock

import variables as var
from bot.player import PlayerMixin
from media import playlist as mp
from media.cache import ItemNotCachedError
from tests.test_queue_integrity import Base, FakeProc, Player, W, fill, ids


def finished(player):
    player.thread = FakeProc(rc=0)
    player.read_pcm_size = 48000
    player.playhead = 100


class DownloadRegistrationTest(Base):
    def setUp(self):
        super().setUp()
        self.wrapper = W('A', ready='validated')
        var.playlist = fill(mp.RepeatPlaylist(), [self.wrapper], 0)
        self.player = Player()

    def test_thread_start_failure_releases_the_song(self):
        with mock.patch('bot.player.threading.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError("can't start new thread")
            self.assertIsNone(PlayerMixin.async_download(self.player, self.wrapper))
        self.assertNotIn('A', self.player._active_downloads)

    def test_waiting_loop_retries_after_thread_start_failure(self):
        self.player.async_download = PlayerMixin.async_download.__get__(self.player)
        self.player.wait_for_ready = True
        with mock.patch('bot.player.threading.Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError("can't start new thread")
            self.player.run(1)
        self.player._download = lambda wrapper: setattr(wrapper.item(), 'ready', 'yes')
        self.player._download_progress_reporter = lambda wrapper: None
        self.player.run(1)
        for thread in threading.enumerate():
            if thread.name.startswith('Prepare-'):
                thread.join(2)
        self.player.run(1)
        self.assertEqual(['A'], self.player.launched)

    def test_removed_song_is_not_left_registered(self):
        var.cache.pop('A')
        with self.assertRaises(ItemNotCachedError):
            PlayerMixin.async_download(self.player, self.wrapper)
        self.assertNotIn('A', self.player._active_downloads)

    def test_progress_reporter_failure_keeps_the_download(self):
        download, reporter = mock.Mock(), mock.Mock()
        reporter.start.side_effect = RuntimeError("can't start new thread")
        with mock.patch('bot.player.threading.Thread', side_effect=[download, reporter]):
            self.assertIs(download, PlayerMixin.async_download(self.player, self.wrapper))
        self.assertIn('A', self.player._active_downloads)


class ResumeTest(Base):
    def paused(self, playlist):
        var.playlist = playlist
        player = Player()
        player.is_pause = True
        return player

    def test_first_song_plays_when_nothing_has_started(self):
        for mode in (mp.RepeatPlaylist, mp.OneshotPlaylist, mp.SingleLoopPlaylist):
            with self.subTest(mode=mode.__name__):
                player = self.paused(fill(mode(), [W('A'), W('B')], -1))
                player.resume()
                player.run(2)
                self.assertEqual(['A'], player.launched)
                self.assertEqual(['A', 'B'], ids(var.playlist))

    def test_oneshot_after_a_status_poll(self):
        player = self.paused(fill(mp.OneshotPlaylist(), [W('A'), W('B')], -1))
        var.playlist.current_item()
        player.resume()
        player.run(2)
        self.assertEqual(['A'], player.launched)
        self.assertEqual(['A', 'B'], ids(var.playlist))

    def test_empty_queue(self):
        player = self.paused(mp.OneshotPlaylist())
        player.resume()
        self.assertEqual([], player.run(2))
        self.assertEqual([], player.launched)

    def test_waits_for_the_download_and_keeps_the_position(self):
        var.playlist = fill(mp.RepeatPlaylist(), [W('A', ready='preparing'), W('B')], 0)
        player = Player()
        player._active_downloads.add('A')
        player.playhead = 400.0
        player.pause()
        player.resume()
        player.run(3)
        self.assertEqual('A', var.playlist.current_item().id)
        self.assertEqual(400.0, player.playhead)
        var.cache['A'].ready = 'yes'
        player.run(1)
        self.assertEqual(['A'], player.launched)

    def test_loop_running_in_the_middle_of_resume(self):
        var.playlist = fill(mp.RepeatPlaylist(), [W('A'), W('B')], 0)
        player = Player()
        player.playhead = 30.0
        player.pause()
        current_item, fired = var.playlist.current_item, []

        def interleaved():
            if not fired:
                fired.append(True)
                player.run(1)
            return current_item()

        var.playlist.current_item = interleaved
        player.resume()
        player.run(1)
        self.assertEqual(['A'], player.launched)
        self.assertEqual(0, var.playlist.current_index)


class PlayTest(Base):
    def test_song_started_by_hand_is_played_once(self):
        var.playlist = fill(mp.OneshotPlaylist(), [W('A'), W('B'), W('C')], 0)
        player = Player()
        player.play(1)
        player.run(1)
        finished(player)
        player.run(2)
        self.assertEqual(['B', 'C'], player.launched)

    def test_loop_running_in_the_middle_of_play(self):
        for mode in (mp.RepeatPlaylist, mp.OneshotPlaylist):
            with self.subTest(mode=mode.__name__):
                var.playlist = fill(mode(), [W('A'), W('B'), W('C'), W('D')], 0)
                player = Player()
                self.interleave(player)
                player.play(2)
                player.run(1)
                self.assertEqual(['C'], player.launched)

    def test_loop_running_in_the_middle_of_a_seek(self):
        var.playlist = fill(mp.RepeatPlaylist(), [W('A'), W('B')], 0)
        player = Player()
        self.interleave(player)
        player.play(-1, 50)
        self.assertEqual(50, player.playhead)
        player.run(1)
        self.assertEqual(['A'], player.launched)

    def test_old_song_failing_while_switching_does_not_drop_the_new_one(self):
        var.playlist = fill(mp.RepeatPlaylist(), [W('A'), W('B'), W('C')], 0)
        player = Player()
        player.thread = FakeProc(rc=1)
        player.play(1)
        player.run(1)
        self.assertEqual(['B'], player.launched)
        self.assertEqual(0, player.playhead)
        self.assertEqual(['A', 'B', 'C'], ids(var.playlist))

    @staticmethod
    def interleave(player):
        finished(player)

        def interrupt():
            loop = threading.Thread(target=player.run, args=(2,))
            loop.start()
            loop.join(5)

        player.interrupt = interrupt


class QueueEndTest(Base):
    def test_song_added_right_after_the_last_one_ended(self):
        var.playlist = fill(mp.OneshotPlaylist(), [W('A')], 0)
        player = Player()
        finished(player)
        player.run(1)
        self.assertEqual([], ids(var.playlist))
        list.append(var.playlist, W('B'))
        player.run(2)
        self.assertEqual(['B'], player.launched)


class RemovedUpcomingSongTest(Base):
    def test_song_that_just_started_keeps_playing(self):
        var.playlist = fill(mp.RepeatPlaylist(), [W('A'), W('B'), W('C'), W('D')], 0)
        var.cache.pop('B')
        var.cache.pop('D')
        var.config.set('bot', 'prefetch_count', '3')
        player = Player()
        player.async_download_next = PlayerMixin.async_download_next.__get__(player)
        player.wait_for_ready = True
        self.assertEqual([], player.run(1))
        self.assertEqual(['A'], player.launched)
        self.assertEqual(['A', 'C'], ids(var.playlist))
