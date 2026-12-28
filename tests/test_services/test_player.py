"""Player command ordering, native event identity, dispatch and recovery tests."""

from __future__ import annotations

import asyncio
import logging
import os
import ssl
import sys
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import certifi
import pytest


@pytest.fixture
def player(monkeypatch):
    """Construct a Player with mpv fully mocked, reset singleton on teardown."""
    from ytm_player.services.player import Player

    # Reset the singleton so each test gets a fresh instance.
    Player._instance = None

    mock_mpv_instance = MagicMock()
    mock_mpv_instance.command.return_value = {"playlist_entry_id": 10}
    mock_mpv_instance.volume = 80
    mock_mpv_instance.pause = False
    mock_mpv_class = MagicMock(return_value=mock_mpv_instance)

    # Patch the mpv proxy on the player module — works whether mpv is the
    # real python-mpv module or the stub substituted when libmpv is absent.
    monkeypatch.setattr("ytm_player.services.player.mpv.MPV", mock_mpv_class)

    p = Player()
    p._mpv = mock_mpv_instance  # ensure tests use the mock
    yield p
    Player._instance = None


async def test_listening_clock_follows_active_audio_across_seeks_pause_and_eof(player, monkeypatch):
    from ytm_player.app._ipc import IPCMixin

    now = 10.0
    monkeypatch.setattr("ytm_player.services.player.time", SimpleNamespace(monotonic=lambda: now))
    native = player._mpv
    idle = dict(call.args for call in native.observe_property.call_args_list)["core-idle"]
    native.duration = 300
    native.time_pos = 0
    await player.play("track", {"video_id": "same"}, attempt=1)
    now = 14.0  # opening the stream
    assert player.listened_seconds == 0
    idle("core-idle", False)
    now = 20.0
    assert await player.seek_absolute(280.0)
    assert player.listened_seconds == 6
    native.time_pos = 280
    assert await IPCMixin._ipc_seek(SimpleNamespace(player=player), {"offset": "-200"}) == {
        "ok": True
    }
    native.seek.assert_called_with(-200.0, reference="relative")
    now = 23.0
    idle("core-idle", True)  # pause or buffering
    native.seek(230, "absolute")  # seek made directly on the native handle
    now = 150.0
    assert player.listened_seconds == 9
    idle("core-idle", False)
    now = 154.0
    player._end_file_data(native, 0, 10, None)
    now = 180.0  # app's EOF callback runs late
    assert player.listened_seconds == 13

    idle("core-idle", True)
    await player.play("track", {"video_id": "same"}, attempt=2)
    assert player.listened_seconds == 0
    idle("core-idle", False)
    now = 183.0
    assert player.listened_seconds == 3


class TestPlayCurrentTrackLocking:
    """C1: play()/stop() must clear _current_track under _skip_lock."""

    async def test_play_error_path_clears_current_track_under_lock(self, player):
        """If _play_sync raises, _current_track must be cleared atomically.

        The bug: clearing _current_track outside _skip_lock races with
        mpv's end-file callback, which reads _current_track to decide
        whether to dispatch TRACK_END.
        """
        from ytm_player.services.player import PlayerEvent

        # Pretend a previous track is still loaded.
        player._current_track = {"video_id": "prev", "title": "Prev"}

        # Track lock acquisitions during the failure path.
        original_lock = player._skip_lock
        lock_acquisitions: list[bool] = []

        class TrackingLock:
            def __enter__(self):
                lock_acquisitions.append(True)
                original_lock.__enter__()
                return self

            def __exit__(self, *args):
                original_lock.__exit__(*args)

        player._skip_lock = TrackingLock()

        def fail_sync(url):
            raise RuntimeError("simulated mpv failure")

        # Subscribe to ERROR events to confirm dispatch happens.
        errors: list = []
        player.on(PlayerEvent.ERROR, lambda exc: errors.append(exc))

        with patch.object(player, "_play_sync", side_effect=fail_sync):
            await player.play("http://stream", {"video_id": "new", "title": "New"})

        # After failure: _current_track should be cleared.
        assert player._current_track is None, "play() error path must clear _current_track"
        # Lock should have been acquired at least twice (once for the play
        # setup, once for the cleanup).
        assert len(lock_acquisitions) >= 2, (
            f"expected >=2 lock acquisitions (setup + error cleanup), got {len(lock_acquisitions)}"
        )
        # ERROR event should have fired.
        assert len(errors) == 1


class TestTryRecoverState:
    """Regression: _try_recover() must NOT clear _current_track.

    _try_recover is only ever called from within play(), which has already
    set _current_track to the new track being started. Clearing it breaks
    MPRIS, Discord, Last.fm, and the _on_end_file guard for the recovered
    track — auto-advance silently breaks until the next manual play.
    """

    def test_try_recover_preserves_current_track(self, player):
        """Regression: _try_recover must NOT clear _current_track.

        It's only called from play() which has already set _current_track
        to the new track we're starting. Clearing it would break MPRIS,
        Discord, and the _on_end_file guard for the recovered track.
        """
        player._current_track = {"video_id": "abc", "title": "X"}
        player._current_entry_id = 7

        new_mock_mpv = MagicMock()
        new_mock_mpv.volume = 80
        with patch.object(player, "_init_mpv", return_value=new_mock_mpv):
            ok = player._try_recover()

        assert ok is True
        assert player._current_track == {"video_id": "abc", "title": "X"}, (
            "_try_recover must NOT clear _current_track"
        )
        assert player._current_entry_id is None

    async def test_play_with_recovery_keeps_current_track_set(self, player):
        """End-to-end: play() → _play_sync raises ShutdownError → _try_recover
        succeeds → second mpv.play() succeeds → _current_track is the new track,
        NOT None.
        """
        # Use the mpv proxy from services.player so this test works whether
        # libmpv is genuinely importable or replaced with the stub.
        from ytm_player.services.player import mpv as _mpv

        # First mpv.play() raises ShutdownError; second succeeds.
        player._mpv.command = MagicMock(side_effect=_mpv.ShutdownError("simulated crash"))
        player._mpv.pause = False

        # _try_recover replaces _mpv with a fresh instance.
        new_mpv = MagicMock()
        new_mpv.command = MagicMock(return_value={"playlist_entry_id": 11})
        new_mpv.pause = False
        player._init_mpv = MagicMock(return_value=new_mpv)
        player._loop = None  # Skip volume restore branch.

        track = {"video_id": "abc", "title": "X"}
        await player.play("http://example.com/stream", track)

        assert player._current_track == track, (
            "After successful recovery, _current_track must reflect the new track"
        )


