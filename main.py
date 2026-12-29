import importlib.metadata
import importlib.util
import shutil
import subprocess
import sys

# discord.py 2.7.1 は davey 0.2 系の新 API (prepare_transition/execute_transition) に未対応。
# 0.2 系を入れると DAVE セッションが ready にならず、VC で音声が届かない。
_DAVEY_REQUIREMENT = "davey>=0.1.7,<0.2.0"


def _pip_install(packages: list[str]) -> None:
    subprocess.check_call([
        sys.executable, "-m", "pip", "install", "-q",
        "--break-system-packages", "--no-cache-dir",
        "--disable-pip-version-check", "--timeout", "120", "--retries", "2",
        *packages,
    ])


def _davey_installed_version() -> str | None:
    try:
        return importlib.metadata.version("davey")
    except Exception:
        return None


def _davey_version_supported(version: str) -> bool:
    """discord.py 2.7.1 と互換性がある davey 0.1.7 以降 0.2 未満か判定する。"""
    try:
        parts = []
        for part in version.split(".")[:3]:
            digits = ""
            for ch in part:
                if not ch.isdigit():
                    break
                digits += ch
            if not digits:
                return False
            parts.append(int(digits))
        while len(parts) < 3:
            parts.append(0)
    except Exception:
        return False
    return (parts[0], parts[1]) == (0, 1) and parts[2] >= 7


# ── パッケージ確認・インストール（未導入・非互換時のみ）────────────────────────
def _ensure_packages():
    packages: list[str] = []
    davey_version = _davey_installed_version()
    if davey_version is not None and not _davey_version_supported(davey_version):
        packages.append(_DAVEY_REQUIREMENT)

    required_modules = {
        "discord": "discord.py>=2.3.0",
        "yt_dlp": "yt-dlp>=2026.12.12",
        "nacl": "PyNaCl>=1.5.0",
        "davey": _DAVEY_REQUIREMENT,
        "dotenv": "python-dotenv>=1.0.0",
        "aiohttp": "aiohttp>=3.9.0",
        "Cryptodome": "pycryptodomex>=3.20",
    }
    for module, requirement in required_modules.items():
        try:
            installed = importlib.util.find_spec(module) is not None
        except Exception:
            installed = False
        if not installed and requirement not in packages:
            packages.append(requirement)
    if packages:
        _pip_install(packages)

    # システムに FFmpeg がない環境では静的バイナリ同梱の imageio-ffmpeg を使う
    if not shutil.which("ffmpeg"):
        try:
            import imageio_ffmpeg  # noqa: F401
        except ImportError:
            try:
                _pip_install(["imageio-ffmpeg>=0.5.1,<0.6"])
            except Exception:
                pass


_ensure_packages()

import asyncio
import audioop
from collections import deque
import gc
import json
import logging
import os
import tempfile
import threading
import time

from dotenv import load_dotenv
load_dotenv()

import discord
from discord.ext import commands

# ── ロギング ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _cleanup_legacy_fragments(directory: str) -> int:
    """旧実装が作業ディレクトリに残した yt-dlp の --FragN 一時ファイルを削除する。"""
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    removed = 0
    for name in names:
        if not name.startswith("--Frag"):
            continue
        suffix = name[len("--Frag"):]
        if not (suffix.isdigit() or (suffix.endswith(".part") and suffix[:-5].isdigit())):
            continue
        path = os.path.join(directory, name)
        try:
            if os.path.isfile(path):
                os.remove(path)
                removed += 1
        except OSError:
            pass
    return removed

# ニコニコ動画の Web クライアントと同じブラウザ情報
_NICONICO_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
)
_NICONICO_COOKIE_NAMES = ("user_session", "domand_bid")
_ENV_PROXY_KEYS = (
    "HTTPS_PROXY",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
)
_SNAPSHOT_SEARCH_URL = (
    "https://snapshot.search.nicovideo.jp/api/v2/snapshot/video/contents/search"
)
_NVAPI_SEARCH_URL = "https://nvapi.nicovideo.jp/v2/search/video"


def niconico_cookie_file() -> str | None:
    """使用する Netscape 形式 Cookie ファイルのパスを返す。"""
    configured = (os.environ.get("NICONICO_COOKIES_FILE") or "").strip()
    if configured:
        for candidate in (configured, os.path.join(_BASE_DIR, configured)):
            if os.path.isfile(candidate):
                # 再生時の yt-dlp は一時ディレクトリで起動する。
                return os.path.abspath(candidate)
        return None

    # .env に未設定でも、スクリプトと同じ場所の niconico-cookies.txt を使う
    default = os.path.join(_BASE_DIR, "niconico-cookies.txt")
    return default if os.path.isfile(default) else None


def niconico_auth_args() -> list[str]:
    """yt-dlp に渡すニコニコ認証用 Cookie の引数を返す。"""
    configured = (os.environ.get("NICONICO_COOKIES_FILE") or "").strip()
    cookie_file = niconico_cookie_file()
    if cookie_file:
        return ["--cookies", cookie_file]

    if configured:
        log.warning("NICONICO_COOKIES_FILE が見つかりません: %s", configured)
    elif os.environ.get("NICONICO_USER"):
        log.warning(
            "NICONICO_USER/PASS によるログインは利用しません。"
            "NICONICO_COOKIES_FILE を設定してください。"
        )
    return []


def niconico_proxy() -> str | None:
    """ニコニコ通信で明示的に使うプロキシ（未設定なら自動判定）。"""
    value = (os.environ.get("NICONICO_PROXY") or "").strip()
    return value or None


def _ambient_proxy() -> str | None:
    """環境変数に設定された HTTP/SOCKS プロキシを返す。"""
    for key in _ENV_PROXY_KEYS:
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return None


