"""Bounded MCP duck calls on the chat codec; never open a second sound device."""
import asyncio
import array
from collections import deque
import concurrent.futures
from functools import lru_cache
import json
import math
import os
import sys
import time

KINDS = ('alarm', 'greet', 'inquire', 'peck', 'chirp', 'coo', 'wheee')
MAX_DEFERRED_BYTES = 256 * 1024


@lru_cache(maxsize=24)
def sound_pcm(kind, identity, variant, rate, gain_db):
    from vendor.microduck_voice import render, pcm16, seed_from_id
    return pcm16(render(kind, seed_from_id(identity), variant), rate, max(0, gain_db))


def amplify_sound(pcm, gain=1., headroom_db=0.):
    """Multiply quiet PCM, saturating before the existing product output gain."""
    if isinstance(gain, bool) or not isinstance(gain, (int, float)) or not math.isfinite(gain) or not 1 <= gain <= 3:
        raise ValueError('sound gain must be 1–3')
    if gain == 1:
        return pcm
    samples = array.array('h')
    samples.frombytes(pcm)
    if sys.byteorder != 'little': samples.byteswap()
    reserve = 10 ** (-max(0., headroom_db) / 20)
    low, high = math.ceil(-32768 * reserve), math.floor(32767 * reserve)
    out = array.array('h', (max(low, min(high, round(x * gain))) for x in samples))
    if sys.byteorder != 'little': out.byteswap()
    return out.tobytes()


def prepare_local_pcm(pcm, src_rate, dst_rate, headroom_db=0.):
    """Resample mono PCM16 if needed and apply output headroom scaling."""
    if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
        raise ValueError('Local PCM must be non-empty 16-bit mono bytes')
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError('Invalid sample rate')
    scale = 10 ** (-max(0., float(headroom_db)) / 20.)
    if src_rate == dst_rate and abs(scale - 1.0) < 1e-6:
        return pcm
    samples = array.array('h')
    samples.frombytes(pcm)
    if sys.byteorder != 'little':
        samples.byteswap()
    n_in = len(samples)
    if src_rate == dst_rate:
        out = array.array('h', (max(-32768, min(32767, round(x * scale))) for x in samples))
    else:
        n_out = max(1, int(round(dst_rate * n_in / src_rate)))
        ratio = (n_in - 1) / max(1, n_out - 1) if n_out > 1 else 0.0
        out_vals = []
        for i in range(n_out):
            pos = i * ratio
            idx = int(pos)
            frac = pos - idx
            s0 = samples[idx]
            s1 = samples[idx + 1] if idx + 1 < n_in else s0
            val = (s0 + (s1 - s0) * frac) * scale
            out_vals.append(max(-32768, min(32767, round(val))))
        out = array.array('h', out_vals)
    if sys.byteorder != 'little':
        out.byteswap()
    return out.tobytes()


def _enqueue_long_pcm_atomic(audio, pcm, max_duration_s, *, should_cancel=None,
                             commit_lock=None, should_cancel_locked=None):
    """Atomically verify the idle codec and enqueue bounded local PCM."""
    max_bytes = int(audio.output_rate * 2 * max_duration_s)
    if not isinstance(pcm, bytes) or len(pcm) % 2 or not 0 < len(pcm) <= max_bytes:
        raise ValueError('Local PCM exceeds allowed duration bounds')
    custom_hook = getattr(audio, 'queue_long_local_pcm', None)
    if callable(custom_hook):
        if commit_lock is not None:
            with commit_lock:
                check = should_cancel_locked if callable(should_cancel_locked) else should_cancel
                if callable(check) and check():
                    return None
                return custom_hook(pcm)
        if callable(should_cancel) and should_cancel():
            return None
        return custom_hook(pcm)
    state_lock = getattr(audio, '_play_state_lock', None)
    pcm_lock = getattr(audio, '_play_pcm_lock', None)
    append_fn = getattr(audio, '_append_local_pcm_locked', None)
    if state_lock is None or pcm_lock is None or not callable(append_fn):
        raise ValueError('Audio codec does not support atomic long PCM enqueue')
    with state_lock:
        if callable(should_cancel) and should_cancel():
            return None
        if (not getattr(audio, '_running', False) or not getattr(audio, 'output_stream', None)
                or not getattr(audio.output_stream, 'active', False)):
            raise ValueError('USB speaker output stream unavailable')
        if not audio.is_playback_idle():
            raise ValueError('Chat speaker busy')
        with pcm_lock:
            if commit_lock is not None:
                with commit_lock:
                    check = should_cancel_locked if callable(should_cancel_locked) else should_cancel
                    if callable(check) and check():
                        return None
                    append_fn(pcm)
                    return audio._pcm_generation
            if callable(should_cancel) and should_cancel():
                return None
            append_fn(pcm)
            return audio._pcm_generation