class TestPlayerMpvLogHandler:
    """The Player must construct mpv.MPV with log_handler + loglevel='warn'.

    Without these kwargs, libmpv's internal warnings and errors vanish
    silently. Routing them through our Python logger puts them in
    ytm.log so ytm doctor's 'Recent mpv warnings/errors' section can
    surface them.
    """

    def test_mpv_constructed_with_log_handler_and_warn_loglevel(self, monkeypatch):
        """Verify _init_mpv passes log_handler=callable + loglevel='warn'."""
        from unittest.mock import MagicMock

        from ytm_player.services.player import Player

        captured: dict[str, dict[str, object]] = {}

        def fake_mpv_ctor(*_args: object, **kwargs: object) -> MagicMock:
            captured["kwargs"] = kwargs
            instance = MagicMock()
            instance.volume = 80
            instance.pause = False
            return instance

        monkeypatch.setattr("ytm_player.services.player.mpv.MPV", fake_mpv_ctor)

        Player._instance = None
        try:
            Player()
        finally:
            Player._instance = None

        kwargs = captured.get("kwargs") or {}
        assert "log_handler" in kwargs, (
            f"log_handler kwarg missing from mpv.MPV(...): got {sorted(kwargs)!r}"
        )
        assert callable(kwargs["log_handler"]), "log_handler must be callable"
        assert kwargs.get("loglevel") == "warn", (
            f"expected loglevel='warn', got {kwargs.get('loglevel')!r}"
        )

    def test_mpv_log_handler_routes_to_python_logger(self, monkeypatch, caplog):
        """The log_handler callback must emit through Python logging at the
        right level for each mpv level string."""
        from unittest.mock import MagicMock

        from ytm_player.services.player import Player

        captured_handler: dict[str, object] = {}

        def fake_mpv_ctor(*_args: object, **kwargs: object) -> MagicMock:
            captured_handler["handler"] = kwargs.get("log_handler")
            instance = MagicMock()
            instance.volume = 80
            instance.pause = False
            return instance

        monkeypatch.setattr("ytm_player.services.player.mpv.MPV", fake_mpv_ctor)

        Player._instance = None
        try:
            Player()
        finally:
            Player._instance = None

        handler = captured_handler.get("handler")
        assert callable(handler)

        with caplog.at_level("DEBUG", logger="ytm_player.services.player"):
            handler("warn", "ao", "format mismatch detected")
            handler("error", "file", "cannot open")
            handler("info", "demuxer", "stream opened")

        # Each mpv level should appear with the mpv[prefix] format.
        records = [r for r in caplog.records if r.name == "ytm_player.services.player"]
        messages = [r.getMessage() for r in records]
        assert any("mpv[ao]:" in m and "format mismatch" in m for m in messages), (
            f"warn message not routed: {messages!r}"
        )
        assert any("mpv[file]:" in m and "cannot open" in m for m in messages), (
            f"error message not routed: {messages!r}"
        )
        assert any("mpv[demuxer]:" in m and "stream opened" in m for m in messages), (
            f"info message not routed: {messages!r}"
        )

    def test_mpv_constructed_with_chunked_http(self, monkeypatch):
        """Verify _init_mpv bounds HTTP request size on both mpv HTTP backends."""
        from unittest.mock import MagicMock

        from ytm_player.services.player import Player

        captured: dict[str, dict[str, object]] = {}

        instance = MagicMock()
        instance.volume = 80
        instance.pause = False

        def fake_mpv_ctor(*_args: object, **kwargs: object) -> MagicMock:
            captured["kwargs"] = kwargs
            return instance

        monkeypatch.setattr("ytm_player.services.player.mpv.MPV", fake_mpv_ctor)

        Player._instance = None
        try:
            Player()
        finally:
            Player._instance = None

        kwargs = captured.get("kwargs") or {}
        assert kwargs.get("audio_format") == "float"
        assert kwargs.get("stream_lavf_o") == "request_size=10485760,multiple_requests=1"
        # Not a constructor option: it does not exist before mpv 0.42.
        assert "curl_max_request_size" not in kwargs
        instance.__setitem__.assert_any_call("curl-max-request-size", 10485760)

    def test_mpv_init_survives_missing_curl_option(self, monkeypatch):
        """mpv older than 0.42 has no curl-max-request-size; startup must not break."""
        from unittest.mock import MagicMock

        from ytm_player.services.player import Player

        def fake_setitem(name: str, _value: object) -> None:
            if name == "curl-max-request-size":
                raise AttributeError("mpv option does not exist")

        instance = MagicMock()
        instance.volume = 80
        instance.pause = False
        instance.__setitem__.side_effect = fake_setitem

        monkeypatch.setattr("ytm_player.services.player.mpv.MPV", lambda *_a, **_k: instance)

        Player._instance = None
        try:
            player = Player()
            assert player._mpv is instance
        finally:
            Player._instance = None