def _display_proxy(proxy: str | None) -> str:
    """ログ用にプロキシ URL の認証情報を伏せて返す。"""
    if not proxy:
        return "direct"
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(proxy)
        if parts.username or parts.password:
            host = parts.hostname or ""
            if parts.port:
                host = f"{host}:{parts.port}"
            parts = parts._replace(netloc=host)
            return urlunsplit(parts)
    except Exception:
        pass
    return proxy


_NICONICO_ROUTE_TTL = 300.0
# (有効期限, 到達できるプロキシURL。None は直接接続)
_niconico_route_cache: tuple[float, str | None] | None = None
_niconico_route_lock: asyncio.Lock | None = None


def _niconico_proxy_attempts() -> list[tuple[str, str | None]]:
    """aiohttp リクエストの試行順（直接接続 → 環境プロキシ）を返す。"""
    proxy = niconico_proxy()
    if proxy:
        return [("NICONICO_PROXY", proxy)]

    attempts: list[tuple[str, str | None]] = [("direct", None)]
    ambient = _ambient_proxy()
    if ambient:
        attempts.append(("env proxy", ambient))

    cache = _niconico_route_cache
    if cache and cache[0] > time.monotonic():
        preferred = cache[1]
        if any(candidate_proxy == preferred for _, candidate_proxy in attempts):
            attempts.sort(key=lambda item: 0 if item[1] == preferred else 1)
    return attempts


def _remember_niconico_route(proxy: str | None) -> None:
    global _niconico_route_cache
    _niconico_route_cache = (time.monotonic() + _NICONICO_ROUTE_TTL, proxy)


async def _probe_niconico_proxy(proxy: str | None) -> bool:
    """指定経路でニコニコへ到達できるか確認する。"""
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=5)
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.get(
                "https://www.nicovideo.jp/",
                headers={"User-Agent": _NICONICO_BROWSER_UA},
                timeout=timeout,
                proxy=proxy,
            ) as r:
                return r.status < 400
    except Exception:
        return False


async def _ensure_niconico_route() -> str | None:
    """ニコニコへ到達できる経路（None=直結、URL=プロキシ）を検出してキャッシュする。"""
    global _niconico_route_lock

    configured = niconico_proxy()
    if configured:
        _remember_niconico_route(configured)
        log.info("ニコニコ接続経路: NICONICO_PROXY (%s)", _display_proxy(configured))
        return configured

    cache = _niconico_route_cache
    if cache and cache[0] > time.monotonic():
        return cache[1]

    if _niconico_route_lock is None:
        _niconico_route_lock = asyncio.Lock()
    async with _niconico_route_lock:
        cache = _niconico_route_cache
        if cache and cache[0] > time.monotonic():
            return cache[1]

        chosen: str | None = None
        found = False
        for label, proxy in _niconico_proxy_attempts():
            if await _probe_niconico_proxy(proxy):
                chosen = proxy
                found = True
                log.info("ニコニコ接続経路: %s (%s)", label, _display_proxy(proxy))
                break
        if not found:
            log.warning("ニコニコへ到達できる接続経路が見つかりませんでした")
        _remember_niconico_route(chosen)
        return chosen


def ytdlp_network_args() -> list[str]:
    """yt-dlp の接続経路を明示する（検出済みの経路を優先）。"""
    proxy = niconico_proxy()
    if not proxy:
        cache = _niconico_route_cache
        if cache and cache[0] > time.monotonic():
            proxy = cache[1]
    return ["--proxy", proxy if proxy else ""]


def ytdlp_common_args() -> list[str]:
    """yt-dlp の認証・接続設定に関する共通引数。"""
    return [
        *niconico_auth_args(),
        *ytdlp_network_args(),
        "--no-update",
        "--socket-timeout",
        "15",
        "--retries",
        "2",
    ]


def _load_niconico_cookies(path: str) -> dict[str, str]:
    """Netscape 形式 Cookie ファイルから有効なニコニコ用 Cookie を読む。"""
    cookies: dict[str, str] = {}
    now = time.time()
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip().removeprefix("#HttpOnly_")
                if not line or line.startswith("#"):
                    continue
                fields = line.split("\t")
                if len(fields) < 7:
                    continue
                domain, _flag, _cookie_path, _secure, expires, name, value = fields[:7]
                if "nicovideo.jp" not in domain or name not in _NICONICO_COOKIE_NAMES:
                    continue
                if not value or value == "deleted":
                    continue
                try:
                    if int(expires) and int(expires) < now:
                        continue
                except ValueError:
                    pass
                cookies[name] = value
    except OSError:
        return {}
    return cookies


def _niconico_cookie_header() -> str | None:
    """nvapi 向け Cookie ヘッダー（user_session 必須）。"""
    cookie_file = niconico_cookie_file()
    if not cookie_file:
        return None
    cookies = _load_niconico_cookies(cookie_file)
    user_session = cookies.get("user_session")
    if not user_session:
        return None
    parts = [f"user_session={user_session}"]
    if cookies.get("domand_bid"):
        parts.append(f"domand_bid={cookies['domand_bid']}")
    return "; ".join(parts)


# ── FFmpeg オプション ─────────────────────────────────────────────────────────
FFMPEG_OPTIONS = {"options": "-vn"}
_ffmpeg_exe_cache: str | None = None


def ffmpeg_executable() -> str:
    """利用可能な FFmpeg 実行ファイルのパスを返す（システム → imageio-ffmpeg 同梱）。"""
    global _ffmpeg_exe_cache
    if _ffmpeg_exe_cache:
        return _ffmpeg_exe_cache

    explicit = (os.environ.get("FFMPEG_PATH") or "").strip()
    if explicit:
        _ffmpeg_exe_cache = explicit
        return explicit
    system = shutil.which("ffmpeg")
    if system:
        _ffmpeg_exe_cache = system
        return system
    try:
        import imageio_ffmpeg

        _ffmpeg_exe_cache = imageio_ffmpeg.get_ffmpeg_exe()
        return _ffmpeg_exe_cache
    except Exception:
        return "ffmpeg"


