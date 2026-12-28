"""Audio playback control using python-mpv."""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import locale
import logging
import os
import ssl
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ytm_player.config.paths import CA_BUNDLE_FILE
from ytm_player.services.macos_app import hide_dock_icon
from ytm_player.services.yt_dlp_options import normalize_cafile
from ytm_player.utils.compat import StrEnum, auto

if sys.platform == "win32":
    # python-mpv uses ctypes to find mpv DLLs on PATH.  Package managers like
    # scoop/chocolatey install mpv to an app directory that isn't directly on
    # PATH (only shims are), so we locate the DLL and add its directory.
    _MPV_DLL_NAMES = ("libmpv-2.dll", "mpv-2.dll", "mpv-1.dll")

    def _dll_on_path() -> bool:
        for d in os.environ.get("PATH", "").split(os.pathsep):
            if d and any((Path(d) / n).exists() for n in _MPV_DLL_NAMES):
                return True
        return False

    if not _dll_on_path():
        _home = Path.home()
        _scoop = Path(os.environ.get("SCOOP", str(_home / "scoop")))
        _candidates = [
            _scoop / "apps" / "mpv" / "current",
            _scoop / "apps" / "mpv-git" / "current",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "mpv",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "mpv",
        ]
        for _d in _candidates:
            if _d.is_dir() and any((_d / n).exists() for n in _MPV_DLL_NAMES):
                os.environ["PATH"] = str(_d) + os.pathsep + os.environ.get("PATH", "")
                break


# Homebrew installs libmpv outside ctypes.util.find_library's search
# scope: /opt/homebrew/lib on Apple Silicon macOS isn't in the default
# dyld fallback path, and /home/linuxbrew/.linuxbrew/lib isn't in
# ldconfig's cache. Pythons not installed via brew (uv tool, pipx,
# distro python) therefore can't find libmpv even though `mpv` the CLI
# is on PATH — `ytm doctor` says mpv exists while Player() fails
# (#90, #101, #104). Locate the library in known brew prefixes and, if
# found, point find_library at it for the duration of the mpv import.
_BREW_LIB_DIRS = (
    Path("/opt/homebrew/lib"),  # macOS Apple Silicon
    Path("/usr/local/lib"),  # macOS Intel
    Path("/home/linuxbrew/.linuxbrew/lib"),  # Linuxbrew (Bazzite etc.)
    Path.home() / ".linuxbrew" / "lib",
)


def _find_brew_libmpv() -> str | None:
    """Return a libmpv path from a known Homebrew prefix, or None."""
    patterns = (
        ("libmpv.dylib", "libmpv.*.dylib")
        if sys.platform == "darwin"
        else ("libmpv.so", "libmpv.so.*")
    )
    for lib_dir in _BREW_LIB_DIRS:
        try:
            if not lib_dir.is_dir():
                continue
            for pattern in patterns:
                hits = sorted(lib_dir.glob(pattern))
                if hits:
                    return str(hits[0])
        except OSError:
            continue
    return None


# python-mpv calls ctypes.find_library("mpv") at import time. If libmpv
# isn't discoverable (no system mpv, or a CI-runner environment quirk),
# that raises OSError before any of OUR code runs — meaning the module
# can't even be imported for test discovery, IPC subcommands, or the
# `ytm doctor` command. We keep the import soft: substitute a stub when
# it fails so the module loads, and surface the real install instructions
# only when something actually tries to construct a Player.
class _MpvUnavailableError(RuntimeError):
    """Raised when python-mpv tried to load libmpv at module import and failed."""


_brew_libmpv: str | None = None
if sys.platform != "win32":
    import ctypes.util as _ctypes_util

    if _ctypes_util.find_library("mpv") is None:
        _brew_libmpv = _find_brew_libmpv()

try:
    if _brew_libmpv is not None:
        # Patch find_library only for the duration of the mpv import.
        _orig_find_library = _ctypes_util.find_library

        def _find_library_with_brew_mpv(name: str) -> str | None:
            if name == "mpv":
                return _brew_libmpv
            return _orig_find_library(name)

        _ctypes_util.find_library = _find_library_with_brew_mpv
        try:
            import mpv  # type: ignore[import-not-found]
        finally:
            _ctypes_util.find_library = _orig_find_library
    else:
        import mpv  # type: ignore[import-not-found]