class TestSeekDispatch:
    """T10: seek/seek_absolute must dispatch PlayerEvent.SEEK with the
    requested target, clamped to [0, duration]."""

    async def test_seek_relative_dispatches_target(self, player):
        from ytm_player.services.player import PlayerEvent

        player._mpv.time_pos = 30.0
        player._mpv.duration = 300.0
        received: list[float] = []
        player.on(PlayerEvent.SEEK, received.append)

        await player.seek(15.0)

        assert received == [45.0]
        player._mpv.seek.assert_called_once_with(15.0, reference="relative")

    async def test_seek_relative_clamps_below_zero(self, player):
        from ytm_player.services.player import PlayerEvent

        player._mpv.time_pos = 5.0
        player._mpv.duration = 300.0
        received: list[float] = []
        player.on(PlayerEvent.SEEK, received.append)

        await player.seek(-30.0)

        assert received == [0.0]

    async def test_seek_relative_clamps_to_duration(self, player):
        from ytm_player.services.player import PlayerEvent

        player._mpv.time_pos = 290.0
        player._mpv.duration = 300.0
        received: list[float] = []
        player.on(PlayerEvent.SEEK, received.append)

        await player.seek(60.0)

        assert received == [300.0]

    async def test_seek_absolute_dispatches_target(self, player):
        from ytm_player.services.player import PlayerEvent

        player._mpv.duration = 300.0
        received: list[float] = []
        player.on(PlayerEvent.SEEK, received.append)

        await player.seek_absolute(90.0)

        assert received == [90.0]
        player._mpv.seek.assert_called_once_with(90.0, reference="absolute")

    async def test_seek_absolute_unknown_duration_does_not_clamp(self, player):
        from ytm_player.services.player import PlayerEvent

        player._mpv.duration = None  # duration unknown → 0.0 → no upper clamp
        received: list[float] = []
        player.on(PlayerEvent.SEEK, received.append)

        await player.seek_absolute(90.0)

        assert received == [90.0]

    async def test_seek_on_dead_mpv_does_not_dispatch(self, player):
        from ytm_player.services.player import PlayerEvent
        from ytm_player.services.player import mpv as _mpv

        received: list[float] = []
        player.on(PlayerEvent.SEEK, received.append)
        player._mpv.seek.side_effect = _mpv.ShutdownError("dead")

        await player.seek_absolute(10.0)

        assert received == []


# ── Shared helpers for the transport / dispatch / end-file tests ────────


class _DeadMpv:
    """mpv stand-in whose every attribute get/set raises ShutdownError.

    Simulates an mpv instance that has shut down (crashed / terminated).
    Every access — reading ``pause``, assigning ``volume``, calling
    ``stop()`` — raises, exercising the graceful-degrade guards.
    """

    def __init__(self, exc: BaseException) -> None:
        object.__setattr__(self, "_exc", exc)

    def __getattr__(self, name: str):
        raise object.__getattribute__(self, "_exc")

    def __setattr__(self, name: str, value) -> None:
        raise object.__getattribute__(self, "_exc")


def _dead_mpv() -> _DeadMpv:
    """A _DeadMpv that raises the module's real ShutdownError type."""
    from ytm_player.services.player import mpv as _mpv

    return _DeadMpv(_mpv.ShutdownError("mpv is dead"))


def _end_file_event(reason: int | None, entry_id: int = 10) -> SimpleNamespace:
    """Build a fake mpv end-file event with ``event.data.reason``."""
    return SimpleNamespace(data=SimpleNamespace(reason=reason, playlist_entry_id=entry_id))


@pytest.fixture
def player_with_end_file(monkeypatch):
    """A Player plus the real ``_on_end_file`` closure registered by _init_mpv.

    ``event_callback`` is replaced with a decorator that returns the wrapped
    function unchanged and records it, so the test can invoke the true
    ``_on_end_file`` closure (which closes over the Player's live state).
    """
    from ytm_player.services.player import Player

    Player._instance = None

    captured: dict[str, object] = {}

    mock_mpv_instance = MagicMock()
    mock_mpv_instance.command.return_value = {"playlist_entry_id": 10}
    mock_mpv_instance.volume = 80
    mock_mpv_instance.pause = False

    def event_callback(name: str):
        def decorator(fn):
            captured[name] = fn
            return fn

        return decorator

    mock_mpv_instance.event_callback = event_callback
    monkeypatch.setattr(
        "ytm_player.services.player.mpv.MPV",
        MagicMock(return_value=mock_mpv_instance),
    )

    p = Player()
    p._mpv = mock_mpv_instance
    yield p, captured["end-file"]
    Player._instance = None


# ── Transport operations (healthy mpv) ─────────────────────────────────