def _ffmpeg_available(path: str) -> bool:
    return bool(shutil.which(path) or os.path.isfile(path))


def _collect_stderr(proc, tail: deque, progress: dict | None = None) -> None:
    """子プロセスの stderr を読み、末尾と最新の進捗だけ保持する（パイプ詰まり防止）。"""
    stream = getattr(proc, "stderr", None)
    if stream is None:
        return
    try:
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            if progress is not None and line.startswith("[download]") and "%" in line:
                progress["last"] = line[-240:]
            else:
                tail.append(line)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def _start_stderr_collector(proc) -> tuple[deque, dict]:
    tail: deque = deque(maxlen=60)
    progress: dict = {"last": ""}

    def _drain() -> None:
        _collect_stderr(proc, tail, progress)

    threading.Thread(target=_drain, daemon=True, name="ytdlp-stderr").start()
    return tail, progress


class _StreamTracker:
    """yt-dlp の stdout を監視し、最初の音声データ到着をログに出す。"""

    def __init__(self, stream):
        self._stream = stream
        self.bytes_read = 0
        self.first_read_at: float | None = None

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(size)
        if data:
            if self.bytes_read == 0:
                self.first_read_at = time.monotonic()
                log.info("yt-dlp 音声データ受信開始: %d bytes", len(data))
            self.bytes_read += len(data)
        return data

    def close(self) -> None:
        try:
            self._stream.close()
        except Exception:
            pass


