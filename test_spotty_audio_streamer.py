import json
import importlib.util
import os
import subprocess
import sys
import threading
import time
import types
import tempfile
import unittest

REPO_ROOT = os.path.dirname(__file__)
LIB_DIR = os.path.join(REPO_ROOT, "resources", "lib")
_TEST_PROFILE = tempfile.TemporaryDirectory(prefix="spotify-pcm-test-")


def install_stubs():
    xbmc = types.ModuleType("xbmc")
    xbmc.LOGDEBUG = 0
    xbmc.LOGWARNING = 2
    xbmc.LOGERROR = 3
    xbmc.executeJSONRPC = lambda payload: '{"result": {"value": 65536}}'
    xbmc.executebuiltin = lambda *args, **kwargs: None
    sys.modules["xbmc"] = xbmc

    spotty = types.ModuleType("spotty")
    spotty.Spotty = object
    sys.modules["spotty"] = spotty

    utils = types.ModuleType("utils")
    utils.bytes_to_megabytes = lambda value: value / 1024 / 1024
    utils.kill_process_by_pid = lambda pid: None
    utils.log_msg = lambda *args, **kwargs: None
    utils.log_exception = lambda *args, **kwargs: None
    utils.ADDON_DATA_PATH = _TEST_PROFILE.name
    sys.modules["utils"] = utils


def import_streamer():
    install_stubs()
    if LIB_DIR not in sys.path:
        sys.path.insert(0, LIB_DIR)
    sys.modules.pop("spotty_audio_streamer", None)
    import spotty_audio_streamer

    return spotty_audio_streamer


class FakeDownloader:
    def __init__(self, wav_header, initial_pcm=b"", auto_fill=True):
        self.start_byte = 0
        self.wav_header = wav_header
        self._buffer = bytearray(wav_header)
        self._buffer.extend(initial_pcm)
        self.written_bytes = len(self._buffer)
        self.auto_fill = auto_fill
        self._consumed_pos = 0
        self._trim_offset = 0
        self._consumer_positions = {}
        self._next_consumer_id = 0
        self.is_finished = False
        self.error = False
        self.aborted = False
        self.cond = threading.Condition()
        self.wait_targets = []

    def wait_for_bytes(self, target_bytes, timeout=None, cancelled=None):
        self.wait_targets.append(target_bytes)
        if self.auto_fill and self.written_bytes < target_bytes:
            self._buffer.extend(bytes(target_bytes - self.written_bytes))
            self.written_bytes = target_bytes
        return True

    def attach_reader_locked(self, position):
        consumer_id = self._next_consumer_id
        self._next_consumer_id += 1
        self._consumer_positions[consumer_id] = position
        return consumer_id

    def release_reader_locked(self, consumer_id):
        self._consumer_positions.pop(consumer_id, None)

    def read_range(self, offset, size):
        index = offset - self._trim_offset
        return bytes(self._buffer[index:index + size]) if index >= 0 else b""

    def identity_valid(self):
        return True

    def _trim_head_locked(self):
        return None

    def advance_consumer_locked(self, consumer_id, position):
        self._consumed_pos = max(self._consumed_pos, position)
        if consumer_id in self._consumer_positions:
            self._consumer_positions[consumer_id] = max(
                self._consumer_positions[consumer_id], position
            )

    def cleanup(self):
        self.aborted = True


class FakeStdout:
    def __init__(self, payload):
        self._payload = bytearray(payload)

    def read(self, size):
        if not self._payload:
            return b""
        chunk = bytes(self._payload[:size])
        del self._payload[:size]
        return chunk


class FakeProcess:
    def __init__(self, payload, returncode=0):
        self.stdout = FakeStdout(payload)
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        return None


class BlockingStdout:
    def __init__(self):
        self.released = threading.Event()

    def read(self, size):
        self.released.wait(timeout=2.0)
        return b""


class ChunkThenBlockingStdout(BlockingStdout):
    def __init__(self, payload):
        super().__init__()
        self.payload = bytearray(payload)

    def read(self, size):
        if self.payload:
            chunk = bytes(self.payload[:size])
            del self.payload[:size]
            return chunk
        return super().read(size)


class DiagnosticStderr:
    def __init__(self, payload, max_chunk=None):
        self.payload = payload
        self.max_chunk = max_chunk

    def read1(self, size):
        if not self.payload:
            return b""
        if self.max_chunk is not None:
            size = min(size, self.max_chunk)
        chunk = self.payload[:size]
        self.payload = self.payload[size:]
        return chunk


class BlockingProcess:
    def __init__(self, diagnostic=b"", diagnostic_chunk_size=None):
        self.stdout = BlockingStdout()
        self.stderr = DiagnosticStderr(diagnostic, diagnostic_chunk_size)
        self.returncode = None
        self.kill_calls = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.stdout.released.wait(timeout=timeout)
        return self.returncode

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9
        self.stdout.released.set()


class ChunkThenBlockingProcess(BlockingProcess):
    def __init__(self, payload, diagnostic=b""):
        super().__init__(diagnostic)
        self.stdout = ChunkThenBlockingStdout(payload)


class CoordinatedKillProcess(BlockingProcess):
    def __init__(self):
        super().__init__()
        self.kill_started = threading.Event()
        self.allow_kill_return = threading.Event()

    def kill(self):
        self.kill_calls += 1
        self.returncode = -9
        self.stdout.released.set()
        self.kill_started.set()
        self.allow_kill_return.wait(timeout=2.0)


class SequenceSpotty:
    def get_spotty_credentials_identity(self):
        return ("fixture-account", 1)

    def __init__(self, processes):
        self.processes = list(processes)
        self.calls = []

    def run_spotty(self, args):
        self.calls.append(list(args))
        return self.processes.pop(0)


class FakeSpotty:
    def get_spotty_credentials_identity(self):
        return ("fixture-account", 1)

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls = []

    def run_spotty(self, args):
        self.calls.append(list(args))
        payload = self.payloads.pop(0) if self.payloads else b""
        return FakeProcess(payload)


class FakeSpottyCacheManager:
    downloader = None
    calls = []
    budget_calls = 0

    @classmethod
    def find_best_downloader(cls, track_id, request_byte, stream_spec=None, spotty=None):
        return None

    @classmethod
    def get_or_start(
        cls,
        spotty,
        track_id,
        duration_sec,
        start_byte,
        bitrate,
        norm,
        volume,
        wav_header,
        track_length,
        **kwargs,
    ):
        cls.calls.append(
            {
                "track_id": track_id,
                "start_byte": start_byte,
                "kwargs": dict(kwargs),
            }
        )
        return cls.downloader

    @classmethod
    def notify_readers(cls):
        if cls.downloader is not None and hasattr(cls.downloader, "cond"):
            with cls.downloader.cond:
                cls.downloader.cond.notify_all()

    @classmethod
    def enforce_memory_budget(cls):
        cls.budget_calls += 1


class ManagedFakeDownloader:
    created = []

    def __init__(
        self,
        spotty,
        track_id,
        duration_sec,
        start_byte,
        bitrate,
        normalization,
        volume,
        wav_header,
        track_length,
    ):
        self.track_id = track_id
        self.start_byte = start_byte
        self.is_finished = False
        self.error = False
        self.aborted = False
        self.started = False
        self.created_monotonic = time.monotonic()
        self.written_bytes = 0
        self.track_length = track_length
        self.cond = threading.Condition()
        self._consumer_positions = {}
        self._buffer = bytearray()
        self._trim_offset = 0
        ManagedFakeDownloader.created.append(self)

    def matches(self, spec, identity):
        return False

    def reusable(self):
        return not self.aborted and not self.error

    def start(self):
        self.started = True

    def abort(self):
        self.aborted = True

    def cleanup(self):
        self.abort()
        self._buffer.clear()