class TestTransportOps:
    """Direct behaviour of pause/resume/stop/seek/volume/mute on a live mpv."""

    async def test_pause_sets_mpv_pause_true(self, player):
        player._mpv.pause = False
        await player.pause()
        assert player._mpv.pause is True

    async def test_resume_sets_mpv_pause_false(self, player):
        player._mpv.pause = True
        await player.resume()
        assert player._mpv.pause is False

    async def test_toggle_pause_flips_state(self, player):
        player._mpv.pause = False
        await player.toggle_pause()
        assert player._mpv.pause is True
        await player.toggle_pause()
        assert player._mpv.pause is False

    async def test_stop_clears_track_and_invalidates_entry(self, player):
        player._current_track = {"video_id": "abc", "title": "X"}
        player._current_entry_id = 10
        await player.stop()
        assert player._current_track is None
        assert player._current_entry_id is None
        player._mpv.stop.assert_called_once()

    async def test_stop_when_idle_stays_idle(self, player):
        player._current_track = None
        await player.stop()
        assert player._current_entry_id is None
        player._mpv.stop.assert_called_once()

    async def test_seek_relative(self, player):
        await player.seek(10.0)
        player._mpv.seek.assert_called_once_with(10.0, reference="relative")

    async def test_seek_absolute(self, player):
        await player.seek_absolute(30.0)
        player._mpv.seek.assert_called_once_with(30.0, reference="absolute")

    async def test_seek_start_seeks_to_zero_absolute(self, player):
        await player.seek_start()
        player._mpv.seek.assert_called_once_with(0.0, reference="absolute")

    async def test_set_volume_clamps_high_and_dispatches(self, player):
        from ytm_player.services.player import PlayerEvent

        vols: list[int] = []
        player.on(PlayerEvent.VOLUME_CHANGE, lambda v: vols.append(v))
        await player.set_volume(150)
        assert player._mpv.volume == 100
        assert vols == [100]

    async def test_set_volume_clamps_low(self, player):
        await player.set_volume(-10)
        assert player._mpv.volume == 0

    async def test_change_volume_relative(self, player):
        player._mpv.volume = 50
        await player.change_volume(10)
        assert player._mpv.volume == 60

    async def test_mute_toggles(self, player):
        player._mpv.mute = False
        await player.mute()
        assert player._mpv.mute is True
        await player.mute()
        assert player._mpv.mute is False


# ── _dispatch: mpv-thread → asyncio bridge ─────────────────────────────


class TestDispatchBridge:
    """The _dispatch bridge from mpv's callback thread to the event loop."""

    async def test_sync_callback_runs_inline_without_loop(self, player):
        from ytm_player.services.player import PlayerEvent

        received: list = []
        player._loop = None
        player.on(PlayerEvent.VOLUME_CHANGE, lambda v: received.append(v))
        player._dispatch(PlayerEvent.VOLUME_CHANGE, 42)
        assert received == [42], "sync callbacks must run inline when no loop is set"

    async def test_async_callback_dropped_without_loop(self, player, caplog):
        from ytm_player.services.player import PlayerEvent

        called: list = []

        async def acb(v):
            called.append(v)

        player._loop = None
        player.on(PlayerEvent.TRACK_END, acb)
        with caplog.at_level(logging.WARNING, logger="ytm_player.services.player"):
            player._dispatch(PlayerEvent.TRACK_END, "data")
        assert called == []
        assert any("Dropping async" in r.getMessage() for r in caplog.records), (
            "async callback with no loop should warn, not silently vanish"
        )

    async def test_sync_callback_with_loop_bridges_via_threadsafe(self, player):
        from ytm_player.services.player import PlayerEvent

        received: list = []
        player.set_event_loop(asyncio.get_running_loop())
        player.on(PlayerEvent.POSITION_CHANGE, lambda v: received.append(v))
        player._dispatch(PlayerEvent.POSITION_CHANGE, 12.5)
        # call_soon_threadsafe defers to the next loop iteration.
        assert received == []
        await asyncio.sleep(0)
        assert received == [12.5]

    async def test_async_callback_with_loop_scheduled(self, player):
        from ytm_player.services.player import PlayerEvent

        received: list = []

        async def acb(v):
            received.append(v)

        player.set_event_loop(asyncio.get_running_loop())
        player.on(PlayerEvent.TRACK_END, acb)
        player._dispatch(PlayerEvent.TRACK_END, {"x": 1})
        await asyncio.sleep(0.05)
        assert received == [{"x": 1}]

    async def test_set_event_loop_captures_dispatch_context(self, player):
        """The context is snapshotted so callbacks inherit Textual's active_app;
        without it, timers/workers they spawn raise LookupError and never fire."""
        import contextvars

        player.set_event_loop(asyncio.get_running_loop())
        assert isinstance(player._dispatch_context, contextvars.Context)

    async def test_dispatch_runs_callbacks_in_captured_context(self, player):
        """When dispatched from mpv's thread (where the ContextVar is NOT set),
        the callback must still see the value captured at set_event_loop time.
        This is the mechanism that keeps Textual's active_app available so the
        timers/workers spawned by _on_track_end fire on auto-advance.
        """
        import contextvars
        import threading

        from ytm_player.services.player import PlayerEvent

        marker: contextvars.ContextVar[str] = contextvars.ContextVar("marker")
        marker.set("present")
        loop = asyncio.get_running_loop()
        player.set_event_loop(loop)  # snapshots context (marker=present)

        seen: list = []
        done = asyncio.Event()

        async def acb(_v):
            seen.append(marker.get("absent"))
            loop.call_soon_threadsafe(done.set)

        player.on(PlayerEvent.TRACK_END, acb)

        # Dispatch from a separate thread, mirroring mpv's callback thread,
        # where the marker ContextVar was never set.
        threading.Thread(target=lambda: player._dispatch(PlayerEvent.TRACK_END, {})).start()
        await asyncio.wait_for(done.wait(), timeout=1)
        assert seen == ["present"]

    async def test_callback_exception_is_isolated(self, player, caplog):
        from ytm_player.services.player import PlayerEvent

        good: list = []

        def bad(_v):
            raise RuntimeError("callback boom")

        player._loop = None
        player.on(PlayerEvent.POSITION_CHANGE, bad)
        player.on(PlayerEvent.POSITION_CHANGE, lambda v: good.append(v))
        with caplog.at_level(logging.ERROR, logger="ytm_player.services.player"):
            player._dispatch(PlayerEvent.POSITION_CHANGE, 1.0)  # must not raise
        assert good == [1.0], "a raising callback must not stop later callbacks"
        assert any("Failed to schedule" in r.getMessage() for r in caplog.records)


# ── Native end-file identity (replaces the unsafe event-count contract) ──