class _PcmMonitor(discord.AudioSource):
    """FFmpeg がデコードした PCM の読み出し状況と音量をログに出す。"""

    def __init__(self, inner):
        self._inner = inner
        self.bytes_read = 0
        self.frames = 0
        self._peak = 0
        self._level_logged = False

    def read(self) -> bytes:
        data = self._inner.read()
        if data:
            if self.bytes_read == 0:
                log.info("PCM デコード開始: %d bytes", len(data))
            self.bytes_read += len(data)
            self.frames += 1
            try:
                self._peak = max(self._peak, audioop.max(data, 2))
            except Exception:
                pass
            if not self._level_logged and self.frames >= 50:
                self._level_logged = True
                log.info(
                    "PCM 出力レベル: peak=%d (%.1f秒, %d bytes)",
                    self._peak,
                    self.frames * 0.02,
                    self.bytes_read,
                )
        return data

    def is_opus(self) -> bool:
        return self._inner.is_opus()

    def cleanup(self) -> None:
        self._inner.cleanup()

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _watch_first_audio(
    proc,
    tracker: _StreamTracker,
    stderr_tail: deque,
    state,
    gen: int,
    progress: dict | None = None,
    timeout: float = 30.0,
) -> None:
    """最初の音声データが届かないまま一定時間経過したら詳細ログを出して停止する。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if state._generation != gen or tracker.bytes_read > 0 or proc.poll() is not None:
            return
        time.sleep(0.5)
    if state._generation != gen or tracker.bytes_read > 0 or proc.poll() is not None:
        return
    detail = " | ".join(list(stderr_tail)[-20:]) or "(yt-dlp 出力なし)"
    progress_text = (progress or {}).get("last") or "(進捗なし)"
    log.warning(
        "yt-dlp から %.0f 秒間音声データが届きません (rc=%s, 進捗=%s): %s",
        timeout,
        proc.poll(),
        progress_text,
        detail,
    )
    try:
        proc.kill()
    except Exception:
        pass


# ── レート制限対応 send ───────────────────────────────────────────────────────
async def safe_send(target, content: str) -> None:
    """429 を受けたとき指数バックオフでリトライする send ラッパー"""
    for attempt in range(4):
        try:
            await target.send(content)
            return
        except discord.errors.HTTPException as e:
            if e.status == 429 and attempt < 3:
                wait = 10 * (2 ** attempt)  # 10 → 20 → 40 秒
                log.warning("送信レート制限。%d 秒後にリトライ (%d/3)", wait, attempt + 1)
                await asyncio.sleep(wait)
            else:
                log.error("メッセージ送信失敗: %s", e)
                return

# ── 状態管理 ──────────────────────────────────────────────────────────────────
class GuildState:
    """ギルドごとの再生状態を保持する"""
    def __init__(self):
        self.queue: asyncio.Queue[dict] = asyncio.Queue()
        self.current: dict | None = None
        self.voice_client: discord.VoiceClient | None = None
        self.ytdlp_proc: subprocess.Popen | None = None
        self._play_next_lock = asyncio.Lock()
        self._generation = 0
        self.volume: float = 1.0  # 0.0〜3.0（デフォルト 100%）
        self._saved_volume: float | None = None  # ミュート時の音量保存
        self.send_stats: dict = {
            "sent": 0,
            "send_errors": 0,
            "dave_packets": 0,
            "plain_packets": 0,
            "last_error": None,
        }
        self.play_tmpdir: str | None = None

    def kill_ytdlp(self):
        """再生中の yt-dlp プロセスを終了し、再生用一時ディレクトリを片付ける"""
        if self.ytdlp_proc and self.ytdlp_proc.poll() is None:
            self.ytdlp_proc.kill()
            self.ytdlp_proc.wait()
        self.ytdlp_proc = None
        self._cleanup_play_tmpdir()

    def _cleanup_play_tmpdir(self):
        path = self.play_tmpdir
        self.play_tmpdir = None
        if path:
            shutil.rmtree(path, ignore_errors=True)


_states: dict[int, GuildState] = {}


def get_state(guild_id: int) -> GuildState:
    if guild_id not in _states:
        _states[guild_id] = GuildState()
    return _states[guild_id]


def _log_voice_state(vc: discord.VoiceClient) -> None:
    """VC の暗号化モード・DAVE 状態・UDP 接続先をログに出す。"""
    conn = getattr(vc, "_connection", None)
    if conn is None:
        log.info("ボイス状態: connection なし")
        return
    dave_session = getattr(conn, "dave_session", None)
    dave_ready = getattr(dave_session, "ready", None) if dave_session is not None else None
    guild = getattr(vc, "guild", None)
    me_voice = None
    if guild is not None:
        me_voice = getattr(getattr(guild, "me", None), "voice", None)
    speak_permission = None
    try:
        channel = getattr(vc, "channel", None)
        if guild is not None and channel is not None:
            speak_permission = channel.permissions_for(guild.me).speak
    except Exception:
        pass
    log.info(
        "ボイス状態: mode=%s, endpoint=%s:%s, dave_protocol=%s, dave_ready=%s, can_encrypt=%s, "
        "self_mute=%s, self_deaf=%s, server_mute=%s, server_deaf=%s, speak_permission=%s",
        getattr(conn, "mode", None),
        getattr(conn, "endpoint_ip", None),
        getattr(conn, "voice_port", None),
        getattr(conn, "dave_protocol_version", None),
        dave_ready,
        getattr(conn, "can_encrypt", None),
        getattr(me_voice, "self_mute", None),
        getattr(me_voice, "self_deaf", None),
        getattr(me_voice, "mute", None),
        getattr(me_voice, "deaf", None),
        speak_permission,
    )


async def _wait_for_dave_ready(vc: discord.VoiceClient, timeout: float = 10.0) -> bool:
    """DAVE ネゴシエーション完了（暗号化可能）を待つ。不要なら即 True。"""
    conn = getattr(vc, "_connection", None)
    if conn is None or not getattr(conn, "dave_protocol_version", 0):
        return True
    if getattr(conn, "can_encrypt", False):
        return True

    log.info("DAVE 暗号化セッションの確立を待機しています...")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if getattr(conn, "can_encrypt", False):
            log.info("DAVE 暗号化セッション確立")
            return True
        await asyncio.sleep(0.2)

    session = getattr(conn, "dave_session", None)
    log.warning(
        "DAVE 暗号化セッションが %.0f 秒以内に確立しませんでした "
        "(dave_protocol=%s, dave_ready=%s, davey=%s; davey 0.2 系は discord.py 2.7.1 非対応)",
        timeout,
        getattr(conn, "dave_protocol_version", None),
        getattr(session, "ready", None),
        _davey_installed_version(),
    )
    return False


def _install_voice_diagnostics(state: GuildState) -> None:
    """UDP パケット送信の成否を state.send_stats に記録する。"""
    conn = getattr(state.voice_client, "_connection", None)
    if conn is None or getattr(conn, "_mws_diag", False):
        return
    original_send = conn.send_packet
    stats = state.send_stats

    def send_packet(packet: bytes) -> None:
        try:
            original_send(packet)
        except Exception as exc:
            stats["send_errors"] += 1
            if stats["last_error"] is None:
                stats["last_error"] = repr(exc)
                log.warning("ボイスパケット送信エラー: %r", exc)
            raise
        stats["sent"] += 1
        encrypted = bool(getattr(conn, "dave_session", None)) and bool(
            getattr(conn, "can_encrypt", False)
        )
        if encrypted:
            stats["dave_packets"] += 1
        else:
            stats["plain_packets"] += 1
        if stats["sent"] == 1:
            log.info(
                "ボイスパケット送信開始: %d bytes (mode=%s, dave_encrypt=%s, opus_loaded=%s)",
                len(packet),
                getattr(conn, "mode", None),
                encrypted,
                discord.opus.is_loaded(),
            )

    conn.send_packet = send_packet
    conn._mws_diag = True


# ── 音声ロジック ──────────────────────────────────────────────────────────────
def _slim(entry: dict) -> dict:
    """必要なフィールドだけ残して dict を軽量化する"""
    return {k: entry[k] for k in ("id", "title", "url") if entry.get(k)}


_VIDEO_ID_PREFIXES = ("sm", "nm", "so", "ax", "yo", "nl", "ig", "na", "cw", "zb", "z9")


def _is_video_id(s: str) -> bool:
    """smXXXX / nmXXXX 形式の動画IDかどうか判定する（タイトル未取得の検出に使用）"""
    return bool(s) and s.startswith(_VIDEO_ID_PREFIXES) and s[2:].isdigit()


async def _run_ytdlp_json(args: list) -> list[dict]:
    """yt-dlp を実行して JSON 出力をパースして返す"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        detail = stderr.decode("utf-8", errors="replace").strip()
        if detail:
            log.warning("yt-dlp 取得失敗 (終了コード %s): %s", proc.returncode, detail[-1500:])
        else:
            log.warning("yt-dlp 取得失敗 (終了コード %s)", proc.returncode)
    entries = []
    for line in stdout.splitlines():
        try:
            entries.append(_slim(json.loads(line)))
        except json.JSONDecodeError:
            continue
    return entries


async def fetch_entries(url: str) -> list[dict]:
    """yt-dlp subprocess で URL からエントリ一覧を取得する"""
    await _ensure_niconico_route()
    base_args = [
        "--dump-json",
        "-q",
        "--ignore-errors",
        *ytdlp_common_args(),
    ]

    # まずプレイリスト向けの高速取得を試みる
    entries = await _run_ytdlp_json([*base_args, "--flat-playlist", url])

    # 単体動画では --flat-playlist が何も返さない場合があるので再試行
    if not entries:
        entries = await _run_ytdlp_json([*base_args, url])

    if len(entries) > 1:
        log.info("プレイリスト検出: %d 件", len(entries))
    return entries