class SpottyAudioStreamerTests(unittest.TestCase):
    def setUp(self):
        self.module = import_streamer()
        spotty_cache = types.ModuleType("spotty_cache")
        spotty_cache.SpottyCacheManager = FakeSpottyCacheManager
        sys.modules["spotty_cache"] = spotty_cache
        FakeSpottyCacheManager.budget_calls = 0

    def tearDown(self):
        for module_name in (
            "spotty_audio_streamer",
            "spotty_cache",
            "utils",
            "spotty",
            "xbmc",
        ):
            sys.modules.pop(module_name, None)

    def test_wav_header_declares_only_track_pcm(self):
        wav_header, total_length = self.module.create_wav_header_for_duration(180)

        self.assertEqual(44, len(wav_header))
        self.assertEqual(44 + 180 * self.module._PCM_BYTES_PER_SEC, total_length)
        self.assertEqual(
            180 * self.module._PCM_BYTES_PER_SEC,
            int.from_bytes(wav_header[40:44], "little"),
        )

    def test_streamer_does_not_expose_synthetic_startup_silence(self):
        self.assertFalse(hasattr(self.module, "STARTUP_SILENCE_BYTES"))

    def test_kodi_chunk_size_uses_filecache_setting_before_legacy_name(self):
        calls = []

        def execute_jsonrpc(payload):
            setting = json.loads(payload)["params"]["setting"]
            calls.append(setting)
            if setting == "filecache.chunksize":
                return '{"result": {"value": 262144}}'
            return '{"result": {"value": 65536}}'

        sys.modules["xbmc"].executeJSONRPC = execute_jsonrpc

        self.assertEqual(262144, self.module._get_kodi_chunk_size())
        self.assertEqual(["filecache.chunksize"], calls)

    def test_kodi_chunk_size_falls_back_to_legacy_setting_name(self):
        calls = []

        def execute_jsonrpc(payload):
            setting = json.loads(payload)["params"]["setting"]
            calls.append(setting)
            if setting == "filecache.chunksize":
                raise RuntimeError("setting unavailable")
            return '{"result": {"value": 131072}}'

        sys.modules["xbmc"].executeJSONRPC = execute_jsonrpc

        self.assertEqual(131072, self.module._get_kodi_chunk_size())
        self.assertEqual(["filecache.chunksize", "cache.chunksize"], calls)

    def test_spotty_pipes_stderr_only_for_single_track_downloads(self):
        spec = importlib.util.spec_from_file_location(
            "spotty_runtime_test", os.path.join(LIB_DIR, "spotty.py")
        )
        spotty_runtime = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(spotty_runtime)
        calls = []
        original_popen = spotty_runtime.subprocess.Popen
        spotty_runtime.subprocess.Popen = lambda args, **kwargs: calls.append(kwargs) or object()
        try:
            spotty = spotty_runtime.Spotty()
            spotty.set_spotty_path("spotty")
            spotty.run_spotty(["--zeroconf-port", "10001"])
            spotty.run_spotty(["--single-track", "spotify:track:test"])
        finally:
            spotty_runtime.subprocess.Popen = original_popen

        self.assertIs(subprocess.DEVNULL, calls[0]["stderr"])
        self.assertIs(subprocess.PIPE, calls[1]["stderr"])

    def _seek_start_byte(self, range_begin, written, has_file_store=True, finished=False):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 600)
        existing = types.SimpleNamespace(
            cond=threading.Condition(), start_byte=0, written_bytes=written,
            is_finished=finished, error=False, aborted=False,
            _file_store=object() if has_file_store else None,
        )
        original = FakeSpottyCacheManager.find_best_downloader
        FakeSpottyCacheManager.find_best_downloader = classmethod(lambda cls, *a, **k: existing)
        FakeSpottyCacheManager.calls = []
        FakeSpottyCacheManager.downloader = existing
        try:
            streamer._get_or_start_downloader(streamer.get_stream_spec(), range_begin)
        finally:
            FakeSpottyCacheManager.find_best_downloader = original
        return FakeSpottyCacheManager.calls[-1]["start_byte"]

    def test_forward_seek_reuses_file_store_only_within_four_mib_of_written(self):
        mib = 1024 * 1024
        written = 10 * mib
        # Any seek inside the written bytes reuses the downloader.
        self.assertEqual(0, self._seek_start_byte(5 * mib, written))
        self.assertEqual(0, self._seek_start_byte(written, written))
        self.assertEqual(0, self._seek_start_byte(written + 4 * mib, written))
        # A gap past 4 MiB starts a new downloader at the seek target.
        self.assertEqual(written + 5 * mib, self._seek_start_byte(written + 5 * mib, written))
        self.assertEqual(written + 60 * mib, self._seek_start_byte(written + 60 * mib, written))
        # A finished downloader holds every byte.
        self.assertEqual(0, self._seek_start_byte(written + 60 * mib, written, finished=True))
        # The RAM-only buffer keeps the 2 MiB window.
        self.assertEqual(written + 3 * mib, self._seek_start_byte(written + 3 * mib, written, False))

    def test_from_start_request_primes_real_pcm_before_first_chunk(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(wav_header)
        FakeSpottyCacheManager.downloader = downloader

        generator = streamer.send_part_audio_stream(65536, 0)
        try:
            first_chunk = next(generator)
        finally:
            generator.close()

        self.assertGreaterEqual(len(first_chunk), len(wav_header))
        self.assertEqual(
            len(wav_header) + 4,
            max(downloader.wait_targets),
        )

    def test_startup_requires_complete_requested_real_pcm_frame(self):
        # A byte count alone cannot prove the requested PCM frame exists.
        cases = (
            (0, 0, 0, False),
            (0, 0, 1, False),
            (20, 0, 2, False),
            (44, 0, 3, False),
            (0, 0, 4, True),
            (20, 0, 4, True),
            (44, 0, 4, True),
            (47, 0, 4, True),
            (48, 0, 4, False),
            (48, 0, 7, False),
            (48, 0, 8, True),
            (46, 46, 5, False),
            (46, 46, 6, True),
            (176040, 176040, 4, True),
            (44, 48, 4, False),
            (0, 48, 4, False),
            (176443, 0, 176399, False),
            (176443, 0, 176400, True),
        )
        self.addCleanup(setattr, self.module, "STARTUP_REAL_PCM_WAIT_SECONDS",
                        self.module.STARTUP_REAL_PCM_WAIT_SECONDS)
        self.module.STARTUP_REAL_PCM_WAIT_SECONDS = 0.002
        for finished in (False, True):
            for begin, start, real_count, expected in cases:
                for body in (False, True):
                    with self.subTest(
                        finished=finished, begin=begin, start=start,
                        real_count=real_count, body=body,
                    ):
                        streamer = self.module.SpottyAudioStreamer(object())
                        streamer.set_track("frame-track", 1)
                        header = streamer.get_stream_spec().wav_header
                        prefix = header[start:] if start < 44 else b""
                        pcm = bytes(range(256)) * (real_count // 256)
                        pcm += bytes(range(real_count % 256))
                        downloader = FakeDownloader(prefix, pcm, auto_fill=False)
                        downloader.start_byte = start
                        downloader.real_pcm_bytes = real_count
                        downloader.is_finished = finished
                        FakeSpottyCacheManager.downloader = downloader
                        if body:
                            size = 4 if begin < 44 else 1
                            payload = b"".join(streamer.send_part_audio_stream(size, begin))
                            expected_bytes = (prefix + pcm)[
                                begin - start:begin - start + size
                            ]
                            self.assertEqual(expected_bytes if expected else b"", payload)
                        else:
                            self.assertEqual(expected, streamer.prepare_part_audio_stream(begin))

    def test_explicit_zero_pcm_rejects_large_synthetic_buffer(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("gap-track", 180)
        header = streamer.get_stream_spec().wav_header
        downloader = FakeDownloader(header, bytes(600000), auto_fill=False)
        downloader.real_pcm_bytes = 0
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        self.assertFalse(streamer.prepare_part_audio_stream(44))
        self.assertEqual(b"", b"".join(streamer.send_part_audio_stream(4, 44)))

    def test_buffered_pcm_cannot_validate_stale_or_failed_startup(self):
        for state in ("stale", "aborted", "error"):
            with self.subTest(state=state):
                streamer = self.module.SpottyAudioStreamer(object())
                streamer.set_track("old-track", 10)
                spec = streamer.get_stream_spec()
                downloader = FakeDownloader(spec.wav_header, bytes(600000), auto_fill=False)
                downloader.real_pcm_bytes = 600000
                if state == "stale":
                    streamer.terminate_stream()
                else:
                    setattr(downloader, state, True)
                self.assertFalse(
                    streamer._prime_startup_real_pcm(
                        downloader, 0, spec.wav_header, spec.track_length,
                        0, spec.track_id,
                    )
                )

    def test_clean_short_complete_pcm_preserves_bounded_tail_padding(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("short-track", 1)
        spec = streamer.get_stream_spec()
        downloader = FakeDownloader(spec.wav_header, b"\x01\x02\x03\x04", auto_fill=False)
        downloader.real_pcm_bytes = 4
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        self.assertTrue(streamer.prepare_part_audio_stream(0))
        payload = b"".join(streamer.send_part_audio_stream(spec.track_length, 0))
        self.assertEqual(spec.wav_header + b"\x01\x02\x03\x04" + bytes(176396), payload)

    def test_clean_finished_padding_requires_aligned_frame_and_available_bytes(self):
        for start, real_count, available, expected in (
            (0, 0, True, False), (0, 1, True, False),
            (0, 2, True, False), (0, 3, True, False),
            (0, 4, True, True), (46, 5, True, False),
            (46, 6, True, True), (46, 6, False, False),
        ):
            with self.subTest(start=start, real_count=real_count, available=available):
                streamer = self.module.SpottyAudioStreamer(object())
                streamer.set_track("padded-track", 1)
                spec = streamer.get_stream_spec()
                prefix = spec.wav_header[start:] if start < 44 else b""
                downloader = FakeDownloader(prefix, bytes(real_count), auto_fill=False)
                downloader.start_byte = start
                downloader.real_pcm_bytes = real_count
                downloader.is_finished = True
                if available:
                    downloader._buffer.extend(bytes(spec.track_length - start - downloader.written_bytes))
                    downloader.written_bytes = len(downloader._buffer)
                FakeSpottyCacheManager.downloader = downloader
                self.assertEqual(expected, streamer.prepare_part_audio_stream(100))
                if real_count >= (6 if start == 46 else 4):
                    self.assertFalse(downloader.aborted)

    def test_finished_padding_cannot_validate_failed_stale_or_invalid_range(self):
        for state in ("aborted", "error", "stale", "past-end", "starts-after-request"):
            with self.subTest(state=state):
                streamer = self.module.SpottyAudioStreamer(object())
                streamer.set_track("padded-track", 1)
                spec = streamer.get_stream_spec()
                downloader = FakeDownloader(spec.wav_header, bytes(spec.track_length - 44), auto_fill=False)
                downloader.real_pcm_bytes = 4
                downloader.is_finished = True
                begin = 100
                if state == "stale":
                    streamer.terminate_stream()
                elif state == "past-end":
                    begin = spec.track_length
                elif state == "starts-after-request":
                    downloader.start_byte = 104
                else:
                    setattr(downloader, state, True)
                self.assertFalse(streamer._prime_startup_real_pcm(
                    downloader, begin, spec.wav_header, spec.track_length, 0, spec.track_id))

    def test_superseded_startup_preserves_downloader_reused_by_live_generation(self):
        for body in (False, True):
            with self.subTest(body=body):
                streamer = self.module.SpottyAudioStreamer(object())
                streamer.set_track("replay-track", 1)
                spec = streamer.get_stream_spec()
                downloader = FakeDownloader(spec.wav_header, b"abcd", auto_fill=False)
                downloader.real_pcm_bytes = 4
                FakeSpottyCacheManager.downloader = downloader
                waiting, resume = threading.Event(), threading.Event()
                results = []

                def wait_for_real_pcm(*args, **kwargs):
                    waiting.set()
                    resume.wait(2)

                downloader.wait_for_real_pcm = wait_for_real_pcm

                def old_request():
                    if body:
                        results.append(b"".join(streamer.send_part_audio_stream(4, 48)))
                    else:
                        results.append(streamer.prepare_part_audio_stream(48))

                worker = threading.Thread(target=old_request)
                worker.start()
                try:
                    self.assertTrue(waiting.wait(1))
                    streamer.terminate_stream()
                    self.assertTrue(streamer.prepare_part_audio_stream(44))
                    resume.set()
                    worker.join(2)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual([b"" if body else False], results)
                    self.assertFalse(downloader.aborted)
                    self.assertEqual(b"abcd", b"".join(streamer.send_part_audio_stream(4, 44)))
                finally:
                    resume.set()
                    worker.join(2)

    def test_delayed_generator_keeps_original_track_spec_during_natural_handoff(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("first-track", 180)
        first_header, _ = self.module.create_wav_header_for_duration(180)
        FakeSpottyCacheManager.downloader = FakeDownloader(first_header)
        FakeSpottyCacheManager.calls = []

        generator = streamer.send_part_audio_stream(65536, 0)
        streamer.set_track("second-track", 200)
        try:
            self.assertTrue(next(generator))
        finally:
            generator.close()

        self.assertEqual("first-track", FakeSpottyCacheManager.calls[-1]["track_id"])

    def test_delayed_generator_stops_before_cache_after_termination(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("first-track", 180)
        first_header, _ = self.module.create_wav_header_for_duration(180)
        FakeSpottyCacheManager.downloader = FakeDownloader(first_header)
        FakeSpottyCacheManager.calls = []

        generator = streamer.send_part_audio_stream(65536, 0)
        streamer.terminate_stream()
        streamer.set_track("second-track", 200)
        try:
            with self.assertRaises(StopIteration):
                next(generator)
        finally:
            generator.close()

        self.assertEqual([], FakeSpottyCacheManager.calls)

    def test_from_start_request_does_not_release_header_only_after_downloader_error(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(wav_header)
        downloader.error = True
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        generator = streamer.send_part_audio_stream(
            len(wav_header),
            0,
        )
        try:
            with self.assertRaises(StopIteration):
                next(generator)
        finally:
            generator.close()

    def test_prepare_from_start_rejects_downloader_error_before_real_pcm(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(wav_header)
        downloader.error = True
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        self.assertFalse(streamer.prepare_part_audio_stream(0))
        self.assertTrue(downloader.aborted)

    def test_startup_failure_warning_names_the_downloader_state(self):
        """A 503 skip chain at default log level must show why startup failed."""
        logs = []
        self.module.log_msg = lambda msg, level=0, *args, **kwargs: logs.append((level, str(msg)))
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(wav_header)
        downloader.error = True
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        self.assertFalse(streamer.prepare_part_audio_stream(0))

        warnings = [msg for level, msg in logs if level == self.module.LOGWARNING]
        self.assertEqual(1, len(warnings), logs)
        for detail in ("track-1", "error=True", "aborted=False", "superseded=False"):
            self.assertIn(detail, warnings[0])

    def test_prepare_from_start_rejects_finished_downloader_before_real_pcm(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(
            wav_header,
            auto_fill=False,
        )
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        self.assertFalse(streamer.prepare_part_audio_stream(0))
        self.assertTrue(downloader.aborted)

    def test_prepare_from_start_waits_after_prior_termination(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        streamer.terminate_stream()
        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(wav_header, auto_fill=True)
        FakeSpottyCacheManager.downloader = downloader

        self.assertTrue(streamer.prepare_part_audio_stream(0))
        self.assertTrue(downloader.wait_targets)

    def test_prepare_timeout_rejects_live_header_only_downloader(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(
            wav_header,
            auto_fill=False,
        )
        FakeSpottyCacheManager.downloader = downloader
        original_timeout = self.module.STARTUP_REAL_PCM_WAIT_SECONDS
        self.module.STARTUP_REAL_PCM_WAIT_SECONDS = 0.01
        try:
            self.assertFalse(streamer.prepare_part_audio_stream(0))
        finally:
            self.module.STARTUP_REAL_PCM_WAIT_SECONDS = original_timeout

        self.assertTrue(downloader.aborted)

    def test_early_pcm_range_rejects_live_header_only_downloader(self):
        original_timeout = self.module.STARTUP_REAL_PCM_WAIT_SECONDS
        self.module.STARTUP_REAL_PCM_WAIT_SECONDS = 0.01
        try:
            for range_begin in (45, 256):
                with self.subTest(range_begin=range_begin):
                    streamer = self.module.SpottyAudioStreamer(object())
                    streamer.set_track("track-1", 180)
                    wav_header, _ = self.module.create_wav_header_for_duration(180)
                    downloader = FakeDownloader(
                        wav_header,
                        auto_fill=False,
                    )
                    FakeSpottyCacheManager.downloader = downloader

                    self.assertFalse(streamer.prepare_part_audio_stream(range_begin))
                    self.assertTrue(downloader.aborted)
        finally:
            self.module.STARTUP_REAL_PCM_WAIT_SECONDS = original_timeout

    def test_pcm_boundary_requires_real_pcm(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("water-flow", 224)
        wav_header, _ = self.module.create_wav_header_for_duration(224)
        downloader = FakeDownloader(
            wav_header,
            auto_fill=False,
        )
        downloader.error = True
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader
        live_boundary = len(wav_header)

        self.assertEqual(44, live_boundary)
        self.assertFalse(streamer.prepare_part_audio_stream(live_boundary))
        self.assertTrue(downloader.aborted)

    def test_finished_short_downloader_does_not_pad_large_silent_tail(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        real_pcm = bytes(128 * 1024)
        downloader = FakeDownloader(
            wav_header,
            real_pcm,
            auto_fill=False,
        )
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        range_begin = len(wav_header)
        payload = b"".join(streamer.send_part_audio_stream(track_length - range_begin, range_begin))

        self.assertEqual(real_pcm, payload)

    def test_seek_range_to_end_does_not_mark_track_finished(self):
        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        finished = []
        streamer.set_notify_track_finished(lambda track_id: finished.append(track_id))
        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        range_begin = track_length - 65536
        downloader = FakeDownloader(b"", bytes(65536), auto_fill=False)
        downloader.start_byte = range_begin
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader

        payload = b"".join(streamer.send_part_audio_stream(65536, range_begin))

        self.assertEqual(65536, len(payload))
        self.assertEqual([], finished)

    def test_generator_stops_when_downloader_aborted_without_data(self):
        class AbortWhileWaitingDownloader(FakeDownloader):
            def wait_for_bytes(self, target_bytes, timeout=None, cancelled=None):
                self.wait_targets.append(target_bytes)
                if self.written_bytes < target_bytes:
                    # The real wait_for_bytes() returns immediately once
                    # aborted, so a missing aborted check would spin forever.
                    self.aborted = True
                return False

        streamer = self.module.SpottyAudioStreamer(object())
        streamer.set_track("track-1", 180)
        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        pcm = bytes(range(256)) * (2 * 1024 * 1024 // 256)
        downloader = AbortWhileWaitingDownloader(wav_header, pcm, auto_fill=False)
        FakeSpottyCacheManager.downloader = downloader

        chunks = []
        generator = streamer.send_part_audio_stream(track_length, 0)

        def consume():
            for chunk in generator:
                chunks.append(chunk)

        consumer = threading.Thread(target=consume, daemon=True)
        consumer.start()
        consumer.join(timeout=3.0)
        alive = consumer.is_alive()
        if alive:
            streamer.terminate_stream()
            consumer.join(timeout=1.0)

        self.assertFalse(alive, "generator kept spinning on an aborted downloader")
        self.assertTrue(downloader.aborted)
        self.assertEqual(wav_header + pcm, b"".join(chunks))
        self.assertEqual({}, downloader._consumer_positions)
        self.assertEqual(1, FakeSpottyCacheManager.budget_calls)

    def test_downloader_seeds_only_wav_header(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        downloader = spotty_cache.SpottyDownloader(
            spotty=object(),
            track_id="track-1",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="auto",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        downloader._download_loop = lambda: None

        downloader.start()

        self.assertEqual(len(wav_header), downloader.written_bytes)
        self.assertEqual(wav_header, bytes(downloader._buffer))

        pcm_downloader = spotty_cache.SpottyDownloader(
            spotty=object(),
            track_id="track-1",
            duration_sec=180,
            start_byte=len(wav_header),
            bitrate="320",
            normalization="auto",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        pcm_downloader._download_loop = lambda: None
        pcm_downloader.start()

        self.assertEqual(0, pcm_downloader.written_bytes)
        self.assertEqual(b"", bytes(pcm_downloader._buffer))

    def test_downloader_maps_http_ranges_directly_to_pcm_offsets(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        cases = (
            (0, None, 0),
            (len(wav_header), None, 0),
            (len(wav_header) + self.module._PCM_BYTES_PER_SEC + 123, "1", 123),
            # This was the end of the removed two-second prefix. It is now an
            # ordinary byte range pointing exactly two seconds into real PCM.
            (352844, "2", 0),
        )

        for range_begin, expected_start_position, expected_skip in cases:
            with self.subTest(range_begin=range_begin):
                downloader = spotty_cache.SpottyDownloader(
                    spotty=object(),
                    track_id="track-1",
                    duration_sec=180,
                    start_byte=range_begin,
                    bitrate="320",
                    normalization="off",
                    volume=35,
                    wav_header=wav_header,
                    track_length=track_length,
                )

                args, pcm_skip = downloader._build_args()
                self.assertNotIn("--ap-port", args)

                if expected_start_position is None:
                    self.assertNotIn("--start-position", args)
                else:
                    self.assertEqual(
                        expected_start_position,
                        args[args.index("--start-position") + 1],
                    )
                self.assertEqual(expected_skip, pcm_skip)

    def test_trim_head_reclaims_consumed_bytes_without_blocking(self):
        """_trim_head_locked releases consumed bytes; writer never stalls."""
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        dl = spotty_cache.SpottyDownloader(
            spotty=object(),
            track_id="t1",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        dl._download_loop = lambda: None
        dl.start()

        pcm = bytes(dl._TRIM_RETAIN_BYTES + 2 * 1024 * 1024)
        with dl.cond:
            dl._buffer.extend(pcm)
            dl.written_bytes += len(pcm)

        with dl.cond:
            dl._consumed_pos = dl.written_bytes
            dl._trim_head_locked()

        # Everything consumed is reclaimed except the retained history.
        self.assertEqual(dl.written_bytes - dl._TRIM_RETAIN_BYTES, dl._trim_offset)
        self.assertEqual(dl._TRIM_RETAIN_BYTES, len(dl._buffer))

    def test_trim_head_preserves_unconsumed_bytes(self):
        """_trim_head_locked must not drop bytes the consumer hasn't read."""
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        dl = spotty_cache.SpottyDownloader(
            spotty=object(),
            track_id="t1",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        dl._download_loop = lambda: None
        dl.start()

        pcm = bytes(3 * 1024 * 1024)
        with dl.cond:
            dl._buffer.extend(pcm)
            dl.written_bytes += len(pcm)
            dl._trim_head_locked()

        self.assertEqual(dl._trim_offset, 0)
        self.assertEqual(len(dl._buffer), len(wav_header) + 3 * 1024 * 1024)

    def test_trim_head_uses_slowest_active_consumer(self):
        """One fast range reader must not trim bytes a slower reader still needs."""
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        dl = spotty_cache.SpottyDownloader(
            spotty=object(),
            track_id="t1",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        dl._download_loop = lambda: None
        dl.start()

        retain = dl._TRIM_RETAIN_BYTES
        slow_reader_pos = retain + 1536 * 1024
        fast_reader_pos = retain + 3 * 1024 * 1024
        with dl.cond:
            dl._buffer.extend(bytes(retain + 4 * 1024 * 1024))
            dl.written_bytes += retain + 4 * 1024 * 1024
            dl._consumer_positions = {1: slow_reader_pos, 2: fast_reader_pos}
            dl._consumed_pos = fast_reader_pos
            dl._trim_head_locked()

        self.assertEqual(slow_reader_pos - retain, dl._trim_offset)

    def test_trim_head_does_not_overflow_drop_active_reader_bytes(self):
        """The unread-tail cap must not discard bytes from an active reader."""
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        dl = spotty_cache.SpottyDownloader(
            spotty=object(),
            track_id="t1",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        dl._download_loop = lambda: None
        dl.start()

        with dl.cond:
            dl._buffer.extend(bytes(dl._MAX_UNREAD_TAIL_BYTES + 1024 * 1024))
            dl.written_bytes += dl._MAX_UNREAD_TAIL_BYTES + 1024 * 1024
            before = len(dl._buffer)
            dl._consumer_positions = {1: 0}
            dl._trim_head_locked()

        self.assertEqual(0, dl._trim_offset)
        self.assertEqual(before, len(dl._buffer))

    def test_find_best_downloader_skips_trimmed_positions(self):
        """A downloader that has trimmed past request_byte is not selected."""
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        dl = spotty_cache.SpottyDownloader(
            spotty=FakeSpotty([]),
            track_id="t1",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        dl._download_loop = lambda: None
        dl.start()

        written = dl._TRIM_RETAIN_BYTES + 2 * 1024 * 1024
        with dl.cond:
            dl._buffer.extend(bytes(written))
            dl.written_bytes += written
            dl.real_pcm_bytes = written
            dl.last_progress_monotonic = time.monotonic()
            dl._consumed_pos = dl.written_bytes
            dl._trim_head_locked()

        self.assertGreater(dl._trim_offset, 0)

        mgr = spotty_cache.SpottyCacheManager
        mgr._instances[("t1", 0)] = dl
        mgr._current_key = ("t1", 0)
        try:
            self.assertIsNone(mgr.find_best_downloader("t1", 0))
            self.assertIsNone(mgr.find_best_downloader("t1", 100))
            self.assertIs(dl, mgr.find_active_downloader("t1"))
        finally:
            mgr._instances.clear()
            mgr._current_key = None

    def test_find_best_downloader_prefers_written_coverage_over_later_start(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(600)

        def make(start_byte, written):
            dl = spotty_cache.SpottyDownloader(
                spotty=FakeSpotty([]), track_id="t1", duration_sec=600, start_byte=start_byte,
                bitrate="320", normalization="off", volume=35,
                wav_header=wav_header, track_length=track_length,
            )
            dl._download_loop = lambda: None
            dl.start()
            with dl.cond:
                dl.written_bytes = written
                dl.real_pcm_bytes = written
                dl.last_progress_monotonic = time.monotonic()
            return dl

        mib = 1024 * 1024
        early = make(0, 40 * mib)
        late = make(30 * mib, 1 * mib)
        mgr = spotty_cache.SpottyCacheManager
        mgr._instances[("t1", 0)] = early
        mgr._instances[("t1", 30 * mib)] = late
        mgr._current_key = ("t1", 0)
        try:
            # late starts closer but holds only 31 MiB; early already holds 35 MiB.
            self.assertIs(early, mgr.find_best_downloader("t1", 35 * mib))
            # Both hold 30.5 MiB: the later start wins.
            self.assertIs(late, mgr.find_best_downloader("t1", 30 * mib + mib // 2))
            # Neither holds 50 MiB: the smaller gap past the written bytes wins.
            self.assertIs(early, mgr.find_best_downloader("t1", 50 * mib))
            late.written_bytes = 15 * mib
            self.assertIs(late, mgr.find_best_downloader("t1", 50 * mib))
        finally:
            mgr._instances.clear()
            mgr._current_key = None

    def test_verified_terminal_classifier_seam_stops_first_attempt(self):
        from unittest.mock import patch
        sys.modules.pop("spotty_cache", None)
        import spotty_cache
        header, length = self.module.create_wav_header_for_duration(1)
        for cause in ("auth", "premium"):
            spotty = FakeSpotty([b"", bytes(length)])
            with patch.object(spotty_cache, "_classify_spotty_failure", return_value=cause):
                downloader = spotty_cache.SpottyDownloader(
                    spotty, "t1", 1, 0, "320", "off", 35, header, length)
                downloader.start()
                downloader.thread.join(timeout=2)
            self.assertFalse(downloader.thread.is_alive())
            self.assertEqual(1, len(spotty.calls))
            self.assertTrue(downloader.error)
            self.assertEqual(cause, downloader.failure_cause)

    def test_terminal_cause_survives_failed_startup_cleanup(self):
        from unittest.mock import patch
        sys.modules.pop("spotty_cache", None)
        import spotty_cache
        header, length = self.module.create_wav_header_for_duration(1)
        downloader = spotty_cache.SpottyDownloader(
            FakeSpotty([]), "t1", 1, 0, "320", "off", 35, header, length)
        downloader.error = True
        downloader.failure_cause = "auth"
        downloader.cleanup()
        with patch.object(spotty_cache.SpottyCacheManager, "_instances", {("t1", 0): downloader}):
            self.assertEqual("auth", spotty_cache.SpottyCacheManager.get_failure_cause("t1"))
            self.assertIsNone(spotty_cache.SpottyCacheManager.get_failure_cause("other"))

    def test_failure_lookup_ignores_older_seek_after_downloader_replacement(self):
        from unittest.mock import patch
        sys.modules.pop("spotty_cache", None)
        import spotty_cache
        header, length = self.module.create_wav_header_for_duration(1)
        old = spotty_cache.SpottyDownloader(FakeSpotty([]), "t1", 1, 44, "320", "off", 35, header, length)
        old.error = True
        old.failure_cause = "auth"
        new = spotty_cache.SpottyDownloader(FakeSpotty([]), "t1", 1, 0, "320", "off", 35, header, length)
        # Replacement at byte zero retains the dictionary's earlier key position.
        with patch.object(spotty_cache.SpottyCacheManager, "_instances", {("t1", 0): new, ("t1", 44): old}):
            self.assertIsNone(spotty_cache.SpottyCacheManager.get_failure_cause("t1"))

    def test_unknown_diagnostic_keeps_bounded_recovery(self):
        from unittest.mock import patch
        sys.modules.pop("spotty_cache", None)
        import spotty_cache
        self.assertIsNone(spotty_cache._classify_spotty_failure("unverified diagnostic"))
        header, length = self.module.create_wav_header_for_duration(1)
        spotty = FakeSpotty([b"", bytes(length - len(header))])
        with patch.object(spotty_cache.SpottyDownloader, "_KEY_DENIED_RETRY_DELAY", 0):
            downloader = spotty_cache.SpottyDownloader(
                spotty, "t1", 1, 0, "320", "off", 35, header, length)
            downloader.start()
            downloader.thread.join(timeout=2)
        self.assertFalse(downloader.thread.is_alive())
        self.assertEqual(2, len(spotty.calls))
        self.assertFalse(downloader.error)

    def test_downloader_marks_large_clean_short_finish_as_error(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        original_retries = spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES
        spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES = 0
        try:
            downloader = spotty_cache.SpottyDownloader(
                spotty=FakeSpotty([bytes(128 * 1024)]),
                track_id="t1",
                duration_sec=180,
                start_byte=0,
                bitrate="320",
                normalization="off",
                volume=35,
                wav_header=wav_header,
                track_length=track_length,
            )
            downloader.start()
            downloader.thread.join(timeout=2.0)

            self.assertTrue(downloader.error)
            self.assertLess(downloader.written_bytes, track_length)
        finally:
            spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES = original_retries

    def test_watchdog_kills_blocking_stdout_and_retry_recovers_with_real_pcm(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(1)
        blocking = BlockingProcess(
            b'Authorization: Bearer super-secret\n{"access_token":"json-secret"}\n'
            b"Authorization: Basic YmFzaWMtc2VjcmV0\n"
            b"auth_data: [97, 117, 116, 104, 45, 115, 101, 99, 114, 101, 116]\n"
            b"Cookie: sp_dc=cookie-secret\n"
            b"cdn stalled before audio\n",
            diagnostic_chunk_size=5,
        )
        recovered = FakeProcess(bytes(spotty_cache.PCM_BYTES_PER_SEC))
        spotty = SequenceSpotty([blocking, recovered])
        logs = []
        original_log = spotty_cache.log_msg
        original_first_timeout = spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS
        original_poll = spotty_cache._WATCHDOG_POLL_SECONDS
        original_delays = spotty_cache.SpottyDownloader._RETRY_DELAYS
        spotty_cache.log_msg = lambda message, *args, **kwargs: logs.append(str(message))
        spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS = 0.03
        spotty_cache._WATCHDOG_POLL_SECONDS = 0.005
        spotty_cache.SpottyDownloader._RETRY_DELAYS = [0.0, 0.0, 0.0]
        try:
            downloader = spotty_cache.SpottyDownloader(
                spotty=spotty,
                track_id="watchdog-track",
                duration_sec=1,
                start_byte=0,
                bitrate="320",
                normalization="off",
                volume=35,
                wav_header=wav_header,
                track_length=track_length,
            )
            downloader.start()
            downloader.thread.join(timeout=1.0)

            self.assertFalse(downloader.thread.is_alive())
            self.assertTrue(downloader.is_finished)
            self.assertFalse(downloader.error)
            self.assertTrue(downloader.has_real_pcm())
            self.assertTrue(downloader.has_recent_progress(1.0))
            self.assertEqual(spotty_cache.PCM_BYTES_PER_SEC, downloader.real_pcm_bytes)
            self.assertIsNotNone(downloader.first_real_pcm_monotonic)
            self.assertIsNotNone(downloader.last_progress_monotonic)
            self.assertGreaterEqual(blocking.kill_calls, 1)
            self.assertEqual(2, len(spotty.calls))
            joined_logs = "\n".join(logs)
            self.assertIn("cdn stalled before audio", joined_logs)
            self.assertIn("<redacted>", joined_logs)
            self.assertNotIn("super-secret", joined_logs)
            self.assertNotIn("json-secret", joined_logs)
            self.assertNotIn("YmFzaWMtc2VjcmV0", joined_logs)
            self.assertNotIn("97, 117, 116", joined_logs)
            self.assertNotIn("cookie-secret", joined_logs)
        finally:
            spotty_cache.log_msg = original_log
            spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS = original_first_timeout
            spotty_cache._WATCHDOG_POLL_SECONDS = original_poll
            spotty_cache.SpottyDownloader._RETRY_DELAYS = original_delays

    def test_abort_interrupts_blocking_stdout_promptly(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        blocking = BlockingProcess()
        downloader = spotty_cache.SpottyDownloader(
            spotty=SequenceSpotty([blocking]),
            track_id="abort-track",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        downloader.start()
        deadline = time.monotonic() + 0.5
        while downloader.process is None and time.monotonic() < deadline:
            time.sleep(0.005)

        started = time.monotonic()
        downloader.abort()
        downloader.thread.join(timeout=0.5)

        self.assertFalse(downloader.thread.is_alive())
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertGreaterEqual(blocking.kill_calls, 1)

    def test_watchdog_kills_attempt_that_stalls_after_real_pcm(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, _ = self.module.create_wav_header_for_duration(1)
        real_pcm_length = 200
        track_length = len(wav_header) + real_pcm_length
        original_retries = spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES
        original_no_progress_timeout = spotty_cache._NO_PROGRESS_TIMEOUT_SECONDS
        original_poll = spotty_cache._WATCHDOG_POLL_SECONDS
        original_delays = spotty_cache.SpottyDownloader._RETRY_DELAYS
        spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES = 1
        spotty_cache.SpottyDownloader._RETRY_DELAYS = [0.0]
        spotty_cache._NO_PROGRESS_TIMEOUT_SECONDS = 0.03
        spotty_cache._WATCHDOG_POLL_SECONDS = 0.005
        try:
            for range_begin in (0, len(wav_header)):
                with self.subTest(range_begin=range_begin):
                    first_chunk = b"a" * 100
                    blocking = ChunkThenBlockingProcess(first_chunk)
                    # The retry starts Spotty at the beginning of the requested
                    # PCM and discards exactly the 100 bytes already buffered.
                    recovered = FakeProcess(first_chunk + b"b" * 100)
                    spotty = SequenceSpotty([blocking, recovered])
                    downloader = spotty_cache.SpottyDownloader(
                        spotty=spotty,
                        track_id="midstream-stall-track",
                        duration_sec=1,
                        start_byte=range_begin,
                        bitrate="320",
                        normalization="off",
                        volume=35,
                        wav_header=wav_header,
                        track_length=track_length,
                    )
                    downloader.start()
                    downloader.thread.join(timeout=1.0)

                    self.assertFalse(downloader.thread.is_alive())
                    self.assertTrue(downloader.is_finished)
                    self.assertFalse(downloader.error)
                    self.assertEqual(2, len(spotty.calls))
                    self.assertEqual(real_pcm_length, downloader.real_pcm_bytes)
                    self.assertEqual(track_length - range_begin, downloader.written_bytes)
                    expected_prefix = wav_header if range_begin == 0 else b""
                    self.assertEqual(
                        expected_prefix + first_chunk + b"b" * 100,
                        bytes(downloader._buffer),
                    )
                    self.assertGreaterEqual(blocking.kill_calls, 1)
        finally:
            spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES = original_retries
            spotty_cache.SpottyDownloader._RETRY_DELAYS = original_delays
            spotty_cache._NO_PROGRESS_TIMEOUT_SECONDS = original_no_progress_timeout
            spotty_cache._WATCHDOG_POLL_SECONDS = original_poll

    def test_retry_waits_for_old_watchdog_before_starting_new_process(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(1)
        blocking = CoordinatedKillProcess()
        recovered = FakeProcess(bytes(spotty_cache.PCM_BYTES_PER_SEC))
        spotty = SequenceSpotty([blocking, recovered])
        original_retries = spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES
        original_first_timeout = spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS
        original_poll = spotty_cache._WATCHDOG_POLL_SECONDS
        original_delays = spotty_cache.SpottyDownloader._RETRY_DELAYS
        spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES = 1
        spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS = 0.03
        spotty_cache._WATCHDOG_POLL_SECONDS = 0.005
        spotty_cache.SpottyDownloader._RETRY_DELAYS = [0.0]
        downloader = None
        try:
            downloader = spotty_cache.SpottyDownloader(
                spotty=spotty,
                track_id="watchdog-ownership-track",
                duration_sec=1,
                start_byte=0,
                bitrate="320",
                normalization="off",
                volume=35,
                wav_header=wav_header,
                track_length=track_length,
            )
            downloader.start()
            self.assertTrue(blocking.kill_started.wait(timeout=0.5))

            # The former timed join allowed this old watchdog to survive and a
            # retry to start while it still had kill work pending.
            time.sleep(0.55)
            self.assertEqual(1, len(spotty.calls))
        finally:
            blocking.allow_kill_return.set()
            if downloader is not None:
                downloader.thread.join(timeout=1.0)
            spotty_cache.SpottyDownloader._MAX_SESSION_RETRIES = original_retries
            spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS = original_first_timeout
            spotty_cache._WATCHDOG_POLL_SECONDS = original_poll
            spotty_cache.SpottyDownloader._RETRY_DELAYS = original_delays

        self.assertFalse(downloader.thread.is_alive())
        self.assertEqual(2, len(spotty.calls))
        self.assertFalse(downloader.error)

    def test_retry_budget_leaves_recovery_window_inside_preflight_deadline(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        elapsed_before_third_attempt = (
            spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS
            + spotty_cache.SpottyDownloader._RETRY_DELAYS[0]
            + spotty_cache._FIRST_REAL_PCM_TIMEOUT_SECONDS
            + spotty_cache.SpottyDownloader._RETRY_DELAYS[1]
        )
        remaining = self.module.STARTUP_REAL_PCM_WAIT_SECONDS - elapsed_before_third_attempt

        self.assertGreaterEqual(remaining, 3.0)
        # A key denial exits about a second after launch; its single spaced
        # retry must also start well inside the window.
        denial_retry_start = 1.5 + spotty_cache.SpottyDownloader._KEY_DENIED_RETRY_DELAY
        self.assertGreaterEqual(self.module.STARTUP_REAL_PCM_WAIT_SECONDS - denial_retry_start, 3.0)

    def test_cache_start_without_abort_refuses_to_interrupt_active_downloader(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        original_downloader_class = spotty_cache.SpottyDownloader
        spotty_cache.SpottyDownloader = ManagedFakeDownloader
        ManagedFakeDownloader.created = []
        manager = spotty_cache.SpottyCacheManager
        manager._instances.clear()
        manager._current_key = None
        try:
            active = ManagedFakeDownloader(
                spotty=object(),
                track_id="current-track",
                duration_sec=180,
                start_byte=0,
                bitrate="320",
                normalization="off",
                volume=35,
                wav_header=b"0" * 44,
                track_length=1000,
            )
            manager._instances[("current-track", 0)] = active
            manager._current_key = ("current-track", 0)

            result = manager.get_or_start(
                object(),
                "next-track",
                180,
                0,
                "320",
                "off",
                35,
                b"0" * 44,
                1000,
                allow_abort_others=False,
            )

            self.assertIsNone(result)
            self.assertFalse(active.aborted)
            self.assertFalse(any(value.started for value in ManagedFakeDownloader.created[1:]))
            self.assertNotIn(("next-track", 0), manager._instances)
        finally:
            manager._instances.clear()
            manager._current_key = None
            spotty_cache.SpottyDownloader = original_downloader_class

    def test_cache_restarts_downloader_when_requested_start_was_trimmed(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        original_downloader_class = spotty_cache.SpottyDownloader
        spotty_cache.SpottyDownloader = ManagedFakeDownloader
        ManagedFakeDownloader.created = []
        manager = spotty_cache.SpottyCacheManager
        manager._instances.clear()
        manager._current_key = None
        try:
            old = ManagedFakeDownloader(
                spotty=object(),
                track_id="trimmed-track",
                duration_sec=180,
                start_byte=0,
                bitrate="320",
                normalization="off",
                volume=35,
                wav_header=b"0" * 44,
                track_length=1000,
            )
            old._trim_offset = 512
            manager._instances[("trimmed-track", 0)] = old
            manager._current_key = ("trimmed-track", 0)

            result = manager.get_or_start(
                FakeSpotty([]),
                "trimmed-track",
                180,
                0,
                "320",
                "off",
                35,
                b"0" * 44,
                1000,
            )

            self.assertIsNot(result, old)
            self.assertTrue(old.aborted)
            self.assertIs(result, manager._instances[("trimmed-track", 0)])
            self.assertTrue(result.started)
        finally:
            manager._instances.clear()
            manager._current_key = None
            spotty_cache.SpottyDownloader = original_downloader_class

    def test_cache_eviction_keeps_downloader_with_active_consumers(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        original_downloader_class = spotty_cache.SpottyDownloader
        spotty_cache.SpottyDownloader = ManagedFakeDownloader
        ManagedFakeDownloader.created = []
        manager = spotty_cache.SpottyCacheManager
        manager._instances.clear()
        manager._current_key = None
        try:

            def make_finished(track_id):
                downloader = ManagedFakeDownloader(
                    spotty=object(),
                    track_id=track_id,
                    duration_sec=180,
                    start_byte=0,
                    bitrate="320",
                    normalization="off",
                    volume=35,
                    wav_header=b"0" * 44,
                    track_length=1000,
                )
                downloader.is_finished = True
                return downloader

            active_reader = make_finished("active-reader")
            with active_reader.cond:
                active_reader._consumer_positions[1] = 0

            manager._instances[("active-reader", 0)] = active_reader
            manager._instances[("stale-1", 0)] = make_finished("stale-1")
            manager._instances[("stale-2", 0)] = make_finished("stale-2")
            manager._instances[("stale-3", 0)] = make_finished("stale-3")
            manager._current_key = ("stale-3", 0)

            manager.get_or_start(
                FakeSpotty([]),
                "new-track",
                180,
                0,
                "320",
                "off",
                35,
                b"0" * 44,
                1000,
            )

            self.assertIn(("active-reader", 0), manager._instances)
            self.assertIn(("new-track", 0), manager._instances)
            self.assertNotIn(("stale-1", 0), manager._instances)
            self.assertFalse(active_reader.aborted)
        finally:
            manager._instances.clear()
            manager._current_key = None
            spotty_cache.SpottyDownloader = original_downloader_class

    def test_cache_byte_budget_evicts_old_finished_buffers_only(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        original_downloader_class = spotty_cache.SpottyDownloader
        original_budget = spotty_cache.SpottyCacheManager._MAX_CACHE_BYTES
        spotty_cache.SpottyDownloader = ManagedFakeDownloader
        ManagedFakeDownloader.created = []
        manager = spotty_cache.SpottyCacheManager
        manager._instances.clear()
        manager._current_key = None
        manager._MAX_CACHE_BYTES = 100
        try:
            def make_downloader(track_id, size, finished):
                downloader = ManagedFakeDownloader(
                    spotty=object(),
                    track_id=track_id,
                    duration_sec=180,
                    start_byte=0,
                    bitrate="320",
                    normalization="off",
                    volume=35,
                    wav_header=b"0" * 44,
                    track_length=1000,
                )
                downloader._buffer.extend(b"x" * size)
                downloader.is_finished = finished
                return downloader

            old = make_downloader("old", 30, True)
            recent = make_downloader("recent", 30, True)
            active_reader = make_downloader("active-reader", 30, True)
            with active_reader.cond:
                active_reader._consumer_positions[1] = 0
            prebuffer = make_downloader("prebuffer", 80, True)
            manager._instances.update(
                {
                    ("old", 0): old,
                    ("recent", 0): recent,
                    ("active-reader", 0): active_reader,
                    ("prebuffer", 0): prebuffer,
                }
            )
            manager._current_key = ("prebuffer", 0)

            manager.enforce_memory_budget()

            self.assertNotIn(("old", 0), manager._instances)
            self.assertNotIn(("recent", 0), manager._instances)
            self.assertEqual(bytearray(), old._buffer)
            self.assertEqual(bytearray(), recent._buffer)
            self.assertIn(("active-reader", 0), manager._instances)
            self.assertIn(("prebuffer", 0), manager._instances)
            self.assertEqual(30, len(active_reader._buffer))
            self.assertEqual(80, len(prebuffer._buffer))
        finally:
            manager._instances.clear()
            manager._current_key = None
            manager._MAX_CACHE_BYTES = original_budget
            spotty_cache.SpottyDownloader = original_downloader_class

    def test_prebuffer_starts_cache_without_permission_to_abort_active_downloads(self):
        FakeSpottyCacheManager.calls = []
        FakeSpottyCacheManager.downloader = object()
        sys.modules.pop("prebuffer", None)
        import prebuffer

        prebuffer.SpottyCacheManager = FakeSpottyCacheManager
        manager = prebuffer.PrebufferManager(object())

        result = manager.start_prebuffer("next-track", 180)

        self.assertIs(result, FakeSpottyCacheManager.downloader)
        self.assertEqual(1, len(FakeSpottyCacheManager.calls))
        self.assertIs(False, FakeSpottyCacheManager.calls[0]["kwargs"]["allow_abort_others"])

    def test_refused_prebuffer_does_not_report_later_cache_hit(self):
        FakeSpottyCacheManager.calls = []
        FakeSpottyCacheManager.downloader = None
        sys.modules.pop("prebuffer", None)
        import prebuffer

        prebuffer.SpottyCacheManager = FakeSpottyCacheManager
        manager = prebuffer.PrebufferManager(object())

        result = manager.start_prebuffer("next-track", 180)
        prebuffer_result, has_prebuffer = manager.get_and_clear_prebuffer("next-track")

        self.assertIsNone(result)
        self.assertIsNone(prebuffer_result)
        self.assertIs(False, has_prebuffer)

    def test_empty_prebuffer_does_not_report_cache_hit(self):
        sys.modules.pop("prebuffer", None)
        import prebuffer

        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(wav_header)
        downloader.is_finished = True
        FakeSpottyCacheManager.downloader = downloader
        prebuffer.SpottyCacheManager = FakeSpottyCacheManager
        manager = prebuffer.PrebufferManager(object())

        manager.start_prebuffer("next-track", 180)
        prebuffer_result, has_prebuffer = manager.get_and_clear_prebuffer("next-track")

        self.assertIsNone(prebuffer_result)
        self.assertIs(False, has_prebuffer)
        self.assertTrue(downloader.aborted)

    def test_prebuffer_with_real_pcm_reports_cache_hit(self):
        sys.modules.pop("prebuffer", None)
        import prebuffer

        wav_header, _ = self.module.create_wav_header_for_duration(180)
        downloader = FakeDownloader(wav_header, b"real-pcm")
        downloader.real_pcm_bytes = len(b"real-pcm")
        FakeSpottyCacheManager.downloader = downloader
        prebuffer.SpottyCacheManager = FakeSpottyCacheManager
        manager = prebuffer.PrebufferManager(object())

        manager.start_prebuffer("next-track", 180)
        prebuffer_result, has_prebuffer = manager.get_and_clear_prebuffer("next-track")

        self.assertIsNotNone(prebuffer_result)
        self.assertIs(True, has_prebuffer)
        self.assertFalse(downloader.aborted)

    def test_prebuffer_checks_real_downloader_without_relocking_condition(self):
        sys.modules.pop("prebuffer", None)
        sys.modules.pop("spotty_cache", None)
        import prebuffer
        import spotty_cache

        wav_header, track_length = self.module.create_wav_header_for_duration(180)
        downloader = spotty_cache.SpottyDownloader(
            spotty=FakeSpotty([]),
            track_id="next-track",
            duration_sec=180,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        with downloader.cond:
            downloader.real_pcm_bytes = 1

        self.assertTrue(prebuffer.PrebufferManager._has_real_pcm(downloader))


class CountingFakeProcess(FakeProcess):
    def __init__(self, payload, returncode=0):
        super().__init__(payload, returncode)
        self.kill_calls = 0

    def kill(self):
        self.kill_calls += 1


class PatternSpotty:
    def get_spotty_credentials_identity(self):
        return ("fixture-account", 1)

    """Serves slices of one PCM stream, honouring --start-position like Spotty."""

    def __init__(self, pcm, limits, returncodes):
        self.pcm = pcm
        self.limits = list(limits)
        self.returncodes = list(returncodes)
        self.calls = []

    def run_spotty(self, args):
        index = len(self.calls)
        self.calls.append(list(args))
        start = 0
        if "--start-position" in args:
            start = int(args[args.index("--start-position") + 1]) * 176400
        limit = self.limits[index]
        end = len(self.pcm) if limit is None else start + limit
        return CountingFakeProcess(self.pcm[start:end], self.returncodes[index])


def _pattern_pcm(length):
    import random

    return random.Random(1234).randbytes(length)


class SpottyBackpressureTests(unittest.TestCase):
    HIGH = 128 * 1024
    LOW = 64 * 1024

    def setUp(self):
        self.module = import_streamer()
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        self.cache = spotty_cache
        self.logs = []
        spotty_cache.log_msg = lambda message, *args, **kwargs: self.logs.append(str(message))
        spotty_cache._BP_HIGH_BYTES = self.HIGH
        spotty_cache._BP_LOW_BYTES = self.LOW
        spotty_cache._WATCHDOG_POLL_SECONDS = 0.005
        spotty_cache.SpottyDownloader._RETRY_DELAYS = [0.0, 0.0, 0.0]
        self.downloaders = []

    def tearDown(self):
        for downloader in self.downloaders:
            downloader.cleanup()
            if downloader.thread is not None:
                downloader.thread.join(timeout=2.0)
        self.cache.SpottyCacheManager._instances.clear()
        self.cache.SpottyCacheManager._current_key = None
        for module_name in ("spotty_audio_streamer", "spotty_cache", "utils", "spotty", "xbmc"):
            sys.modules.pop(module_name, None)

    def _make(self, spotty, duration=2):
        wav_header, track_length = self.module.create_wav_header_for_duration(duration)
        downloader = self.cache.SpottyDownloader(
            spotty=spotty,
            track_id="bp-track",
            duration_sec=duration,
            start_byte=0,
            bitrate="320",
            normalization="off",
            volume=35,
            wav_header=wav_header,
            track_length=track_length,
        )
        self.downloaders.append(downloader)
        return downloader, wav_header, track_length

    @staticmethod
    def _wait_until(predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return predicate()

    def _wait_paused(self, downloader):
        def paused():
            with downloader.cond:
                return downloader._bp_paused

        self.assertTrue(self._wait_until(paused), "writer never paused")

    @staticmethod
    def _read_until_finished(downloader, consumer_id, timeout=3.0):
        deadline = time.monotonic() + timeout
        with downloader.cond:
            while (
                not downloader.is_finished
                and not downloader.error
                and time.monotonic() < deadline
            ):
                downloader.advance_consumer_locked(consumer_id, downloader.written_bytes)
                downloader.cond.wait(0.02)
            downloader.advance_consumer_locked(consumer_id, downloader.written_bytes)

    def test_zero_pcm_retries_once_after_spaced_wait(self):
        # Spotify limits audio keys per account: a denied start retries once,
        # after a wait, on the same access-point selection.
        _, track_length = self.module.create_wav_header_for_duration(2)
        pcm = _pattern_pcm(track_length - 44)
        cls = self.cache.SpottyDownloader
        original_delay = cls._KEY_DENIED_RETRY_DELAY
        cls._KEY_DENIED_RETRY_DELAY = 0.3
        try:
            for limits, recovered in (([0, None], True), ([0, 0, None], False)):
                with self.subTest(limits=limits):
                    spotty = PatternSpotty(pcm, limits=limits, returncodes=[0] * len(limits))
                    downloader, wav_header, track_length = self._make(spotty, duration=2)
                    downloader._consumer_positions[0] = 0
                    started = time.monotonic()
                    downloader.start()

                    self._read_until_finished(downloader, 0)
                    downloader.thread.join(timeout=2.0)

                    self.assertGreaterEqual(time.monotonic() - started, 0.3)
                    self.assertTrue(downloader.is_finished)
                    self.assertEqual(2, len(spotty.calls))
                    self.assertFalse(any("--ap-port" in call for call in spotty.calls))
                    self.assertEqual(not recovered, downloader.error)
                    if recovered:
                        self.assertEqual(wav_header + pcm, bytes(downloader._buffer))
        finally:
            cls._KEY_DENIED_RETRY_DELAY = original_delay

    def test_high_water_mark_stays_below_unread_tail_cap(self):
        sys.modules.pop("spotty_cache", None)
        import spotty_cache

        self.assertLess(spotty_cache._BP_LOW_BYTES, spotty_cache._BP_HIGH_BYTES)
        self.assertLess(
            spotty_cache._BP_HIGH_BYTES + 1024 * 1024 + 64 * 1024,
            spotty_cache.SpottyDownloader._MAX_UNREAD_TAIL_BYTES,
        )

    def test_writer_pauses_at_high_water_with_parked_reader(self):
        process = ChunkThenBlockingProcess(bytes(1024 * 1024))
        downloader, wav_header, _ = self._make(SequenceSpotty([process]), duration=30)
        downloader._consumer_positions[0] = 0
        downloader.start()

        self._wait_paused(downloader)
        time.sleep(0.1)

        self.assertTrue(downloader.thread.is_alive())
        self.assertEqual(0, process.kill_calls)
        with downloader.cond:
            self.assertGreaterEqual(downloader.written_bytes, self.HIGH)
            self.assertLessEqual(downloader.written_bytes, self.HIGH + 64 * 1024)
            self.assertFalse(downloader.is_finished)
        self.assertTrue(any("backpressure pause" in line for line in self.logs))

    def test_advancing_reader_resumes_writer_until_finished(self):
        _, track_length = self.module.create_wav_header_for_duration(2)
        pcm = _pattern_pcm(track_length - 44)
        spotty = SequenceSpotty([CountingFakeProcess(pcm)])
        downloader, wav_header, track_length = self._make(spotty, duration=2)
        downloader._consumer_positions[0] = 0
        downloader.start()

        self._wait_paused(downloader)
        self._read_until_finished(downloader, 0)
        downloader.thread.join(timeout=2.0)

        self.assertFalse(downloader.thread.is_alive())
        self.assertTrue(downloader.is_finished)
        self.assertFalse(downloader.error)
        self.assertEqual(track_length, downloader.written_bytes)
        self.assertEqual(
            (wav_header + pcm)[downloader._trim_offset :],
            bytes(downloader._buffer),
        )
        self.assertGreater(downloader._bp_paused_total, 0.0)
        self.assertEqual(1, len(spotty.calls))
        self.assertTrue(any("peak buffer MiB=" in line for line in self.logs))

    def test_watchdog_does_not_kill_backpressure_paused_attempt(self):
        self.cache._NO_PROGRESS_TIMEOUT_SECONDS = 0.05
        self.cache._FIRST_REAL_PCM_TIMEOUT_SECONDS = 0.05
        _, track_length = self.module.create_wav_header_for_duration(2)
        process = CountingFakeProcess(bytes(track_length - 44))
        spotty = SequenceSpotty([process])
        downloader, _, track_length = self._make(spotty, duration=2)
        downloader._consumer_positions[0] = 0
        downloader.start()

        self._wait_paused(downloader)
        # Pause for many no-progress timeouts.
        time.sleep(0.3)
        self.assertTrue(downloader.thread.is_alive())
        self.assertEqual(0, process.kill_calls)

        self._read_until_finished(downloader, 0)
        downloader.thread.join(timeout=2.0)

        self.assertTrue(downloader.is_finished)
        self.assertFalse(downloader.error)
        self.assertEqual(track_length, downloader.written_bytes)
        self.assertEqual(1, len(spotty.calls))
        self.assertEqual(0, process.kill_calls)

    def test_leading_reader_drives_writer_and_trim_respects_slowest(self):
        _, track_length = self.module.create_wav_header_for_duration(4)
        pcm = _pattern_pcm(track_length - 44)
        downloader, wav_header, track_length = self._make(
            SequenceSpotty([CountingFakeProcess(pcm)]), duration=4
        )
        slow_id, lead_id = 0, 1
        downloader._consumer_positions[slow_id] = 0
        downloader._consumer_positions[lead_id] = 0
        downloader.start()

        self._read_until_finished(downloader, lead_id)
        downloader.thread.join(timeout=2.0)

        self.assertTrue(downloader.is_finished)
        self.assertFalse(downloader.error)
        # The writer ran far past HIGH relative to the parked slow reader.
        self.assertEqual(track_length, downloader.written_bytes)
        self.assertGreater(track_length, 4 * self.HIGH)
        self.assertLessEqual(downloader._trim_offset, downloader._consumer_positions[slow_id])
        self.assertEqual(wav_header + pcm, bytes(downloader._buffer))

    def test_prebuffer_without_reader_pauses_with_head_intact(self):
        process = ChunkThenBlockingProcess(bytes(1024 * 1024))
        manager = self.cache.SpottyCacheManager
        manager._instances.clear()
        manager._current_key = None
        wav_header, track_length = self.module.create_wav_header_for_duration(300)

        def start():
            return manager.get_or_start(
                SequenceSpotty([process]),
                "prebuffer-track",
                300,
                0,
                "320",
                "off",
                35,
                wav_header,
                track_length,
                allow_abort_others=False,
            )

        downloader = start()
        self.downloaders.append(downloader)
        # File-backed prebuffer drains past HIGH without pausing and keeps head intact.
        self.assertTrue(
            self._wait_until(lambda: downloader.written_bytes >= len(wav_header) + 1024 * 1024)
        )

        with downloader.cond:
            self.assertEqual(0, downloader._trim_offset)
            self.assertFalse(downloader._bp_paused)
            written = downloader.written_bytes
        self.assertEqual(wav_header, downloader.read_range(0, len(wav_header)))
        self.assertEqual(min(written, 1048576), len(downloader.read_range(0, written)))
        with downloader.cond:
            self.assertGreaterEqual(downloader.written_bytes, self.HIGH)
        self.assertEqual(0, process.kill_calls)
        # An active untrimmed file-backed prebuffer is reused, not discarded/restarted.
        self.assertIs(downloader, start())
        self.assertFalse(downloader.aborted)

        # Rolling-RAM fallback without a reader still pauses at HIGH with head intact.
        ram_process = ChunkThenBlockingProcess(bytes(1024 * 1024))
        ram_downloader, _, _ = self._make(SequenceSpotty([ram_process]), duration=300)
        ram_downloader.start()
        self._wait_paused(ram_downloader)
        with ram_downloader.cond:
            self.assertEqual(0, ram_downloader._trim_offset)
            self.assertGreaterEqual(ram_downloader.written_bytes, self.HIGH)

    def test_abort_wakes_paused_writer_promptly(self):
        process = CountingFakeProcess(bytes(1024 * 1024))
        downloader, _, _ = self._make(SequenceSpotty([process]), duration=30)
        downloader._consumer_positions[0] = 0
        downloader.start()
        self._wait_paused(downloader)

        started = time.monotonic()
        downloader.abort()
        downloader.thread.join(timeout=0.5)

        self.assertFalse(downloader.thread.is_alive())
        # The paused wait polls once per second; only notify_all() is this fast.
        self.assertLess(time.monotonic() - started, 0.5)

    def test_spotty_exit_while_paused_retries_from_offset(self):
        high = 256 * 1024
        self.cache._BP_HIGH_BYTES = high
        self.cache._BP_LOW_BYTES = 128 * 1024
        self.cache._RETRY_BUDGET_RESET_BYTES = 64 * 1024
        self.cache.SpottyDownloader._MAX_SESSION_RETRIES = 1
        _, track_length = self.module.create_wav_header_for_duration(3)
        pcm = _pattern_pcm(track_length - 44)
        # Attempt 1 delivers exactly HIGH bytes then exits (rc=1) while the
        # writer is paused. Attempt 2 makes progress and fails again; only the
        # progress-based budget reset allows attempt 3 with one retry allowed.
        # Retries start one second before the resume point and align by content.
        spotty = PatternSpotty(pcm, limits=[high, 347888, None], returncodes=[1, 1, 0])
        downloader, wav_header, track_length = self._make(spotty, duration=3)
        downloader._consumer_positions[0] = 0
        downloader.start()

        self._wait_paused(downloader)
        self.assertTrue(
            self._wait_until(
                lambda: any("exited while backpressure-paused" in m for m in self.logs)
            )
        )
        self.assertEqual(1, len(spotty.calls))

        self._read_until_finished(downloader, 0)
        downloader.thread.join(timeout=2.0)

        self.assertTrue(downloader.is_finished)
        self.assertFalse(downloader.error)
        self.assertEqual(3, len(spotty.calls))
        self.assertNotIn("--start-position", spotty.calls[0])
        self.assertEqual(track_length, downloader.written_bytes)
        self.assertEqual(wav_header + pcm, bytes(downloader._buffer))

    def test_has_recent_progress_while_reader_paused(self):
        downloader, _, _ = self._make(object(), duration=30)
        downloader._download_loop = lambda: None
        downloader.start()
        with downloader.cond:
            downloader.real_pcm_bytes = 1024 * 1024
            downloader.last_progress_monotonic = time.monotonic() - 100.0
            downloader._bp_paused = True
            downloader._consumer_positions[0] = 0

        self.assertTrue(downloader.has_recent_progress(1.0))
        self.assertTrue(downloader.is_reader_paused())

        with downloader.cond:
            downloader._consumer_positions.clear()

        self.assertFalse(downloader.has_recent_progress(1.0))
        self.assertFalse(downloader.is_reader_paused())


if __name__ == "__main__":
    unittest.main()