class TestEndFileIdentity:
    async def test_old_eof_never_consumes_the_current_entry(self, player_with_end_file):
        player, end = player_with_end_file
        await player.play("new", {"video_id": "new"}, attempt=2)
        player._dispatch = MagicMock()
        end(_end_file_event(0, 9))
        assert player.current_track == {"video_id": "new"}
        player._dispatch.assert_not_called()

    @pytest.mark.parametrize("reason", [0, 4])
    async def test_current_end_is_dispatched_once_with_attempt(self, player_with_end_file, reason):
        from ytm_player.services.player import PlayerEvent

        player, end = player_with_end_file
        track = {"video_id": "abc"}
        await player.play("url", track, attempt=7)
        player._dispatch = MagicMock()
        end(_end_file_event(reason))
        end(_end_file_event(reason))
        payload = {"reason": reason, "track": track, "attempt": 7}
        if reason == 4:
            payload["error"] = None
        player._dispatch.assert_called_once_with(
            PlayerEvent.ERROR if reason == 4 else PlayerEvent.TRACK_END, payload
        )
        assert player.current_track is None

    @pytest.mark.parametrize("reason", [None, 1, 2, 3, 5])
    async def test_non_terminal_reason_does_not_end_current_play(
        self, player_with_end_file, reason
    ):
        player, end = player_with_end_file
        await player.play("url", {"video_id": "abc"}, attempt=1)
        player._dispatch = MagicMock()
        end(_end_file_event(reason))
        assert player.current_track is not None
        player._dispatch.assert_not_called()

    async def test_event_without_entry_identity_is_ignored(self, player_with_end_file):
        player, end = player_with_end_file
        await player.play("url", {"video_id": "abc"})
        player._dispatch = MagicMock()
        end(SimpleNamespace(data=SimpleNamespace(reason=0)))
        player._dispatch.assert_not_called()
        assert player.current_track is not None

    async def test_stop_invalidates_even_a_late_natural_eof(self, player_with_end_file):
        player, end = player_with_end_file
        await player.play("url", {"video_id": "abc"}, attempt=1)
        await player.stop()
        player._dispatch = MagicMock()
        end(_end_file_event(0))
        player._dispatch.assert_not_called()
        assert player.current_track is None

    async def test_many_old_events_do_not_swallow_current_eof(self, player_with_end_file):
        from ytm_player.services.player import PlayerEvent

        player, end = player_with_end_file
        await player.play("url", {"video_id": "abc"}, attempt=3)
        player._dispatch = MagicMock()
        for identity in [8, 9, 8, 9]:
            end(_end_file_event(0, identity))
        player._dispatch.assert_not_called()
        end(_end_file_event(0))
        assert player._dispatch.call_args.args[0] == PlayerEvent.TRACK_END

    async def test_failed_load_does_not_swallow_later_eof(self, player_with_end_file):
        from ytm_player.services.player import PlayerEvent

        player, end = player_with_end_file
        with patch.object(player, "_play_sync", side_effect=RuntimeError("boom")):
            await player.play("bad", {"video_id": "bad"}, attempt=1)
        assert player.current_track is None
        await player.play("next", {"video_id": "next"}, attempt=2)
        player._dispatch = MagicMock()
        end(_end_file_event(0))
        player._dispatch.assert_called_once_with(
            PlayerEvent.TRACK_END,
            {"reason": 0, "track": {"video_id": "next"}, "attempt": 2},
        )

    @pytest.mark.parametrize("reason", [0, 4])
    async def test_end_before_load_reply_is_attributed_to_that_load(
        self, player_with_end_file, reason
    ):
        from ytm_player.services.player import PlayerEvent

        player, end = player_with_end_file

        def load(*args):
            event = _end_file_event(reason)
            end(event)
            # python-mpv may release/reuse event storage after the callback.
            event.data.reason = 2
            event.data.playlist_entry_id = 99
            return {"playlist_entry_id": 10}

        player._mpv.command.side_effect = load
        player._dispatch = MagicMock()
        await player.play("url", {"video_id": "abc"}, attempt=1)
        assert player.current_track is None
        player._dispatch.assert_called_once()
        assert player._dispatch.call_args.args[0] == (
            PlayerEvent.ERROR if reason == 4 else PlayerEvent.TRACK_END
        )
        assert player._dispatch.call_args.args[1]["attempt"] == 1

    async def test_old_native_instance_cannot_end_recovered_entry(self, player_with_end_file):
        player, old_end = player_with_end_file
        replacement = MagicMock()
        replacement.command.return_value = {"playlist_entry_id": 10}
        with patch.object(player, "_init_mpv", return_value=replacement):
            assert player._try_recover()
        await player.play("url", {"video_id": "new"}, attempt=2)
        player._dispatch = MagicMock()
        old_end(_end_file_event(0, 10))
        player._dispatch.assert_not_called()
        assert player.current_track == {"video_id": "new"}


# ── Bug (b): transport ops must survive a dead mpv (ShutdownError) ──────