def normalize_niconico_url(url: str) -> str:
    """様々な形式のニコニコ URL・ID を正規化する"""
    url = url.strip()

    # https://nico.ms/... → スキーム除去して nico.ms/ で再処理
    if url.startswith("https://nico.ms/") or url.startswith("http://nico.ms/"):
        url = url.split("://", 1)[1]

    # sm1234 / nm1234 など ID のみ
    if url.startswith(_VIDEO_ID_PREFIXES):
        return f"https://www.nicovideo.jp/watch/{url}"

    # nico.ms/sm1234 → 単体動画
    # nico.ms/mylist/1234 → マイリスト
    if url.startswith("nico.ms/"):
        path = url[len("nico.ms/"):]
        if path.startswith(_VIDEO_ID_PREFIXES):
            return f"https://www.nicovideo.jp/watch/{path}"
        return f"https://www.nicovideo.jp/{path}"

    # sp.nicovideo.jp → www に統一
    url = url.replace("://sp.nicovideo.jp", "://www.nicovideo.jp")
    if url.startswith("sp.nicovideo.jp"):
        return "https://www." + url[len("sp."):]

    # スキームなし (nicovideo.jp/... または www.nicovideo.jp/...)
    if not url.startswith("http"):
        if url.startswith("nicovideo.jp"):
            return "https://www." + url
        return "https://" + url

    # スキームあり・www なし (https://nicovideo.jp/...) → www 付きに統一
    if url.startswith("https://nicovideo.jp") or url.startswith("http://nicovideo.jp"):
        url = url.replace("://nicovideo.jp", "://www.nicovideo.jp", 1)

    return url


def make_video_url(entry: dict) -> str | None:
    """エントリから動画の URL を組み立てる（id を最優先して個別動画を確実に取得）"""
    video_url = entry.get("id") or entry.get("url") or entry.get("webpage_url")
    if not video_url:
        return None
    return normalize_niconico_url(video_url)


async def play_next(state: GuildState, channel: discord.TextChannel) -> None:
    """キューから次の曲を再生する"""
    async with state._play_next_lock:
        # !stop で state が破棄されていたら何もしない
        if _states.get(channel.guild.id) is not state:
            return
        if state.voice_client is None or not state.voice_client.is_connected():
            return
        if state.voice_client.is_playing():
            return
        if state.queue.empty():
            state.current = None
            log.info("キューが空になりました")
            return

        entry = await state.queue.get()
        video_url = make_video_url(entry)

        if video_url is None:
            title = entry.get("title") or entry.get("id") or "不明"
            await safe_send(channel, f"⚠️ `{title}` の URL が取得できませんでした。スキップします。")
            asyncio.ensure_future(play_next(state, channel))
            return

        # タイトルが未取得、またはIDがそのままタイトルになっている場合は個別に取得する
        # yt-dlp の接続経路（直結 or プロキシ）を確定させる
        route = await _ensure_niconico_route()

        # タイトルが未取得、またはIDがそのままタイトルになっている場合は個別に取得する
        title = entry.get("title")
        if not title or _is_video_id(title):
            meta = await _run_ytdlp_json(
                [
                    "--dump-json",
                    "-q",
                    "--no-playlist",
                    *ytdlp_common_args(),
                    video_url,
                ]
            )
            if meta:
                title = meta[0].get("title")
                entry["title"] = title
        title = title or entry.get("id") or "不明"

        ffmpeg = ffmpeg_executable()
        if not _ffmpeg_available(ffmpeg):
            log.error("FFmpeg が見つかりません（PATH または imageio-ffmpeg を確認してください）")
            state.current = None
            await safe_send(channel, "⚠️ サーバーに FFmpeg が見つからないため再生できません。")
            return

        await _wait_for_dave_ready(state.voice_client)
        log.info("再生開始: %s (ffmpeg=%s, route=%s)", title, ffmpeg, _display_proxy(route))
        state.current = entry
        state._generation += 1
        gen = state._generation
        started_at = time.monotonic()
        state.send_stats.update(
            sent=0, send_errors=0, dave_packets=0, plain_packets=0, last_error=None
        )

        loop = asyncio.get_event_loop()

        # yt-dlp をパイプして FFmpeg に直接渡す
        state.kill_ytdlp()
        play_tmpdir = tempfile.mkdtemp(prefix="niconico-play-")
        state.play_tmpdir = play_tmpdir
        try:
            common_args = ytdlp_common_args()
            if "--cookies" in common_args:
                cookie_path = common_args[common_args.index("--cookies") + 1]
                session_found = "user_session" in _load_niconico_cookies(cookie_path)
                log.info(
                    "ニコニコ認証: Cookie指定あり, user_session=%s",
                    "検出" if session_found else "未検出（期限・形式を確認）",
                )
            else:
                log.info("ニコニコ認証: Cookie指定なし（ファイル未検出）")
            ytdlp_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "yt_dlp",
                    "--newline",
                    "--concurrent-fragments",
                    "8",
                    "-f",
                    "bestaudio[abr<=128]/bestaudio",
                    "--no-playlist",
                    "-o",
                    "-",
                    *common_args,
                    video_url,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=play_tmpdir,
            )
        except Exception as e:
            log.error("yt-dlp の起動に失敗しました: %s", e)
            state.kill_ytdlp()
            state.current = None
            await safe_send(channel, f"⚠️ 再生開始に失敗しました: `{e}`")
            return
        state.ytdlp_proc = ytdlp_proc
        stderr_tail, ytdlp_progress = _start_stderr_collector(ytdlp_proc)
        tracker = _StreamTracker(ytdlp_proc.stdout)
        threading.Thread(
            target=_watch_first_audio,
            args=(ytdlp_proc, tracker, stderr_tail, state, gen, ytdlp_progress),
            daemon=True,
            name="ytdlp-watchdog",
        ).start()

        def after_play(err):
            # 古い世代の callback なら無視
            if state._generation != gen:
                return
            elapsed = time.monotonic() - started_at
            failed = err is not None or ytdlp_proc.poll() not in (None, 0)
            if failed:
                detail = " | ".join(list(stderr_tail)[-20:]) or "(yt-dlp 出力なし)"
                progress_text = ytdlp_progress.get("last") or "(進捗なし)"
                stats = state.send_stats
                log.warning(
                    "再生ストリーム失敗 (%.1f秒, err=%s, yt-dlp rc=%s, 受信=%s bytes, "
                    "送信=%d [dave=%d, plain=%d], 送信エラー=%d, 進捗=%s): %s",
                    elapsed,
                    err,
                    ytdlp_proc.poll(),
                    tracker.bytes_read,
                    stats["sent"],
                    stats["dave_packets"],
                    stats["plain_packets"],
                    stats["send_errors"],
                    progress_text,
                    detail,
                )
            state.kill_ytdlp()
            if elapsed < 3:
                log.warning(
                    "再生が %.1f秒で終了 - ストリームエラーの可能性があります", elapsed
                )
                return
            if err:
                log.error("再生エラー: %s", err)
            asyncio.run_coroutine_threadsafe(play_next(state, channel), loop)

        try:
            _log_voice_state(state.voice_client)
            _install_voice_diagnostics(state)
            pcm_source = discord.FFmpegPCMAudio(
                tracker,
                pipe=True,
                executable=ffmpeg,
                **FFMPEG_OPTIONS,
            )
            source = _PcmMonitor(pcm_source)
            volume_source = discord.PCMVolumeTransformer(source, state.volume)
            state.voice_client.play(volume_source, after=after_play)
        except Exception as e:
            log.error("再生開始に失敗しました: %s", e)
            state.kill_ytdlp()
            await safe_send(channel, f"⚠️ 再生開始に失敗しました: `{e}`")
            return
        await safe_send(channel, f"▶️ 再生中: **[{title}]({video_url})**")


