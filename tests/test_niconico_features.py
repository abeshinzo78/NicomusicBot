import asyncio
from collections import deque
import io
import os
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import main
import main2

BOT_MODULES = (main, main2)


@contextmanager
def env_with(**values):
    with mock.patch.dict(os.environ, values, clear=True):
        yield


def write_cookie_file(path: Path, *, user_session="session-value", domand_bid="bid-value", expires=None):
    if expires is None:
        expires = int(__import__("time").time()) + 3600
    lines = ["# Netscape HTTP Cookie File"]
    if user_session is not None:
        lines.append(f".nicovideo.jp\tTRUE\t/\tTRUE\t{expires}\tuser_session\t{user_session}")
    if domand_bid is not None:
        lines.append(f".nicovideo.jp\tTRUE\t/\tTRUE\t{expires}\tdomand_bid\t{domand_bid}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class RouteCacheMixin:
    def setUp(self):
        super().setUp()
        for mod in BOT_MODULES:
            mod._niconico_route_cache = None
            mod._niconico_route_lock = None
            mod._ffmpeg_exe_cache = None


class CookieAndProxyTests(RouteCacheMixin, unittest.TestCase):
    def test_auth_args_auto_detect_default_cookie_file(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie)
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with():
                    self.assertEqual(mod.niconico_auth_args(), ["--cookies", str(cookie)])

    def test_auth_args_use_configured_cookie_file(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "custom.txt"
                write_cookie_file(cookie)
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with(
                    NICONICO_COOKIES_FILE=str(cookie)
                ):
                    self.assertEqual(mod.niconico_auth_args(), ["--cookies", str(cookie)])

    def test_relative_cookie_path_survives_playback_cwd(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "cookies.txt"
                write_cookie_file(cookie)
                cookie.write_text(cookie.read_text().replace(".nicovideo.jp", "#HttpOnly_.nicovideo.jp"))
                with env_with(NICONICO_COOKIES_FILE=os.path.relpath(cookie)):
                    args = mod.ytdlp_common_args()
                    path = args[args.index("--cookies") + 1]
                    self.assertTrue(os.path.isabs(path))
                    self.assertEqual(Path(path), cookie)
                    self.assertIn("user_session", mod._load_niconico_cookies(path))

    def test_auth_args_ignore_missing_configured_file(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                default_cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(default_cookie)
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with(
                    NICONICO_COOKIES_FILE="does-not-exist.txt"
                ):
                    self.assertEqual(mod.niconico_auth_args(), [])

    def test_proxy_selection_ignores_ambient_proxy_by_default(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), env_with(
                HTTPS_PROXY="http://cloud-proxy.invalid:8080"
            ):
                self.assertIsNone(mod.niconico_proxy())
                self.assertEqual(mod.ytdlp_network_args(), ["--proxy", ""])
                self.assertEqual(
                    mod._niconico_proxy_attempts(),
                    [("direct", None), ("env proxy", "http://cloud-proxy.invalid:8080")],
                )

    def test_proxy_selection_prefers_niconico_proxy(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), env_with(
                NICONICO_PROXY="http://nico-proxy.example:8080",
                HTTPS_PROXY="http://cloud-proxy.invalid:8080",
            ):
                self.assertEqual(mod.niconico_proxy(), "http://nico-proxy.example:8080")
                self.assertEqual(
                    mod.ytdlp_network_args(),
                    ["--proxy", "http://nico-proxy.example:8080"],
                )
                self.assertEqual(
                    mod._niconico_proxy_attempts(),
                    [("NICONICO_PROXY", "http://nico-proxy.example:8080")],
                )

    def test_ytdlp_common_args_contains_cookie_proxy_and_update_suppression(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie)
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with(
                    NICONICO_PROXY="http://nico-proxy.example:8080"
                ):
                    self.assertEqual(
                        mod.ytdlp_common_args(),
                        [
                            "--cookies",
                            str(cookie),
                            "--proxy",
                            "http://nico-proxy.example:8080",
                            "--no-update",
                            "--socket-timeout",
                            "15",
                            "--retries",
                            "2",
                        ],
                    )


class RouteDetectionTests(RouteCacheMixin, unittest.TestCase):
    def test_direct_route_preferred_when_reachable(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), env_with(
                HTTPS_PROXY="http://platform-proxy.invalid:8080"
            ), mock.patch.object(
                mod, "_probe_niconico_proxy", mock.AsyncMock(side_effect=[True])
            ) as probe:
                route = asyncio.run(mod._ensure_niconico_route())
                self.assertIsNone(route)
                self.assertEqual(probe.await_count, 1)
                self.assertEqual(mod.ytdlp_network_args(), ["--proxy", ""])

    def test_env_proxy_route_used_when_direct_is_blocked(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), env_with(
                HTTPS_PROXY="http://platform-proxy.invalid:8080"
            ), mock.patch.object(
                mod, "_probe_niconico_proxy", mock.AsyncMock(side_effect=[False, True])
            ) as probe:
                route = asyncio.run(mod._ensure_niconico_route())
                self.assertEqual(route, "http://platform-proxy.invalid:8080")
                self.assertEqual(
                    [call.args[0] for call in probe.await_args_list],
                    [None, "http://platform-proxy.invalid:8080"],
                )
                self.assertEqual(
                    mod.ytdlp_network_args(),
                    ["--proxy", "http://platform-proxy.invalid:8080"],
                )
                self.assertEqual(
                    mod._niconico_proxy_attempts(),
                    [("env proxy", "http://platform-proxy.invalid:8080"), ("direct", None)],
                )

    def test_configured_proxy_skips_probe(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), env_with(
                NICONICO_PROXY="http://nico-proxy.example:8080"
            ), mock.patch.object(mod, "_probe_niconico_proxy", mock.AsyncMock()) as probe:
                route = asyncio.run(mod._ensure_niconico_route())
                self.assertEqual(route, "http://nico-proxy.example:8080")
                probe.assert_not_awaited()

    def test_probe_treats_http_error_status_as_unreachable(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                proxies = []

                def session_factory():
                    return FakeSession(proxies, [FakeResponse(403)])

                with mock.patch("aiohttp.ClientSession", side_effect=session_factory):
                    reachable = asyncio.run(mod._probe_niconico_proxy(None))
                self.assertFalse(reachable)


class FfmpegTests(RouteCacheMixin, unittest.TestCase):
    def test_ffmpeg_executable_prefers_explicit_path(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), env_with(
                FFMPEG_PATH="/opt/custom/ffmpeg"
            ):
                self.assertEqual(mod.ffmpeg_executable(), "/opt/custom/ffmpeg")

    def test_ffmpeg_executable_falls_back_to_imageio_when_system_missing(self):
        fake_imageio = types.SimpleNamespace(
            get_ffmpeg_exe=lambda: "/bundled/ffmpeg"
        )
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), env_with(), mock.patch.object(
                mod.shutil, "which", return_value=None
            ), mock.patch.dict(sys.modules, {"imageio_ffmpeg": fake_imageio}):
                self.assertEqual(mod.ffmpeg_executable(), "/bundled/ffmpeg")

    def test_collect_stderr_keeps_tail(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                tail = deque(maxlen=30)
                proc = types.SimpleNamespace(
                    stderr=io.BytesIO(b"ERROR: first line\nsecond line\n")
                )
                mod._collect_stderr(proc, tail)
                self.assertEqual(list(tail), ["ERROR: first line", "second line"])

    def test_collect_stderr_separates_progress_lines(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                tail = deque(maxlen=30)
                progress = {"last": ""}
                proc = types.SimpleNamespace(
                    stderr=io.BytesIO(
                        b"[download]  50.0% of ~2MiB at 10KiB/s (frag 1/43)\n"
                        b"[download] Destination: -\n"
                    )
                )
                mod._collect_stderr(proc, tail, progress)
                self.assertIn("50.0%", progress["last"])
                self.assertEqual(list(tail), ["[download] Destination: -"])

    def test_pcm_monitor_logs_peak_for_non_silent_audio(self):
        sample = (b"\x00\x10" * 1920)  # 3840 bytes of non-zero 16-bit samples
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                inner = mock.MagicMock()
                inner.read.return_value = sample
                inner.is_opus.return_value = False
                monitor = mod._PcmMonitor(inner)
                with mock.patch.object(mod.log, "info") as info:
                    for _ in range(50):
                        monitor.read()
                self.assertEqual(monitor.bytes_read, 3840 * 50)
                messages = [call.args[0] for call in info.call_args_list]
                self.assertIn("PCM 出力レベル: peak=%d (%.1f秒, %d bytes)", messages)

    def test_cleanup_legacy_fragments_removes_only_ytdlp_fragments(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                for name in ("--Frag1", "--Frag22.part", "keep.txt", "--FragX", "x--Frag1"):
                    (Path(tmp) / name).write_text("x", encoding="utf-8")
                removed = mod._cleanup_legacy_fragments(tmp)
                self.assertEqual(removed, 2)
                self.assertEqual(
                    sorted(os.listdir(tmp)),
                    sorted(["--FragX", "keep.txt", "x--Frag1"]),
                )

    def test_kill_ytdlp_removes_play_tmpdir(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                state = mod.GuildState()
                tmp = tempfile.mkdtemp(prefix="nico-test-")
                (Path(tmp) / "--Frag1").write_text("x", encoding="utf-8")
                state.play_tmpdir = tmp
                state.kill_ytdlp()
                self.assertFalse(os.path.exists(tmp))
                self.assertIsNone(state.play_tmpdir)

    def test_install_voice_diagnostics_counts_dave_packets(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                state = mod.GuildState()
                conn = types.SimpleNamespace(
                    mode="aead_xchacha20_poly1305_rtpsize",
                    can_encrypt=True,
                    dave_session=object(),
                    send_packet=mock.MagicMock(),
                )
                vc = types.SimpleNamespace(_connection=conn)
                state.voice_client = vc
                mod._install_voice_diagnostics(state)
                conn.send_packet(b"packet")
                self.assertEqual(state.send_stats["sent"], 1)
                self.assertEqual(state.send_stats["dave_packets"], 1)
                self.assertEqual(state.send_stats["plain_packets"], 0)
                self.assertEqual(conn.send_packet, state.voice_client._connection.send_packet)
                # 二重にラップしない
                wrapped = conn.send_packet
                mod._install_voice_diagnostics(state)
                self.assertIs(conn.send_packet, wrapped)

    def test_davey_version_supported_requires_0_1_7_to_0_2(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                self.assertTrue(mod._davey_version_supported("0.1.7"))
                self.assertTrue(mod._davey_version_supported("0.1.10"))
                self.assertFalse(mod._davey_version_supported("0.1.4"))
                self.assertFalse(mod._davey_version_supported("0.2.0"))
                self.assertFalse(mod._davey_version_supported("invalid"))

    def test_wait_for_dave_ready_times_out_without_can_encrypt(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                conn = types.SimpleNamespace(
                    dave_protocol_version=1,
                    can_encrypt=False,
                    dave_session=types.SimpleNamespace(ready=False),
                )
                vc = types.SimpleNamespace(_connection=conn)
                self.assertFalse(asyncio.run(mod._wait_for_dave_ready(vc, timeout=0.01)))

    def test_wait_for_dave_ready_returns_immediately_when_can_encrypt(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                conn = types.SimpleNamespace(dave_protocol_version=1, can_encrypt=True)
                vc = types.SimpleNamespace(_connection=conn)
                self.assertTrue(asyncio.run(mod._wait_for_dave_ready(vc, timeout=5.0)))


class CookieHeaderTests(RouteCacheMixin, unittest.TestCase):
    def test_cookie_header_includes_user_session_and_domand_bid(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie)
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with():
                    self.assertEqual(
                        mod._niconico_cookie_header(),
                        "user_session=session-value; domand_bid=bid-value",
                    )

    def test_cookie_header_skips_expired_and_deleted_cookies(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie, user_session="deleted", expires=1)
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with():
                    self.assertIsNone(mod._niconico_cookie_header())

    def test_cookie_header_omits_missing_domand_bid(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie, domand_bid=None)
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with():
                    self.assertEqual(
                        mod._niconico_cookie_header(), "user_session=session-value"
                    )


class FakeResponse:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return "error-body"


class FakeSession:
    def __init__(self, log, responses):
        self.log = log
        self.responses = responses

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        proxy = kwargs.get("proxy")
        self.log.append(proxy)
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class SearchAndYtdlpTests(RouteCacheMixin, unittest.TestCase):
    def test_search_falls_back_to_nvapi_after_snapshot_failure(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), mock.patch.object(
                mod, "_snapshot_search", mock.AsyncMock(return_value=None)
            ), mock.patch.object(
                mod,
                "_nvapi_search",
                mock.AsyncMock(return_value=[{"id": "sm7", "title": "fallback"}]),
            ) as nvapi:
                entries = asyncio.run(mod._search_by_tag("ボーカロイド", 5))
                self.assertEqual(entries, [{"id": "sm7", "title": "fallback"}])
                nvapi.assert_awaited_once_with("ボーカロイド", 5)

    def test_search_does_not_call_nvapi_when_snapshot_succeeds(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), mock.patch.object(
                mod,
                "_snapshot_search",
                mock.AsyncMock(return_value=[{"id": "sm1", "title": "snapshot"}]),
            ), mock.patch.object(mod, "_nvapi_search", mock.AsyncMock()) as nvapi:
                entries = asyncio.run(mod._search_by_tag("タグ", 10))
                self.assertEqual(entries, [{"id": "sm1", "title": "snapshot"}])
                nvapi.assert_not_awaited()

    def test_snapshot_search_builds_params_and_parses_entries(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                getter = mock.AsyncMock(
                    return_value=(
                        {"data": [{"contentId": "sm42", "title": "曲名"}]},
                        None,
                    )
                )
                with mock.patch.object(mod, "_niconico_get_json", getter):
                    entries = asyncio.run(mod._snapshot_search("ボカロ", 150))
                self.assertEqual(entries, [{"id": "sm42", "title": "曲名"}])
                args, kwargs = getter.await_args
                self.assertIn("snapshot.search.nicovideo.jp", args[0])
                self.assertEqual(kwargs["params"]["q"], "ボカロ")
                self.assertEqual(kwargs["params"]["targets"], "tags")
                self.assertEqual(kwargs["params"]["_limit"], 100)

    def test_nvapi_search_sends_browser_headers_and_cookie(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie)
                getter = mock.AsyncMock(
                    return_value=(
                        {"data": {"items": [{"id": "sm99", "title": "nvapi曲"}]}},
                        None,
                    )
                )
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with(), mock.patch.object(
                    mod, "_niconico_get_json", getter
                ):
                    entries = asyncio.run(mod._nvapi_search("ボカロ", 200))
                self.assertEqual(entries, [{"id": "sm99", "title": "nvapi曲"}])
                args, kwargs = getter.await_args
                self.assertIn("nvapi.nicovideo.jp/v2/search/video", args[0])
                self.assertEqual(kwargs["params"]["tag"], "ボカロ")
                self.assertEqual(kwargs["params"]["sortKey"], "registeredAt")
                self.assertEqual(kwargs["params"]["sortOrder"], "desc")
                self.assertEqual(kwargs["params"]["pageSize"], 100)
                self.assertEqual(kwargs["headers"]["X-Frontend-Id"], "6")
                self.assertIn("user_session=session-value", kwargs["headers"]["Cookie"])

    def test_niconico_get_json_tries_direct_then_ambient_proxy(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):
                proxies = []
                responses = [
                    OSError("direct connection failed"),
                    FakeResponse(200, {"ok": True}),
                ]

                def session_factory():
                    return FakeSession(proxies, responses)

                with env_with(
                    HTTPS_PROXY="http://cloud-proxy.invalid:8080"
                ), mock.patch("aiohttp.ClientSession", side_effect=session_factory):
                    data, error = asyncio.run(
                        mod._niconico_get_json(
                            "https://example.invalid/api",
                            params={},
                            headers={},
                            timeout_seconds=5,
                        )
                    )
                self.assertEqual(data, {"ok": True})
                self.assertIsNone(error)
                self.assertEqual(proxies, [None, "http://cloud-proxy.invalid:8080"])

    def test_fetch_entries_passes_cookie_and_proxy_to_both_attempts(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie)
                runner = mock.AsyncMock(
                    side_effect=[[], [{"id": "sm1", "title": "動画"}]]
                )
                with mock.patch.object(mod, "_BASE_DIR", tmp), env_with(
                    NICONICO_PROXY="http://nico-proxy.example:8080"
                ), mock.patch.object(mod, "_run_ytdlp_json", runner):
                    entries = asyncio.run(
                        mod.fetch_entries("https://www.nicovideo.jp/watch/sm1")
                    )
                self.assertEqual(entries, [{"id": "sm1", "title": "動画"}])
                self.assertEqual(runner.await_count, 2)
                for call in runner.await_args_list:
                    args = call.args[0]
                    self.assertIn("--cookies", args)
                    self.assertIn(str(cookie), args)
                    self.assertEqual(args[args.index("--proxy") + 1], "http://nico-proxy.example:8080")
                    self.assertIn("--no-update", args)
                    self.assertEqual(args[-1], "https://www.nicovideo.jp/watch/sm1")
                self.assertIn("--flat-playlist", runner.await_args_list[0].args[0])

    def test_play_next_passes_common_args_to_refetch_and_playback(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__), tempfile.TemporaryDirectory() as tmp:
                cookie = Path(tmp) / "niconico-cookies.txt"
                write_cookie_file(cookie)

                async def scenario():
                    with mock.patch.object(mod, "_BASE_DIR", tmp), env_with(
                        NICONICO_PROXY="http://nico-proxy.example:8080"
                    ), mock.patch.object(
                        mod,
                        "_run_ytdlp_json",
                        mock.AsyncMock(return_value=[{"title": "取得したタイトル"}]),
                    ) as refetch, mock.patch.object(
                        mod, "safe_send", mock.AsyncMock()
                    ), mock.patch.object(
                        mod, "ffmpeg_executable", return_value=sys.executable
                    ), mock.patch.object(
                        mod.subprocess,
                        "Popen",
                        return_value=mock.MagicMock(
                            stdout=object(),
                            stderr=io.BytesIO(b""),
                            poll=lambda: None,
                        ),
                    ) as popen, mock.patch.object(
                        mod.discord, "FFmpegPCMAudio", return_value=mock.MagicMock()
                    ) as ffmpeg_audio, mock.patch.object(
                        mod.discord,
                        "PCMVolumeTransformer",
                        return_value=mock.MagicMock(volume=1.0),
                    ):
                        state = mod.GuildState()
                        state.voice_client = mock.MagicMock()
                        state.voice_client.is_connected.return_value = True
                        state.voice_client.is_playing.return_value = False
                        channel = mock.MagicMock()
                        channel.guild.id = 123
                        mod._states[123] = state
                        try:
                            await state.queue.put({"id": "sm5", "title": "sm5"})
                            await mod.play_next(state, channel)
                            self.assertTrue(os.path.isdir(popen.call_args.kwargs["cwd"]))
                            self.assertNotEqual(
                                os.path.realpath(popen.call_args.kwargs["cwd"]),
                                os.path.realpath(tmp),
                            )
                        finally:
                            mod._states.pop(123, None)
                            state.kill_ytdlp()
                        return refetch, popen, ffmpeg_audio

                refetch, popen, ffmpeg_audio = asyncio.run(scenario())
                refetch_args = refetch.await_args.args[0]
                self.assertIn("--cookies", refetch_args)
                self.assertEqual(
                    refetch_args[refetch_args.index("--proxy") + 1],
                    "http://nico-proxy.example:8080",
                )
                cmd = popen.call_args.args[0]
                self.assertIn("--cookies", cmd)
                self.assertEqual(
                    cmd[cmd.index("--proxy") + 1], "http://nico-proxy.example:8080"
                )
                self.assertIn("--no-update", cmd)
                self.assertEqual(
                    cmd[cmd.index("--concurrent-fragments") + 1], "8"
                )
                self.assertIn("--newline", cmd)
                self.assertNotIn("--no-progress", cmd)
                self.assertEqual(popen.call_args.kwargs["stderr"], mod.subprocess.PIPE)
                self.assertEqual(
                    ffmpeg_audio.call_args.kwargs["executable"], sys.executable
                )

    def test_play_next_reports_missing_ffmpeg_without_spawning(self):
        for mod in BOT_MODULES:
            with self.subTest(mod=mod.__name__):

                async def scenario():
                    with env_with(
                        NICONICO_PROXY="http://nico-proxy.example:8080"
                    ), mock.patch.object(
                        mod, "ffmpeg_executable", return_value="/nonexistent/ffmpeg"
                    ), mock.patch.object(
                        mod, "safe_send", mock.AsyncMock()
                    ) as send, mock.patch.object(
                        mod.subprocess, "Popen"
                    ) as popen:
                        state = mod.GuildState()
                        state.voice_client = mock.MagicMock()
                        state.voice_client.is_connected.return_value = True
                        state.voice_client.is_playing.return_value = False
                        channel = mock.MagicMock()
                        channel.guild.id = 321
                        mod._states[321] = state
                        try:
                            await state.queue.put({"id": "sm5", "title": "曲名"})
                            await mod.play_next(state, channel)
                        finally:
                            mod._states.pop(321, None)
                        return send, popen, state

                send, popen, state = asyncio.run(scenario())
                popen.assert_not_called()
                self.assertIsNone(state.current)
                send.assert_awaited_once()
                self.assertIn("FFmpeg", send.await_args.args[1])


if __name__ == "__main__":
    unittest.main()