except OSError as _exc:
    _IMPORT_ERROR_MSG = (
        "Cannot load libmpv. Install mpv:\n"
        "  Linux:   sudo apt install mpv libmpv-dev   (or your distro equivalent)\n"
        "  macOS:   brew install mpv\n"
        "  Windows: scoop install mpv  (or download libmpv-2.dll from\n"
        "           https://sourceforge.net/projects/mpv-player-windows/files/libmpv/\n"
        "           and place it on PATH)\n\n"
        f"Original ctypes error: {_exc}"
    )

    def _stub_mpv(*_args: Any, **_kwargs: Any) -> Any:
        raise _MpvUnavailableError(_IMPORT_ERROR_MSG)

    from types import SimpleNamespace as _SimpleNamespace

    mpv = _SimpleNamespace(MPV=_stub_mpv, ShutdownError=_MpvUnavailableError)  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Must match the stream_lavf_o set in Player._init_mpv: a file-local
# stream-lavf-o replaces the global one rather than adding to it.
_LAVF_CHUNKING = "request_size=10485760,multiple_requests=1"


def _bind_address(url: str) -> str | None:
    """Return the local address that keeps a signed stream on its IP family.

    googlevideo URLs carry the client IP they were issued for in ``ip=`` and
    answer 403 when the request comes from the other address family, which
    happens on dual-stack networks whose IPv4 and IPv6 exits differ.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    values = parse_qs(parts.query).get("ip")
    if not values:
        return None
    try:
        version = ipaddress.ip_address(values[0]).version
    except ValueError:
        return None
    return "0.0.0.0" if version == 4 else "::"


def _usable_ca_file(value: str | None) -> str | None:
    """Return the expanded CA bundle path, or None when it is unset or unusable.

    mpv given a broken ``tls-ca-file`` trusts nothing, so every stream would fail.
    """
    try:
        path = normalize_cafile(value)
        if path:
            ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cafile=path)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("Ignoring unusable CA bundle %s for playback: %s", value, exc)
        return None
    return path


def _build_windows_ca_file() -> str:
    """Write certifi's roots plus the Windows ROOT store to one PEM file.

    FFmpeg stops reading the Windows store once it is given a CA file, so
    certifi alone would drop roots that a company or the user installed.
    """
    import certifi

    check = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    pems = [certifi.contents()]
    for der, encoding, trust in ssl.enum_certificates("ROOT"):  # type: ignore[attr-defined]
        if encoding != "x509_asn":
            continue
        if trust is not True and ssl.Purpose.SERVER_AUTH.oid not in trust:
            continue
        try:
            # One malformed entry would make OpenSSL reject the whole file.
            check.load_verify_locations(cadata=der)
        except (ssl.SSLError, ValueError):
            logger.warning("Skipping a malformed certificate in the Windows ROOT store")
            continue
        pems.append(ssl.DER_cert_to_PEM_cert(der))
    pem = "\n".join(pems)
    ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=pem)
    data = pem.encode()

    # Unchanged is the usual case, and Windows refuses to replace a file that
    # another running instance has open.
    if CA_BUNDLE_FILE.is_file() and CA_BUNDLE_FILE.read_bytes() == data:
        return str(CA_BUNDLE_FILE)
    CA_BUNDLE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CA_BUNDLE_FILE.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, CA_BUNDLE_FILE)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise
    return str(CA_BUNDLE_FILE)


def _configure_tls_ca_file(instance: Any, ca_bundle: str | None) -> None:
    """Give mpv a CA bundle where its own default is not enough (#243).

    A usable ``SSL_CERT_FILE`` or ``[yt_dlp] ca_bundle`` applies on every
    platform. Otherwise only Windows needs one: ``curl-enabled=no`` routes
    streams through FFmpeg, whose older OpenSSL builds can lack default roots
    there. On failure mpv keeps its default.
    """
    ca_file = _usable_ca_file(os.environ.get("SSL_CERT_FILE")) or _usable_ca_file(ca_bundle)
    try:
        if not ca_file and sys.platform == "win32" and not instance["tls-ca-file"]:
            ca_file = _build_windows_ca_file()
        if ca_file:
            instance["tls-ca-file"] = ca_file
    except Exception:
        logger.warning("Could not set a CA bundle for playback", exc_info=True)


class PlayerEvent(StrEnum):
    """Events emitted by the Player."""

    TRACK_CHANGE = auto()
    TRACK_END = auto()
    POSITION_CHANGE = auto()
    ERROR = auto()
    VOLUME_CHANGE = auto()
    PAUSE_CHANGE = auto()
    SEEK = auto()


# Type alias for callback functions.
PlayerCallback = Callable[..., Any]


class Player:
    """Singleton audio player wrapping python-mpv.

    Configured for audio-only YouTube Music playback. Stream URLs are
    resolved externally (via StreamResolver) and passed directly to mpv.
    """

    _instance: Player | None = None
    _lock = threading.Lock()

    def __new__(cls) -> Player:
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self) -> None:
        if self._initialized:
            return
        self._initialized = True

        self._current_track: dict | None = None
        # Token of the play attempt that loaded _current_track (play()'s
        # ``attempt``), echoed in ERROR payloads so the app can tell a
        # failure of its current attempt from a late one.
        self._current_attempt: int | None = None
        self._callbacks: dict[PlayerEvent, list[PlayerCallback]] = {
            event: [] for event in PlayerEvent
        }
        self._loop: asyncio.AbstractEventLoop | None = None
        # Thread the loop runs on (recorded by set_event_loop); the Dock
        # policy is handed to the loop only when that is the main thread.
        self._loop_thread: threading.Thread | None = None
        # Context (captured when the loop is set, i.e. inside the running
        # Textual app) used to dispatch callbacks. Without it, callbacks
        # scheduled from mpv's thread run without Textual's ``active_app``
        # ContextVar, so any ``set_timer`` / ``run_worker`` they create
        # (e.g. history reporting on auto-advance) raises LookupError and
        # never fires. See set_event_loop / _dispatch.
        self._dispatch_context: contextvars.Context | None = None
        self._skip_lock = threading.Lock()
        # The gate belongs to the native worker, not its cancellable awaiter.
        self._command_lock = threading.Lock()
        self._command_generation = 0
        self._current_entry_id: int | None = None
        self._loading = False
        self._pending_end_events: list[tuple[Any, Any, Any, Any]] = []
        self._listened_attempt: int | None = None
        self._listen_end: Future[float] = Future()
        self._listen_end.set_result(0.0)
        self._core_idle = True
        self._listened_seconds = 0.0
        self._listening_since: float | None = None
        self._last_position_dispatch: float = 0.0
        # Strong references to dispatched async tasks so they aren't GC'd
        # before execution (the classic asyncio.create_task footgun).
        self._background_tasks: set[asyncio.Task] = set()

        self._mpv = self._init_mpv()

    def _init_mpv(self) -> Any:
        """Create and configure a new mpv instance.

        Sets LC_NUMERIC locale, creates the MPV process, enables gapless
        audio if configured, and registers property observers and the
        end-file event callback.

        Prerequisites: ``_end_file_skip``, ``_skip_lock``, and ``_callbacks``
        must already be initialised on *self* before calling this method.
        """
        # mpv segfaults if LC_NUMERIC is not C.  Textual's async runtime
        # resets locale, so we must force it immediately before mpv init.
        # On Windows, Python (3.5+) links ucrtbase.dll — calling setlocale on
        # the legacy msvcrt.dll does nothing.  locale.setlocale() targets the
        # correct CRT on every platform, but on Linux it can interact badly
        # with thread-local locale, so we use ctypes there.
        import ctypes
        import ctypes.util

        if sys.platform == "win32":
            locale.setlocale(locale.LC_NUMERIC, "C")
        else:
            if sys.platform == "darwin":
                _libc_name = "libSystem.B.dylib"
            else:
                _libc_name = ctypes.util.find_library("c") or "libc.so.6"
            _libc = ctypes.CDLL(_libc_name)
            _libc.setlocale.restype = ctypes.c_char_p
            _libc.setlocale.argtypes = [ctypes.c_int, ctypes.c_char_p]
            _libc.setlocale(locale.LC_NUMERIC, b"C")

        from ytm_player.config.settings import get_settings

        settings = get_settings()

        def _on_mpv_log(level: str, prefix: str, message: str) -> None:
            """Route mpv's internal log messages into our Python logger.

            python-mpv level strings: fatal / error / warn / info / v / debug / trace.
            We construct with loglevel='warn' so info/debug/trace are filtered
            out at the C side; this map handles the levels we actually receive.
            """
            py_level = {
                "fatal": logging.CRITICAL,
                "error": logging.ERROR,
                "warn": logging.WARNING,
                "info": logging.INFO,
            }.get(level, logging.DEBUG)
            logger.log(py_level, "mpv[%s]: %s", prefix, message.rstrip())

        instance = mpv.MPV(
            ytdl=False,
            video=False,
            terminal=False,
            input_default_bindings=False,
            input_vo_keyboard=False,
            # Interleaved float avoids CoreAudio channel-layout rejection (-50)
            # on planar floatp Opus/AAC output, preventing fallback to avfoundation.
            audio_format="float",
            # Fetch HTTPS streams in bounded 10 MiB Range chunks (yt-dlp's own
            # http_chunk_size for YouTube) over persistent connections, so
            # YouTube does not throttle open-ended GETs.
            stream_lavf_o=_LAVF_CHUNKING,
            log_handler=_on_mpv_log,
            loglevel="warn",
        )

        # Creating the mpv handle initialises Cocoa in-process, which promotes
        # this process to a foreground GUI app: macOS then shows a generic
        # "Python" Dock tile that bounces indefinitely, because nothing ever
        # signals that app launch finished.  Demote it now that mpv is up —
        # doing this earlier is useless, since libmpv re-promotes it.
        self._apply_dock_policy()

        # mpv 0.42+ can fetch HTTP through its own curl backend, which ignores
        # stream-lavf-o.  The option does not exist on older mpv, so it cannot
        # be a constructor argument.
        try:
            instance["curl-max-request-size"] = 10485760
        except AttributeError:
            logger.debug("curl-max-request-size not available on this mpv")

        _configure_tls_ca_file(instance, settings.yt_dlp.ca_bundle)

        # Enable gapless playback if configured.
        if settings.playback.gapless:
            try:
                instance["gapless-audio"] = "yes"
            except Exception:
                logger.debug("Failed to enable gapless-audio")

        # Register mpv property observers and event handlers.
        instance.observe_property("time-pos", self._on_time_pos_change)
        instance.observe_property("pause", self._on_pause_change)

        def on_core_idle(_name: str, idle: bool | None) -> None:
            # core-idle includes pause, buffering and an uninitialised stream.
            # mpv also changes it for seeks made outside the app.
            with self._skip_lock:
                if idle is None or instance is not getattr(self, "_mpv", None):
                    return
                self._core_idle = idle
                if idle:
                    self._freeze_listen_time()
                elif not self._listen_end.done() and self._listening_since is None:
                    self._listening_since = time.monotonic()

        instance.observe_property("core-idle", on_core_idle)

        @instance.event_callback("end-file")
        def _on_end_file(event: Any) -> None:
            self._handle_end_file(instance, event)

        return instance

    def _handle_end_file(self, instance: Any, event: Any) -> None:
        """Match native events by entry ID, never by an expected event count."""
        data = getattr(event, "data", None)
        reason = getattr(data, "reason", None)
        entry_id = getattr(data, "playlist_entry_id", None)
        self._end_file_data(instance, reason, entry_id, getattr(data, "error", None))

    def _end_file_data(self, instance: Any, reason: Any, entry_id: Any, error: Any) -> None:
        with self._skip_lock:
            if instance is not self._mpv:
                return
            # End the physical load even if a queued command already retired
            # its logical track, or the replacement loadfile is still in flight.
            if (
                isinstance(entry_id, int)
                and entry_id == self._current_entry_id
                and reason in (0, 2, 4)
            ):
                self._end_listen_time()
            if self._loading:
                # loadfile's reply and its end-file can arrive in either order.
                # Copy scalar fields; the native event's storage is temporary.
                self._pending_end_events.append((instance, reason, entry_id, error))
                return
            if (
                not isinstance(entry_id, int)
                or entry_id != self._current_entry_id
                or self._current_track is None
                or reason not in (0, 4)
            ):
                return
            payload = {
                "reason": reason,
                "track": self._current_track,
                "attempt": self._current_attempt,
            }
            self._current_track = None
            self._current_attempt = None
            self._current_entry_id = None
        if reason == 4:
            payload["error"] = error
            self._dispatch(PlayerEvent.ERROR, payload)
        else:
            self._dispatch(PlayerEvent.TRACK_END, payload)

    def _get_loop(self) -> asyncio.AbstractEventLoop | None:
        """Get the event loop, using the cached reference.

        Only ``set_event_loop()`` should write ``self._loop``.  If the
        cached loop is closed we return None but never clobber the field
        — otherwise a transient closed-loop check from mpv's callback
        thread would permanently destroy the reference.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return None
        return loop

    def set_event_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Explicitly set the asyncio event loop for callback dispatch.

        Also snapshots the current contextvars context. This is called from
        inside the running Textual app, so the snapshot carries Textual's
        ``active_app`` ContextVar; dispatching callbacks within it lets the
        timers/workers they spawn (history reporting, etc.) run correctly
        even though the event originates on mpv's callback thread.
        """
        self._loop = loop
        self._loop_thread = threading.current_thread()
        try:
            self._dispatch_context = contextvars.copy_context()
        except Exception:
            self._dispatch_context = None

    def _apply_dock_policy(self) -> None:
        """Run hide_dock_icon() on the main thread, or not at all.

        AppKit is main-thread-only. The startup call from __init__ is
        already on the main thread; the one after an mpv recovery comes
        from the worker thread running _play_sync and is handed to the
        app's event loop, which runs on the main thread. Without such a
        route the policy is skipped rather than applied from the worker.
        """
        if threading.current_thread() is threading.main_thread():
            hide_dock_icon()
            return
        loop = self._get_loop()
        if loop is not None and self._loop_thread is threading.main_thread():
            try:
                loop.call_soon_threadsafe(hide_dock_icon)
                return
            except RuntimeError:
                pass  # loop closed between the check and the call
        logger.debug("No main-thread route for the macOS Dock policy; leaving it")

    # ── Callback registration ───────────────────────────────────────

    def on(self, event: PlayerEvent, callback: PlayerCallback) -> None:
        """Register a callback for a player event (no duplicates)."""
        if callback not in self._callbacks[event]:
            self._callbacks[event].append(callback)

    def off(self, event: PlayerEvent, callback: PlayerCallback) -> None:
        """Unregister a callback for a player event."""
        try:
            self._callbacks[event].remove(callback)
        except ValueError:
            pass

    def clear_callbacks(self) -> None:
        """Remove all registered callbacks."""
        for event in PlayerEvent:
            self._callbacks[event].clear()

    def _dispatch(self, event: PlayerEvent, *args: Any, command: int | None = None) -> None:
        """Dispatch an event to all registered callbacks.

        If an asyncio event loop is available, callbacks are scheduled
        via call_soon_threadsafe to bridge from mpv's thread.
        """
        loop = self._get_loop()

        def still_current() -> bool:
            with self._skip_lock:
                return command is None or (
                    command == self._command_generation and self._current_track is not None
                )

        def _schedule_async(coro_fn: Any, call_args: tuple) -> None:
            """Create a task for an async callback with error handling."""

            async def _safe_wrapper() -> None:
                try:
                    if still_current():
                        await coro_fn(*call_args)
                except Exception:
                    logger.exception("Async callback failed (event=%s)", event)

            task = asyncio.create_task(_safe_wrapper())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        def _safe_sync(sync_fn: Any, call_args: tuple) -> None:
            """Run a sync callback with error handling on the event loop."""
            try:
                if still_current():
                    sync_fn(*call_args)
            except Exception:
                logger.exception("Sync callback failed (event=%s)", event)

        for cb in list(self._callbacks[event]):
            try:
                if loop is not None and not loop.is_closed():
                    ctx = self._dispatch_context
                    if asyncio.iscoroutinefunction(cb):
                        if ctx is not None:
                            loop.call_soon_threadsafe(_schedule_async, cb, args, context=ctx)
                        else:
                            loop.call_soon_threadsafe(_schedule_async, cb, args)
                    elif ctx is not None:
                        loop.call_soon_threadsafe(_safe_sync, cb, args, context=ctx)
                    else:
                        loop.call_soon_threadsafe(_safe_sync, cb, args)
                else:
                    # No loop: only sync callbacks can run; skip async ones.
                    if asyncio.iscoroutinefunction(cb):
                        logger.warning(
                            "Dropping async %s callback — no event loop available", event
                        )
                    else:
                        if still_current():
                            cb(*args)
            except Exception:
                logger.exception("Failed to schedule %s callback", event)

    # ── mpv observers ───────────────────────────────────────────────

    def _on_time_pos_change(self, _name: str, value: float | None) -> None:
        if value is not None:
            # Throttle position dispatches to ~2 per second (lyrics + UI).
            now = time.monotonic()
            if now - self._last_position_dispatch < 0.4:
                return
            self._last_position_dispatch = now
            self._dispatch(PlayerEvent.POSITION_CHANGE, value)

    def _on_pause_change(self, _name: str, value: bool | None) -> None:
        if value is not None:
            self._dispatch(PlayerEvent.PAUSE_CHANGE, value)

    # ── Properties ──────────────────────────────────────────────────

    @property
    def is_playing(self) -> bool:
        """True if a track is loaded and not paused."""
        try:
            return not self._mpv.pause and not self._mpv.idle_active
        except mpv.ShutdownError:
            return False

    @property
    def is_paused(self) -> bool:
        try:
            return bool(self._mpv.pause)
        except mpv.ShutdownError:
            return False

    @property
    def current_track(self) -> dict | None:
        return self._current_track

    @property
    def current_attempt(self) -> int | None:
        return self._current_attempt

    def _freeze_listen_time(self) -> None:
        """Finish the active interval under _skip_lock."""
        if self._listening_since is not None:
            self._listened_seconds += time.monotonic() - self._listening_since
            self._listening_since = None

    def _end_listen_time(self) -> None:
        """Seal this load's clock under _skip_lock at its native handoff."""
        self._freeze_listen_time()
        if not self._listen_end.done():
            self._listen_end.set_result(self._listened_seconds)

    @property
    def listen_end(self) -> Future[float]:
        """Final duration for this particular load, safe to retain across replacements."""
        with self._skip_lock:
            return self._listen_end

    @property
    def listened_attempt(self) -> int | None:
        """The load whose clock is retained, even after EOF or Stop."""
        with self._skip_lock:
            return self._listened_attempt

    @property
    def listened_seconds(self) -> float:
        """Time mpv spent actively playing the last load, retained through EOF."""
        with self._skip_lock:
            elapsed = self._listened_seconds
            if self._listening_since is not None:
                elapsed += time.monotonic() - self._listening_since
            return elapsed

    @property
    def position(self) -> float:
        """Current playback position in seconds."""
        try:
            pos = self._mpv.time_pos
            return float(pos) if pos is not None else 0.0
        except mpv.ShutdownError:
            return 0.0

    @property
    def duration(self) -> float:
        """Duration of the current track in seconds."""
        try:
            dur = self._mpv.duration
            return float(dur) if dur is not None else 0.0
        except mpv.ShutdownError:
            return 0.0

    @property
    def volume(self) -> int:
        """Current volume level (0-100)."""
        try:
            vol = self._mpv.volume
            return int(vol) if vol is not None else 0
        except mpv.ShutdownError:
            return 0

    # ── Playback control ────────────────────────────────────────────

    async def play(self, url: str, track_info: dict, attempt: int | None = None) -> None:
        """Play a stream URL with associated track metadata.

        ``attempt`` identifies this play request. Failures are never
        raised: a load failure here and a stream failure mpv reports
        later via end-file are each reported exactly once as an ERROR
        event whose payload carries the request's track and ``attempt``.
        """
        with self._skip_lock:
            self._command_generation += 1
            command = self._command_generation
            self._current_track = None
            self._current_attempt = None
        try:
            await asyncio.to_thread(self._load_owned, command, url, track_info, attempt)
        except asyncio.CancelledError:
            with self._skip_lock:
                if command != self._command_generation:
                    raise
                self._command_generation += 1
                stopped = self._command_generation
                self._current_track = None
                self._current_attempt = None
            # Cancellation cannot release a native worker's gate. A stop
            # follows that worker, unless a newer command supersedes it.
            task = asyncio.create_task(asyncio.to_thread(self._stop_owned, stopped))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            raise

    def _load_owned(self, command: int, url: str, track: dict, attempt: int | None) -> None:
        # Lock order: native gate, then short state lock. Native calls never
        # hold the state lock; callbacks take only the state lock.
        with self._command_lock:
            with self._skip_lock:
                if command != self._command_generation:
                    return
                # A queued command has no effect on the file mpv is playing.
                # Only the worker that wins the native gate owns this handoff.
                self._loading = True
                self._pending_end_events.clear()
            self._finish_load(command, url, track, attempt)

    def _finish_load(self, command: int, url: str, track: dict, attempt: int | None) -> None:
        try:
            entry_id = self._play_sync(url)
        except Exception as exc:
            with self._skip_lock:
                self._end_listen_time()
                self._current_entry_id = None
                self._loading = False
                self._pending_end_events.clear()
                if command != self._command_generation:
                    return
            logger.exception("Failed to play %s", track.get("video_id", "?"))
            self._dispatch(
                PlayerEvent.ERROR,
                {"reason": "load", "error": exc, "track": track, "attempt": attempt},
            )
            return
        with self._skip_lock:
            self._end_listen_time()
            self._current_entry_id = None
            self._loading = False
            pending = self._pending_end_events
            self._pending_end_events = []
            if command != self._command_generation:
                return
            self._listen_end = Future()
            self._listened_attempt = attempt
            self._listened_seconds = 0.0
            self._listening_since = None if self._core_idle else time.monotonic()
            self._current_track = track
            self._current_attempt = attempt
            self._current_entry_id = entry_id
        for instance, reason, entry, error in pending:
            self._end_file_data(instance, reason, entry, error)
        with self._skip_lock:
            accepted = command == self._command_generation and self._current_track is not None
        if accepted:
            self._dispatch(PlayerEvent.TRACK_CHANGE, track, command=command)

    def _play_sync(self, url: str) -> int:
        """Load and retain mpv's ID (python-mpv's play helper discards it)."""
        try:
            result = self._loadfile(url)
        except mpv.ShutdownError:
            logger.warning("mpv crashed, attempting recovery...")
            if self._try_recover():
                result = self._loadfile(url)
            else:
                raise RuntimeError("mpv recovery failed")
        entry_id = result.get("playlist_entry_id") if isinstance(result, dict) else None
        if not isinstance(entry_id, int):
            # Older mpv versions don't return command result data. The gate
            # still owns the command, so the single loaded entry is ours.
            entry_id = self._mpv.playlist[0]["id"]
        if not isinstance(entry_id, int):
            raise RuntimeError("mpv did not identify the loaded playlist entry")
        self._mpv.pause = False
        return entry_id

    def _loadfile(self, url: str) -> Any:
        bind = _bind_address(url)
        if bind is None:
            return self._mpv.command("loadfile", url)
        # Pin the connection to the URL's IP family for this file only.
        # FFmpeg's TCP local_addr does the binding (FFmpeg 6.1+; older FFmpeg
        # ignores it), and mpv 0.42+'s curl backend, which would bypass it,
        # is turned off for this file. Named arguments keep working across
        # mpv's positional loadfile change in 0.38.
        options = f"stream-lavf-o=[{_LAVF_CHUNKING},local_addr={bind}]"
        if "curl-enabled" in self._mpv.options:
            options = "curl-enabled=no," + options
        return self._mpv.command("loadfile", url=url, flags="replace", options=options)

    async def pause(self) -> None:
        try:
            self._mpv.pause = True
        except mpv.ShutdownError:
            pass

    async def resume(self) -> None:
        try:
            self._mpv.pause = False
        except mpv.ShutdownError:
            pass

    async def toggle_pause(self) -> None:
        try:
            self._mpv.pause = not self._mpv.pause
        except mpv.ShutdownError:
            pass

    async def stop(self) -> None:
        with self._skip_lock:
            self._command_generation += 1
            command = self._command_generation
            self._current_track = None
            self._current_attempt = None
        await asyncio.shield(asyncio.to_thread(self._stop_owned, command))

    def _stop_owned(self, command: int) -> None:
        with self._command_lock:
            with self._skip_lock:
                if command != self._command_generation:
                    return
            try:
                self._mpv.stop()
            except mpv.ShutdownError:
                pass
            finally:
                with self._skip_lock:
                    self._end_listen_time()
                    self._current_entry_id = None

    def _clamp_seek_target(self, target: float) -> float:
        """Clamp a seek target to [0, duration] (duration 0.0 = unknown)."""
        duration = self.duration
        if duration > 0:
            target = min(target, duration)
        return max(0.0, target)

    async def seek(self, seconds: float) -> None:
        """Seek relative to the current position."""
        try:
            # mpv applies the seek asynchronously — dispatch the clamped
            # requested target; the position poll corrects any drift.
            target = self._clamp_seek_target(self.position + seconds)
            self._mpv.seek(seconds, reference="relative")
            self._dispatch(PlayerEvent.SEEK, target)
        except mpv.ShutdownError:
            pass
        except SystemError:
            # mpv rejects a seek while no file is loaded: idle, or a track
            # whose stream is still opening. There is nothing to seek in.
            logger.debug("Seek ignored: mpv has no file loaded")

    async def seek_absolute(self, seconds: float) -> bool:
        """Seek to an absolute position in seconds.

        Returns False when the seek was dropped (see ``seek``), so a caller
        that depends on the new position does not take it as applied.
        """
        try:
            target = self._clamp_seek_target(seconds)
            self._mpv.seek(seconds, reference="absolute")
            self._dispatch(PlayerEvent.SEEK, target)
        except mpv.ShutdownError:
            return False
        except SystemError:
            # Same as seek(): no file is loaded, so the seek is dropped.
            logger.debug("Seek ignored: mpv has no file loaded")
            return False
        return True

    async def seek_start(self) -> None:
        """Seek to the beginning of the track."""
        await self.seek_absolute(0.0)

    async def set_volume(self, level: int) -> None:
        """Set volume to a specific level (clamped to 0-100)."""
        level = max(0, min(100, level))
        try:
            self._mpv.volume = level
        except mpv.ShutdownError:
            return
        self._dispatch(PlayerEvent.VOLUME_CHANGE, level)

    async def change_volume(self, delta: int) -> None:
        """Adjust volume by a relative amount."""
        await self.set_volume(self.volume + delta)

    async def mute(self) -> None:
        """Toggle mute state."""
        try:
            self._mpv.mute = not self._mpv.mute
        except mpv.ShutdownError:
            pass

    # ── Health & Recovery ────────────────────────────────────────────

    @property
    def is_healthy(self) -> bool:
        """Check if the mpv instance is responsive."""
        try:
            _ = self._mpv.idle_active
            return True
        except (mpv.ShutdownError, OSError):
            return False

    def _try_recover(self) -> bool:
        """Attempt to re-create the mpv instance after a crash."""
        try:
            logger.info("Re-initializing mpv instance...")
            with self._skip_lock:
                self._current_entry_id = None
                self._core_idle = True
                self._pending_end_events.clear()
            self._mpv = self._init_mpv()

            # Restore volume if possible.
            if self._loop and not self._loop.is_closed():
                try:
                    from ytm_player.config.settings import get_settings

                    self._mpv.volume = get_settings().playback.default_volume
                except Exception:
                    self._mpv.volume = 80

            logger.info("mpv recovery successful")
            return True
        except Exception:
            logger.exception("mpv recovery failed")
            return False

    # ── Lifecycle ───────────────────────────────────────────────────

    def shutdown(self) -> None:
        """Terminate the mpv instance. Call on application exit."""
        try:
            self._mpv.terminate()
        except mpv.ShutdownError:
            pass
        with Player._lock:
            Player._instance = None