# ── Bot セットアップ ───────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(command_prefix="!", intents=intents, max_messages=100)


@bot.event
async def on_ready():
    log.info("ログイン完了: %s (ID: %s)", bot.user, bot.user.id)
    removed_fragments = 0
    for directory in {_BASE_DIR, os.getcwd()}:
        removed_fragments += _cleanup_legacy_fragments(directory)
    if removed_fragments:
        log.info("古い yt-dlp 一時ファイルを削除しました: %d 件", removed_fragments)
    ffmpeg = ffmpeg_executable()
    if _ffmpeg_available(ffmpeg):
        log.info("FFmpeg: %s", ffmpeg)
    else:
        log.warning("FFmpeg が見つかりません。PATH に ffmpeg を入れるか imageio-ffmpeg をインストールしてください")
    try:
        import yt_dlp

        ytdlp_version = yt_dlp.version.__version__
    except Exception:
        ytdlp_version = "不明"
    try:
        from Cryptodome.Cipher import AES  # noqa: F401

        crypto_state = "あり"
    except Exception:
        crypto_state = "なし"
    log.info("yt-dlp: %s / pycryptodomex: %s", ytdlp_version, crypto_state)
    try:
        import davey
        from importlib.metadata import version as _pkg_version

        davey_state = f"あり ({getattr(davey, '__version__', None) or _pkg_version('davey')})"
    except Exception:
        davey_state = "なし"
    log.info("davey: %s", davey_state)


# ── コマンド ──────────────────────────────────────────────────────────────────
@bot.command(name="play")
async def cmd_play(ctx: commands.Context, *, url: str):
    """!play <URL>  ─ 単体動画 / マイリスト / シリーズを再生"""
    if ctx.author.voice is None:
        await safe_send(ctx, "ボイスチャンネルに参加してから実行してください。")
        return

    candidates = url.split()
    url = next((candidate for candidate in candidates if (
        candidate.startswith(("http://", "https://", "nico.ms/", "nicovideo.jp/",
                              "www.nicovideo.jp/", "sp.nicovideo.jp/"))
        or _is_video_id(candidate)
    )), "")
    if not url:
        await safe_send(ctx, "⚠️ URL を指定してください。例: `!play https://www.nicovideo.jp/watch/sm9`")
        return

    state = get_state(ctx.guild.id)

    vc = ctx.author.voice.channel
    if state.voice_client is None or not state.voice_client.is_connected():
        for attempt in range(1, 4):
            try:
                state.voice_client = await vc.connect(timeout=20, reconnect=False)
                break
            except Exception as e:
                log.warning("VC 接続失敗 (試行 %d/3): %s", attempt, e)
                if attempt == 3:
                    await safe_send(ctx, "⚠️ ボイスチャンネルへの接続に失敗しました。もう一度 `!play` を試してください。")
                    return
                await asyncio.sleep(2)
    elif state.voice_client.channel != vc:
        await state.voice_client.move_to(vc)

    url = normalize_niconico_url(url)
    entries = await fetch_entries(url)

    if not entries:
        await safe_send(ctx, "⚠️ 動画が見つかりませんでした。URL を確認してください。")
        return

    for entry in entries:
        await state.queue.put(entry)

    if len(entries) > 1:
        await safe_send(ctx, f"✅ {len(entries)} 件をキューに追加しました。")

    if not state.voice_client.is_playing() and not state.voice_client.is_paused():
        await play_next(state, ctx.channel)