class DuckSoundPlayer:
    def __init__(self, app, settings, render=sound_pcm):
        self.app, self.settings, self.render = app, settings, render
        self.task = None
        self._cancelling_task = None
        self._yield_on_tts = False
        self.playing = False
        self.replaying = False
        self.deferred = deque()
        self.deferred_size = 0
        self.variants = dict.fromkeys(KINDS, 0)
        self.last = {'state': 'idle'}

    def call(self, kind):
        """Synchronous MCP/IoT executor entry; audio/state work stays on the app loop."""
        self.validate(kind)
        loop = self.app.loop
        if loop is None or not loop.is_running():
            raise ValueError('Chat audio is not running. 聊天音频尚未就绪。')
        try:
            if asyncio.get_running_loop() is loop:
                raise ValueError('Duck.Quack must run in the MCP executor')
        except RuntimeError:
            pass  # Expected: the MCP executor has no event loop.
        future = asyncio.run_coroutine_threadsafe(self.play(kind), loop)
        try:
            return future.result(timeout=4.5)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise ValueError('Duck sound timed out; playback cancelled. 鸭叫超时已取消。') from None
        except concurrent.futures.CancelledError:
            raise ValueError('Duck sound interrupted. 鸭叫已中止。') from None

    @staticmethod
    def validate(kind):
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError('kind must be ' + '/'.join(KINDS))

    def defer(self, event, *args):
        """Temporarily hold early TTS packets in order, with a hard memory bound."""
        if self._yield_on_tts:
            # A live answer always wins over a local emotion clip.
            self.cancel('preempted by incoming speech', replay=False)
            return False
        if not self.playing:
            return False
        size = len(args[0]) if event == 'audio' else len(json.dumps(args[0]).encode())
        if self.deferred_size + size > MAX_DEFERRED_BYTES or len(self.deferred) >= 512:
            self.cancel('interrupted by incoming speech', replay=True)
            return False
        self.deferred.append((event, args))
        self.deferred_size += size
        return True

    def _release(self, replay):
        self.playing = False
        self._yield_on_tts = False
        events, self.deferred = self.deferred, deque()
        self.deferred_size = 0
        if replay and not self.app._closing:
            self.replaying = True
            try:
                for event, args in events:
                    if event == 'tts':
                        self.app._handle_tts(*args)
                    else:
                        self.app._on_incoming_audio(*args)
            finally:
                self.replaying = False

    def cancel(self, reason='interrupted', replay=False):
        if self.replaying:
            return
        if self.task is not None and not self.task.done():
            self.last = dict(self.last, state='cancelled', reason=reason)
            if self.playing:
                self.app.audio.clear_play_queue()
            self.task.cancel()
        self._release(replay)

    def cancel_local_prefix(self, prefix='emotion:', reason='emotion sound preempted'):
        """Cancel the active local clip only if it belongs to the given family."""
        if self.task is not None and not self.task.done():
            kind = str((self.last or {}).get('kind') or '')
            if kind.startswith(prefix):
                if self._cancelling_task is self.task:
                    return True
                self._cancelling_task = self.task
                self.cancel(reason=reason, replay=False)
                return True
        return False

    async def play_local_pcm(self, pcm, sample_rate=16000, *, label='emotion', max_duration_s=15.0,
                             on_enqueued=None, should_cancel=None,
                             commit_lock=None, should_cancel_locked=None):
        """Play a bounded in-memory mono PCM16 clip atomically on the chat codec."""
        if not isinstance(pcm, bytes) or not pcm or len(pcm) % 2:
            raise ValueError('Local PCM cue must be non-empty 16-bit mono bytes')
        if self.task is not None and not self.task.done():
            return False
        app, audio = self.app, self.app.audio
        if app._closing or not app.config.get('audio_available', True) or not audio:
            return False
        me = self.task = asyncio.current_task()
        self._cancelling_task = None
        started = time.monotonic()
        capture = bool(getattr(audio, '_capture_enabled', False))
        play_state = None
        wake = getattr(app, 'wakeword', None)
        wake_running = bool(wake and getattr(wake, '_running', False))
        shared_wake = bool(wake_running and getattr(app, '_shared_wake_capture', False))
        saved_idle_audio = saved_chat_wake_audio = None
        ticket = None
        completed = False
        self.last = dict(state='preparing', kind=label)
        try:
            gain_db = self.settings.get()['output_gain_db'] if self.settings is not None else 0
            pcm_out = await asyncio.to_thread(prepare_local_pcm, pcm, sample_rate, audio.output_rate, gain_db)
            duration_s = len(pcm_out) / (2 * audio.output_rate)
            if not 0 < duration_s <= max_duration_s:
                raise ValueError('Local PCM cue duration out of bounds')
            # An existing answer/cue keeps the device. Never clear it to make room.
            until = time.monotonic() + 1.0
            while not audio.is_playback_idle() and time.monotonic() < until:
                await asyncio.sleep(.02)
            if (app._closing or app.state not in ('idle', 'listening') or not audio.is_playback_idle()
                    or (callable(should_cancel) and should_cancel())):
                self.last = dict(state='idle')
                return False
            if shared_wake:
                saved_idle_audio = getattr(audio, 'on_idle_audio', None)
                saved_chat_wake_audio = getattr(audio, 'on_chat_wake_audio', None)
                audio.on_idle_audio = None
                audio.on_chat_wake_audio = None
            elif wake_running:
                await asyncio.to_thread(wake.stop)
            capture = bool(getattr(audio, '_capture_enabled', False))
            play_state = app.state
            audio.set_capture_enabled(False)  # Local clips must not become ASR input.
            self._yield_on_tts = True
            self.playing = True
            try:
                ticket = _enqueue_long_pcm_atomic(
                    audio, pcm_out, max_duration_s,
                    should_cancel=should_cancel,
                    commit_lock=commit_lock,
                    should_cancel_locked=should_cancel_locked,
                )
            except ValueError as exc:
                if 'busy' in str(exc).lower():
                    self.last = dict(state='idle')
                    return False
                raise
            if ticket is None:
                self.last = dict(state='idle')
                return False
            self.last = dict(state='playing', kind=label, duration_s=round(duration_s, 3))
            if callable(on_enqueued):
                try:
                    on_enqueued()
                except Exception:
                    pass
            deadline = time.monotonic() + min(float(max_duration_s), duration_s) + 3.0
            while True:
                if not audio.local_pcm_current(ticket):
                    raise ValueError('Local PCM cue interrupted by audio reset')
                if audio.is_playback_idle():
                    break
                if time.monotonic() > deadline:
                    raise ValueError('USB speaker did not finish local PCM playback')
                await asyncio.sleep(.02)
            completed = True
            self.last = dict(self.last, state='completed', elapsed_s=round(time.monotonic() - started, 3))
            print('[duck-sound]', json.dumps(self.last), flush=True)
            return True
        except asyncio.CancelledError:
            if self.last['state'] != 'cancelled':
                self.last = dict(self.last, state='cancelled', reason='chat stopped or playback interrupted')
            raise
        except Exception as exc:
            self.last = dict(self.last, state='error', reason=str(exc))
            raise
        finally:
            try:
                if ticket is not None and not completed and self.playing and audio.local_pcm_current(ticket):
                    audio.clear_play_queue()
            except Exception:
                pass
            self._release(replay=False)
            if not app._closing:
                if shared_wake:
                    audio.on_idle_audio = saved_idle_audio
                    audio.on_chat_wake_audio = saved_chat_wake_audio
                if play_state is not None and app.state == play_state:
                    audio.set_capture_enabled(capture)
                if (wake_running and not shared_wake
                        and (app.state == 'idle' or getattr(app, '_wake_interrupt_enabled', False))):
                    wake.start()
            if self._cancelling_task is me:
                self._cancelling_task = None
            if self.task is me:
                self.task = None

    async def play(self, kind, *, software_gain=1.):
        self.validate(kind)
        if self.task is not None and not self.task.done():
            raise ValueError('Duck sound busy; try again afterwards. 鸭叫播放中，请稍后再试。')
        app, audio = self.app, self.app.audio
        if app._closing or not app.config.get('audio_available', True) or not audio:
            raise ValueError('USB speaker unavailable. 未连接可用的 USB 扬声器。')
        self.task = asyncio.current_task()
        started = time.monotonic()
        capture = bool(getattr(audio, '_capture_enabled', False))
        play_state = None
        wake = getattr(app, 'wakeword', None)
        wake_running = False
        shared_wake = False
        saved_idle_audio = None
        saved_chat_wake_audio = None
        ticket = None
        completed = False
        self.last = dict(state='preparing', kind=kind)
        try:
            variant = self.variants[kind]
            count = 12 if kind in ('greet', 'chirp') else 6 if kind == 'wheee' else 10
            gain = self.settings.get()['output_gain_db'] if self.settings is not None else 0
            pcm = await asyncio.to_thread(self.render, kind, os.environ.get('DUCK_DEVICE_ID', 'XGO-Duck'),
                                          variant, audio.output_rate, gain)
            pcm = amplify_sound(pcm, software_gain, gain)
            # An existing answer/cue keeps the device. Never clear it to make room.
            until = time.monotonic() + 1.
            # SPEAKING also covers waiting for this MCP result, before the
            # server has sent any speech. Only the codec knows whether PCM,
            # decoding or a DAC tail actually owns the speaker.
            while not audio.is_playback_idle() and time.monotonic() < until:
                await asyncio.sleep(.02)
            if app._closing or app.state not in ('idle', 'listening', 'speaking') or not audio.is_playback_idle():
                raise ValueError('Chat speaker busy; try after the answer. 请等当前语音播放结束再鸭叫。')
            wake_running = bool(wake and getattr(wake, '_running', False))
            shared_wake = bool(wake_running and getattr(app, '_shared_wake_capture', False))
            if shared_wake:
                saved_idle_audio = getattr(audio, 'on_idle_audio', None)
                saved_chat_wake_audio = getattr(audio, 'on_chat_wake_audio', None)
                audio.on_idle_audio = None
                audio.on_chat_wake_audio = None
            elif wake_running:
                await asyncio.to_thread(wake.stop)
            capture = bool(getattr(audio, '_capture_enabled', False))
            play_state = app.state
            audio.set_capture_enabled(False)  # Local calls must not become new ASR input.
            self.playing = True
            ticket = audio.queue_local_pcm(pcm)
            self.variants[kind] = (variant + 1) % count
            self.last = dict(state='playing', kind=kind, variant=variant, software_gain=software_gain,
                             duration_s=len(pcm) / (2 * audio.output_rate))
            deadline = min(started + 4., time.monotonic() + self.last['duration_s'] + 1.)
            while True:
                if not audio.local_pcm_current(ticket):
                    raise ValueError('Duck sound interrupted by audio reset. 音频重置，鸭叫已中止。')
                if audio.is_playback_idle():
                    break
                if time.monotonic() > deadline:
                    raise ValueError('USB speaker did not finish playback. USB 扬声器播放超时。')
                await asyncio.sleep(.02)
            completed = True
            self.last = dict(self.last, state='completed', elapsed_s=round(time.monotonic() - started, 3))
            print('[duck-sound]', json.dumps(self.last), flush=True)
            return dict(status='success', sound=dict(self.last), message='Duck call playback drained; not spoken TTS.')
        except asyncio.CancelledError:
            if self.last['state'] != 'cancelled':
                self.last = dict(self.last, state='cancelled', reason='chat stopped or playback interrupted')
            raise
        except Exception as exc:
            self.last = dict(self.last, state='error', reason=str(exc))
            raise
        finally:
            if ticket is not None and not completed and self.playing and audio.local_pcm_current(ticket):
                audio.clear_play_queue()
            self.task = None
            self._release(replay=completed)
            if not app._closing:
                # Replay can already have switched the app to SPEAKING. Do not
                # reopen capture over an answer whose capture mode changed.
                if app.state == play_state:
                    audio.set_capture_enabled(capture)
                    if shared_wake:
                        audio.on_idle_audio = saved_idle_audio
                        audio.on_chat_wake_audio = saved_chat_wake_audio
                if wake_running and not shared_wake and (app.state == 'idle' or getattr(app, '_wake_interrupt_enabled', False)):
                    wake.start()