class TestTransportOpsShutdownGuard:
    """pause/resume/toggle_pause/stop/set_volume/mute must not raise on a dead mpv."""

    async def test_pause_swallows_shutdown_error(self, player):
        player._mpv = _dead_mpv()
        await player.pause()  # must not raise

    async def test_resume_swallows_shutdown_error(self, player):
        player._mpv = _dead_mpv()
        await player.resume()  # must not raise

    async def test_toggle_pause_swallows_shutdown_error(self, player):
        player._mpv = _dead_mpv()
        await player.toggle_pause()  # must not raise

    async def test_stop_swallows_shutdown_error_and_clears_track(self, player):
        player._current_track = {"video_id": "abc"}
        player._mpv = _dead_mpv()
        await player.stop()  # must not raise
        assert player._current_track is None, "stop() must still clear state on a dead mpv"

    async def test_set_volume_swallows_shutdown_error_and_skips_dispatch(self, player):
        from ytm_player.services.player import PlayerEvent

        vols: list = []
        player.on(PlayerEvent.VOLUME_CHANGE, lambda v: vols.append(v))
        player._mpv = _dead_mpv()
        await player.set_volume(50)  # must not raise
        assert vols == [], "VOLUME_CHANGE must not fire when the volume set failed"

    async def test_change_volume_swallows_shutdown_error(self, player):
        player._mpv = _dead_mpv()
        await player.change_volume(10)  # must not raise

    async def test_mute_swallows_shutdown_error(self, player):
        player._mpv = _dead_mpv()
        await player.mute()  # must not raise

    async def test_seek_swallows_shutdown_error(self, player):
        # seek already guards ShutdownError — asserted here for contrast/coverage.
        player._mpv = _dead_mpv()
        await player.seek(5.0)  # must not raise


class TestErrorPayload:
    """ERROR payloads carry the failed attempt's track and token (#135)."""

    def test_end_file_error_carries_track_and_attempt(self, player_with_end_file):
        from ytm_player.services.player import PlayerEvent

        player, on_end_file = player_with_end_file
        player._current_entry_id = 10
        player._current_track = {"video_id": "abc"}
        player._current_attempt = 7
        player._dispatch = MagicMock()

        on_end_file(SimpleNamespace(data=SimpleNamespace(reason=4, error=-1, playlist_entry_id=10)))

        player._dispatch.assert_called_once_with(
            PlayerEvent.ERROR,
            {"reason": 4, "error": -1, "track": {"video_id": "abc"}, "attempt": 7},
        )
        assert (player._current_track, player._current_attempt) == (None, None)

    async def test_play_records_the_attempt(self, player):
        track = {"video_id": "abc"}

        await player.play("http://stream", track, attempt=3)

        assert (player._current_track, player._current_attempt) == (track, 3)

    async def test_load_failure_is_reported_once_and_not_raised(self, player):
        from ytm_player.services.player import PlayerEvent

        errors: list = []
        player.on(PlayerEvent.ERROR, lambda payload: errors.append(payload))
        track = {"video_id": "abc"}
        boom = RuntimeError("boom")

        with patch.object(player, "_play_sync", side_effect=boom):
            await player.play("http://stream", track, attempt=3)

        assert errors == [{"reason": "load", "error": boom, "track": track, "attempt": 3}]
        assert (player._current_track, player._current_attempt) == (None, None)

    async def test_stop_clears_the_attempt(self, player):
        player._current_track = {"video_id": "abc"}
        player._current_attempt = 5

        await player.stop()

        assert player._current_attempt is None


class TestDockPolicyDispatch:
    """The Dock policy reaches AppKit on the main thread only (#128 follow-up)."""

    def test_startup_applies_the_policy_directly_on_the_main_thread(self, player):
        seen: list[threading.Thread] = []
        with patch(
            "ytm_player.services.player.hide_dock_icon",
            side_effect=lambda: seen.append(threading.current_thread()) or True,
        ):
            player._init_mpv()

        assert seen == [threading.main_thread()]

    async def test_worker_thread_recovery_is_handed_to_the_main_thread_loop(self, player):
        seen: list[threading.Thread] = []
        worker: list[threading.Thread] = []
        player.set_event_loop(asyncio.get_running_loop())

        def on_worker():
            worker.append(threading.current_thread())
            player._apply_dock_policy()

        with patch(
            "ytm_player.services.player.hide_dock_icon",
            side_effect=lambda: seen.append(threading.current_thread()) or True,
        ):
            await asyncio.to_thread(on_worker)
            await asyncio.sleep(0)  # the scheduled call runs on the loop

        assert worker[0] is not threading.main_thread()
        assert seen == [threading.main_thread()]  # ran on the loop's thread, not the worker

    async def test_worker_thread_without_a_loop_skips_the_policy(self, player):
        assert player._loop is None
        with patch("ytm_player.services.player.hide_dock_icon") as hide:
            await asyncio.to_thread(player._apply_dock_policy)
            await asyncio.sleep(0)

        hide.assert_not_called()

    async def test_worker_thread_with_a_loop_off_the_main_thread_skips_the_policy(self, player):
        player.set_event_loop(asyncio.get_running_loop())
        player._loop_thread = threading.Thread()  # a loop that isn't on the main thread
        with patch("ytm_player.services.player.hide_dock_icon") as hide:
            await asyncio.to_thread(player._apply_dock_policy)
            await asyncio.sleep(0)

        hide.assert_not_called()

    async def test_mpv_recovery_from_the_play_worker_reaches_the_main_thread(self, player):
        """End to end: _play_sync's ShutdownError → _try_recover → _init_mpv, on a worker."""
        from ytm_player.services.player import mpv as _mpv

        seen: list[threading.Thread] = []
        player.set_event_loop(asyncio.get_running_loop())
        calls = {"n": 0}

        def flaky_loadfile(*args):
            if args[:1] == ("loadfile",):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise _mpv.ShutdownError("simulated crash")
            return {"playlist_entry_id": 10}

        player._mpv.command.side_effect = flaky_loadfile
        with patch(
            "ytm_player.services.player.hide_dock_icon",
            side_effect=lambda: seen.append(threading.current_thread()) or True,
        ):
            await player.play("http://stream", {"video_id": "abc"})
            await asyncio.sleep(0)

        assert calls["n"] == 2  # recovered and replayed
        assert seen == [threading.main_thread()]