async def _niconico_get_json(
    url: str, *, params: dict, headers: dict, timeout_seconds: float = 10
) -> tuple[dict | None, str | None]:
    """Niconico API に GET し (JSON, エラー詳細) を返す。"""
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    errors: list[str] = []
    for label, proxy in _niconico_proxy_attempts():
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(
                    url,
                    params=params,
                    headers=headers,
                    timeout=timeout,
                    proxy=proxy,
                ) as r:
                    if r.status == 200:
                        data = await r.json(content_type=None)
                        _remember_niconico_route(proxy)
                        return data, None
                    body = ""
                    try:
                        body = (await r.text())[:160].replace("\n", " ")
                    except Exception:
                        pass
                    detail = f"{label}: HTTP {r.status}"
                    if body:
                        detail = f"{detail} {body}"
                    errors.append(detail)
        except Exception as e:
            errors.append(f"{label}: {e}")
    return None, "; ".join(errors) or "unknown error"


async def _snapshot_search(tag: str, limit: int) -> list[dict] | None:
    """ニコニコ スナップショット検索 API でタグ検索する（認証不要）。"""
    params = {
        "q": tag,
        "targets": "tags",
        "fields": "contentId,title",
        "_sort": "-startTime",
        "_limit": min(limit, 100),
        "_context": "NiconicoBotSearch",
    }
    headers = {
        "User-Agent": "NiconicoMusicBot/1.0",
        "Accept": "application/json",
    }
    data, error = await _niconico_get_json(
        _SNAPSHOT_SEARCH_URL, params=params, headers=headers, timeout_seconds=10
    )
    if not isinstance(data, dict):
        log.warning("タグ検索 API 接続失敗: %s", error or "応答が JSON オブジェクトではありません")
        return None

    entries = []
    for item in data.get("data") or []:
        if not isinstance(item, dict):
            continue
        cid = item.get("contentId")
        title = item.get("title")
        if cid:
            entries.append({"id": cid, "title": title or cid})
    return entries


async def _nvapi_search(tag: str, limit: int) -> list[dict] | None:
    """nvapi 検索 API でタグ検索する（Snapshot API のフォールバック）。"""
    headers = {
        "User-Agent": _NICONICO_BROWSER_UA,
        "Accept": "application/json",
        "Referer": "https://www.nicovideo.jp/",
        "X-Frontend-Id": "6",
        "X-Frontend-Version": "0",
    }
    cookie = _niconico_cookie_header()
    if cookie:
        headers["Cookie"] = cookie

    params = {
        "tag": tag,
        "sortKey": "registeredAt",
        "sortOrder": "desc",
        "pageSize": min(limit, 100),
        "page": 1,
        "sensitiveContents": "mask",
    }
    data, error = await _niconico_get_json(
        _NVAPI_SEARCH_URL, params=params, headers=headers, timeout_seconds=10
    )
    if not isinstance(data, dict):
        log.warning("タグ検索 nvapi 失敗: %s", error or "応答が JSON オブジェクトではありません")
        return None

    body = data.get("data")
    items = body.get("items") if isinstance(body, dict) else None
    entries = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        cid = item.get("id")
        title = item.get("title")
        if cid:
            entries.append({"id": cid, "title": title or cid})
    return entries


async def _search_by_tag(tag: str, limit: int) -> list[dict]:
    """タグ検索（Snapshot API、失敗または0件なら nvapi にフォールバック）"""
    entries = await _snapshot_search(tag, limit)
    if entries:
        return entries
    entries = await _nvapi_search(tag, limit)
    return entries or []


@bot.command(name="tag")
async def cmd_tag(ctx: commands.Context, tag: str, limit: int = 30):
    """!tag <タグ名またはタグURL> [件数=30]  ─ タグ検索結果をキューに追加（投稿日時が新しい順）"""
    # Discord が URL を <...> で囲む場合があるので除去
    import urllib.parse
    tag = tag.strip("<>")
    # タグページの URL が渡された場合はパスからタグ名を取り出す
    # 例: https://www.nicovideo.jp/tag/%E3%81%82%E3%81%95... → あさやけ…
    if "/tag/" in tag:
        path = tag.split("/tag/", 1)[1].split("?")[0].strip("<>")
        tag = urllib.parse.unquote(path)

    if ctx.author.voice is None:
        await safe_send(ctx, "ボイスチャンネルに参加してから実行してください。")
        return

    state = get_state(ctx.guild.id)
    vc = ctx.author.voice.channel
    if state.voice_client is None or not state.voice_client.is_connected():
        for attempt in range(1, 4):
            try:
                state.voice_client = await vc.connect(timeout=20, reconnect=False)
                break
            except Exception as e:
                log.warning("VC 接続失敗 (試行 %d/3): %s", attempt, e)
                if attempt == 3:
                    await safe_send(ctx, "⚠️ ボイスチャンネルへの接続に失敗しました。")
                    return
                await asyncio.sleep(2)
    elif state.voice_client.channel != vc:
        await state.voice_client.move_to(vc)

    await safe_send(ctx, f"🔍 タグ `{tag}` を検索中（最大 {limit} 件）…")

    entries = await _search_by_tag(tag, limit)

    if not entries:
        await safe_send(ctx, "⚠️ 動画が見つかりませんでした。タグ名を確認してください。")
        return

    for entry in entries:
        await state.queue.put(entry)

    await safe_send(ctx, f"✅ タグ `{tag}` から {len(entries)} 件をキューに追加しました。")

    if not state.voice_client.is_playing() and not state.voice_client.is_paused():
        await play_next(state, ctx.channel)