class TestStreamAddressFamily:
    """Streams signed for one IP are fetched over that IP's address family.

    googlevideo URLs carry the client IP in ``ip=`` and answer 403 when the
    request arrives from the other family (dual-stack VPN with separate exits).
    """

    V4_URL = "https://rr1.googlevideo.com/videoplayback?expire=1&ip=192.0.2.1&id=x"
    V6_URL = "https://rr1.googlevideo.com/videoplayback?ip=2001%3Adb8%3A%3A5&id=x"

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            (V4_URL, "0.0.0.0"),
            (V6_URL, "::"),
            ("https://rr1.googlevideo.com/videoplayback?id=x", None),
            ("https://rr1.googlevideo.com/videoplayback?ip=not-an-ip", None),
            ("/home/user/.cache/ytm-player/audio/abc.opus", None),
            ("/tmp/song?ip=::1", None),
            ("ftp://localhost/song?ip=::1", None),
            ("https://[bad/videoplayback?ip=192.0.2.1", None),
            ("url", None),
        ],
    )
    def test_bind_address_follows_ip_param(self, url, expected):
        from ytm_player.services.player import _bind_address

        assert _bind_address(url) == expected

    async def test_signed_url_loads_with_family_bind(self, player):
        player._mpv.options = ["curl-enabled", "stream-lavf-o"]
        await player.play(self.V6_URL, {"video_id": "abc"})

        player._mpv.command.assert_called_once_with(
            "loadfile",
            url=self.V6_URL,
            flags="replace",
            options=(
                "curl-enabled=no,"
                "stream-lavf-o=[request_size=10485760,multiple_requests=1,local_addr=::]"
            ),
        )
        assert player._current_entry_id == 10

    async def test_curl_option_omitted_when_mpv_lacks_it(self, player):
        player._mpv.options = ["stream-lavf-o"]
        await player.play(self.V4_URL, {"video_id": "abc"})

        assert player._mpv.command.call_args.kwargs["options"] == (
            "stream-lavf-o=[request_size=10485760,multiple_requests=1,local_addr=0.0.0.0]"
        )

    @pytest.mark.parametrize(
        "url", ["/tmp/abc.opus", "/tmp/song?ip=::1", "https://[bad/videoplayback?ip=192.0.2.1"]
    )
    async def test_unbindable_url_loads_unchanged(self, player, url):
        await player.play(url, {"video_id": "abc"})

        player._mpv.command.assert_called_once_with("loadfile", url)

    async def test_recovery_load_keeps_family_bind(self, player):
        from ytm_player.services.player import mpv as _mpv

        player._mpv.command = MagicMock(side_effect=_mpv.ShutdownError("simulated crash"))
        new_mpv = MagicMock()
        new_mpv.options = ["stream-lavf-o"]
        new_mpv.command = MagicMock(return_value={"playlist_entry_id": 11})
        player._init_mpv = MagicMock(return_value=new_mpv)
        player._loop = None

        await player.play(self.V4_URL, {"video_id": "abc"})

        new_mpv.command.assert_called_once_with(
            "loadfile",
            url=self.V4_URL,
            flags="replace",
            options="stream-lavf-o=[request_size=10485760,multiple_requests=1,local_addr=0.0.0.0]",
        )
        assert player._current_entry_id == 11


# Self-signed, valid until 2126; the private key was never stored.
PRIVATE_ROOT = """\
-----BEGIN CERTIFICATE-----
MIIBljCCATugAwIBAgIUOLp21zMSaM/NJV2prwGPQCKneG0wCgYIKoZIzj0EAwIw
HzEdMBsGA1UEAwwUeXRtLXBsYXllciB0ZXN0IHJvb3QwIBcNMjYxMjI4MTQzMDI5
WhgPMjEyNjEyMDQxNDMwMjlaMB8xHTAbBgNVBAMMFHl0bS1wbGF5ZXIgdGVzdCBy
b290MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEHJZeQEtlA0djxhgTfnwvvx3z
1qq57stS0xjC2WM8OYgjnGmHeBLTlVBp/uUMtwuTeyMGDMEWq0gN2oK7cSAGwaNT
MFEwHQYDVR0OBBYEFLIL6xWvufzJscFZVM55tNrsROFVMB8GA1UdIwQYMBaAFLIL
6xWvufzJscFZVM55tNrsROFVMA8GA1UdEwEB/wQFMAMBAf8wCgYIKoZIzj0EAwID
SQAwRgIhAPWNy6VX4crbsEkdvcoF6YvBMQu3qrEXAmI8h/VtAbf2AiEAgoXyWmG0
BlqiCcASXMQFnkdond1J18u+NAMBoa5IGWE=
-----END CERTIFICATE-----
"""
SERVER_AUTH = "1.3.6.1.5.5.7.3.1"