@bot.command(name="skip")
async def cmd_skip(ctx: commands.Context):
    """!skip  ─ 現在の曲をスキップ"""
    state = get_state(ctx.guild.id)
    if state.voice_client and state.voice_client.is_playing():
        state._generation += 1  # after_play の古い callback を無効化
        state.voice_client.stop()
        await safe_send(ctx, "⏭️ スキップしました。")
        await play_next(state, ctx.channel)
    else:
        await safe_send(ctx, "現在再生中の曲はありません。")


@bot.command(name="queue")
async def cmd_queue(ctx: commands.Context):
    """!queue  ─ キューの内容を表示"""
    state = get_state(ctx.guild.id)
    items = list(state.queue._queue)

    lines = []
    if state.current:
        cur = state.current
        cur_url = make_video_url(cur) or ""
        cur_title = cur.get("title") or cur.get("id") or "不明"
        lines.append(f"▶️ 再生中: **[{cur_title}]({cur_url})**" if cur_url else f"▶️ 再生中: **{cur_title}**")
    if items:
        lines.append(f"\n📋 キュー ({len(items)} 件):")
        for i, entry in enumerate(items[:10], 1):
            t = entry.get("title") or entry.get("id") or "不明"
            u = make_video_url(entry)
            lines.append(f"  {i}. [{t}]({u})" if u else f"  {i}. {t}")
        if len(items) > 10:
            lines.append(f"  … 他 {len(items) - 10} 件")
    else:
        lines.append("キューは空です。")

    await safe_send(ctx, "\n".join(lines))


@bot.command(name="stop")
async def cmd_stop(ctx: commands.Context):
    """!stop  ─ 再生停止・キュークリア・切断"""
    state = get_state(ctx.guild.id)
    while not state.queue.empty():
        state.queue.get_nowait()
    state.current = None
    state.kill_ytdlp()

    if state.voice_client:
        state.voice_client.stop()
        await state.voice_client.disconnect()
        state.voice_client = None

    _states.pop(ctx.guild.id, None)
    gc.collect()
    await safe_send(ctx, "⏹️ 停止してボイスチャンネルから切断しました。")


@bot.command(name="volume")
async def cmd_volume(ctx: commands.Context, level: int | None = None):
    """!volume [0-300]  ─ 音量設定・表示"""
    state = get_state(ctx.guild.id)

    if level is None:
        percent = int(state.volume * 100)
        await safe_send(ctx, f"🔊 現在の音量: {percent}%")
        return

    if not (0 <= level <= 300):
        await safe_send(ctx, "⚠️ 音量は 0〜300% の範囲で指定してください。")
        return

    state.volume = level / 100.0

    if state.voice_client and state.voice_client.source:
        state.voice_client.source.volume = state.volume

    if level == 0:
        await safe_send(ctx, f"🔇 音量を {level}% に設定しました（ミュート）")
    else:
        await safe_send(ctx, f"🔊 音量を {level}% に設定しました")


@bot.command(name="mute")
async def cmd_mute(ctx: commands.Context):
    """!mute  ─ ミュート/ミュート解除"""
    state = get_state(ctx.guild.id)

    if state.volume == 0.0:
        # ミュート解除
        if state._saved_volume is not None:
            state.volume = state._saved_volume
            state._saved_volume = None
        else:
            state.volume = 1.0

        if state.voice_client and state.voice_client.source:
            state.voice_client.source.volume = state.volume

        percent = int(state.volume * 100)
        await safe_send(ctx, f"🔊 ミュートを解除しました（音量: {percent}%）")
    else:
        # ミュート
        state._saved_volume = state.volume
        state.volume = 0.0

        if state.voice_client and state.voice_client.source:
            state.voice_client.source.volume = 0.0

        await safe_send(ctx, "🔇 ミュートしました")


# ── 自動切断（ボイスチャンネルが空になったとき）──────────────────────────────
@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    if member.bot:
        return

    state = get_state(member.guild.id)
    vc = state.voice_client
    if vc is None or not vc.is_connected():
        return

    non_bot_members = [m for m in vc.channel.members if not m.bot]
    if len(non_bot_members) == 0:
        log.info("ボイスチャンネルが空になったため切断します")
        state.kill_ytdlp()
        vc.stop()
        await vc.disconnect()
        _states.pop(member.guild.id, None)
        gc.collect()


# ── エントリポイント ───────────────────────────────────────────────────────────
async def _wait_for_discord_api(token: str) -> None:
    """bot.start() を呼ぶ前に Discord API の疎通確認を行い、レート制限中なら待機する"""
    import aiohttp
    url = "https://discord.com/api/v10/users/@me"
    headers = {"Authorization": f"Bot {token}"}
    timeout = aiohttp.ClientTimeout(total=10)
    for attempt in range(1, 6):
        try:
            async with aiohttp.ClientSession() as sess:
                async with sess.get(url, headers=headers, timeout=timeout) as r:
                    if r.status != 429:
                        return
            wait = 60 * attempt
            log.warning("レート制限中。%d 秒後に再試行します (試行 %d/5)", wait, attempt)
            await asyncio.sleep(wait)
        except Exception as e:
            log.warning("API 疎通確認スキップ: %s", e)
            return


async def main():
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise RuntimeError(".env ファイルに DISCORD_TOKEN が設定されていません")
    await _wait_for_discord_api(token)
    for attempt in range(1, 6):
        try:
            await bot.start(token)
            break
        except Exception as e:
            log.error("bot.start() 失敗 (試行 %d/5): %s", attempt, e)
            if attempt < 5:
                wait = 10 * attempt
                log.info("%d 秒後に再試行します...", wait)
                await asyncio.sleep(wait)
            else:
                log.error("接続に失敗しました。終了します。")
                raise

if __name__ == "__main__":
    asyncio.run(main())