class TestMpvTlsCaFile:
    """Windows FFmpeg backend needs a CA bundle when curl-enabled=no (#243)."""

    @pytest.fixture
    def bundle(self, monkeypatch, tmp_path):
        path = tmp_path / "local" / "ca-bundle.pem"
        monkeypatch.setattr("ytm_player.services.player.CA_BUNDLE_FILE", path)
        return path

    @staticmethod
    def _roots(cafile):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=cafile)
        return set(context.get_ca_certs(binary_form=True))

    @pytest.fixture
    def start(self, monkeypatch, bundle):
        """Start a Player on a fake mpv; return its tls-ca-file afterwards."""
        from ytm_player.services import player as module

        monkeypatch.delenv("SSL_CERT_FILE", raising=False)

        def _start(platform, *, ca_bundle="", initial="", store=(), fail_get=False, fail_set=False):
            options = {"tls-ca-file": initial}

            class FakeMpv:
                def __getitem__(self, key):
                    if fail_get and key == "tls-ca-file":
                        raise AttributeError(key)
                    return options.get(key, "")

                def __setitem__(self, key, value):
                    if fail_set and key == "tls-ca-file":
                        raise AttributeError(key)
                    options[key] = value

                def observe_property(self, *_args):
                    pass

                def event_callback(self, *_args):
                    return lambda fn: fn

            monkeypatch.setattr(module.mpv, "MPV", lambda **_kw: FakeMpv())
            monkeypatch.setattr(sys, "platform", platform)
            if not callable(store):
                entries = list(store)
                store = lambda _name: entries  # noqa: E731
            monkeypatch.setattr(ssl, "enum_certificates", store, raising=False)
            settings = SimpleNamespace(
                playback=SimpleNamespace(gapless=False),
                yt_dlp=SimpleNamespace(ca_bundle=ca_bundle),
            )
            monkeypatch.setattr("ytm_player.config.settings.get_settings", lambda: settings)
            module.Player._instance = None
            try:
                with patch.object(module.locale, "setlocale"), patch("ctypes.CDLL"):
                    module.Player()
            finally:
                module.Player._instance = None
            return options["tls-ca-file"]

        return _start

    @pytest.fixture
    def root_file(self, tmp_path):
        path = tmp_path / "corporate.pem"
        path.write_text(PRIVATE_ROOT)
        return path

    def test_windows_adds_its_trusted_roots_to_certifi(self, start, bundle):
        der = ssl.PEM_cert_to_DER_cert(PRIVATE_ROOT)
        for trust in (True, {SERVER_AUTH}):
            assert start("win32", store=[(der, "x509_asn", trust)]) == str(bundle)
            assert self._roots(bundle) == self._roots(certifi.where()) | {der}
            bundle.write_text("stale")

    def test_windows_leaves_out_untrusted_and_malformed_entries(self, start, bundle, caplog):
        der = ssl.PEM_cert_to_DER_cert(PRIVATE_ROOT)
        store = [
            (der, "x509_asn", {"1.3.6.1.5.5.7.3.4"}),  # e-mail only
            (der, "pkcs_7_asn", True),
            (b"not a certificate", "x509_asn", True),
        ]
        assert start("win32", store=store) == str(bundle)
        assert self._roots(bundle) == self._roots(certifi.where())
        assert caplog.text.count("malformed certificate") == 1

    def test_unchanged_bundle_is_not_replaced(self, start, bundle, monkeypatch):
        start("win32")
        monkeypatch.setattr("os.replace", MagicMock(side_effect=PermissionError))
        assert start("win32") == str(bundle)

    def test_windows_keeps_a_ca_file_mpv_already_has(self, start, bundle):
        assert start("win32", initial="existing.pem") == "existing.pem"
        assert not bundle.exists()

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    def test_other_platforms_keep_the_default(self, start, bundle, platform):
        assert start(platform) == ""
        assert not bundle.exists()

    @pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
    def test_configured_bundle_wins_everywhere(self, start, bundle, root_file, platform):
        got = start(platform, ca_bundle=str(root_file), initial="existing.pem")
        assert got == str(root_file)
        assert not bundle.exists()

    def test_ssl_cert_file_wins_over_ca_bundle(self, start, root_file, tmp_path, monkeypatch):
        env = tmp_path / "env.pem"
        env.write_text(PRIVATE_ROOT)
        monkeypatch.setenv("SSL_CERT_FILE", str(env))
        assert start("linux", ca_bundle=str(root_file)) == str(env)

    @pytest.mark.parametrize("bad", ["missing.pem", "~no_such_user_243/ca.pem", "empty"])
    def test_unusable_path_is_ignored_with_a_warning(
        self, start, bundle, root_file, tmp_path, monkeypatch, caplog, bad
    ):
        if bad == "empty":
            (tmp_path / "empty.pem").touch()
            bad = str(tmp_path / "empty.pem")
        monkeypatch.setenv("SSL_CERT_FILE", bad)
        assert start("linux") == ""
        assert "Ignoring unusable CA bundle" in caplog.text
        assert start("linux", ca_bundle=str(root_file)) == str(root_file)
        assert start("win32") == str(bundle)

    @pytest.mark.parametrize(
        "failure", ["certifi", "corrupt", "store", "write", "replace", "get", "set"]
    )
    def test_failure_keeps_the_default_and_warns(self, start, bundle, monkeypatch, caplog, failure):
        kwargs = {}
        if failure == "certifi":
            monkeypatch.setitem(sys.modules, "certifi", None)
        elif failure == "corrupt":
            broken = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
            monkeypatch.setattr(certifi, "contents", lambda: broken)
        elif failure == "store":
            kwargs["store"] = MagicMock(side_effect=PermissionError)
        elif failure == "write":

            def disk_full(fd, _mode):
                os.close(fd)
                raise OSError("disk full")

            monkeypatch.setattr("os.fdopen", disk_full)
        elif failure == "replace":
            monkeypatch.setattr("os.replace", MagicMock(side_effect=PermissionError))
        else:
            kwargs[f"fail_{failure}"] = True
        assert start("win32", **kwargs) == ""
        assert "Could not set a CA bundle for playback" in caplog.text
        assert not list(bundle.parent.glob("*.tmp"))

    @pytest.mark.skipif(sys.platform != "win32", reason="reads the real Windows store")
    def test_real_windows_store_builds_a_loadable_bundle(self, bundle):
        from ytm_player.services.player import _build_windows_ca_file

        built = self._roots(_build_windows_ca_file())
        assert self._roots(certifi.where()) <= built

        windows = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        for der, encoding, trust in ssl.enum_certificates("ROOT"):  # type: ignore[attr-defined]
            if encoding == "x509_asn" and (trust is True or SERVER_AUTH in trust):
                windows.load_verify_locations(cadata=der)
        roots = set(windows.get_ca_certs(binary_form=True))
        assert roots
        assert roots <= built
