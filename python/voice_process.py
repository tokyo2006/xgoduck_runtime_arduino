"""Second App process: headless AI Chat Pro plus the unchanged media HTTP API."""
import asyncio
import concurrent.futures
import json
import contextlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.parse
from battery_report import battery_percent
from binding_prompt import BINDING_SAMPLE_RATE, binding_pcm
from custom_emotions import default_emotions_dir, load_wav_pcm16_mono, resolve_emotion_wav_path
from voice_application import application_type
from app_paths import DATA, PRIVATE, VENDOR, private_directory
from voice_config import VoiceConfig, wake_profile
from local_ipc import JsonServer, request


def _battery_snapshot(port, token):
    """读一次电量给 self.get_device_status 用；失败返回空。"""
    try:
        motion = request(port, token, '/state').get('motion') or {}
        battery = dict(motion.get('battery') or {})
        battery['percent'] = battery_percent(battery.get('voltage_v'))
        return battery
    except Exception:
        return {}


def push_client_id():
    """Saved MQTT client id; the server needs it to push reminders."""
    try:
        data = json.loads((PRIVATE / 'binding.json').read_text())
        mqtt = data.get('mqtt') or {}
        return str(mqtt.get('client_id') or '')
    except Exception:
        return ''


def reminder_base(config):
    """提醒服务地址；轮询与 ACK 必须用同一个。"""
    return str((config or {}).get('reminder_url') or 'http://192.168.50.189:8003').rstrip('/')


def reminder_wake(item):
    """`[reminder] <id> <text>`: the server looks the spoken line up by id."""
    return f"[reminder] {item.get('id')} {item.get('text', '')}".strip()


# Short spoken feedback for autonomous exploration.  These lines reuse the
# voice service's normal TTS path and are only queued while the chat is idle.
FEEDBACK_LINES = {
    'start': {'cn': '出发探索啦。', 'en': 'Starting free exploration.'},
    'blocked': {'cn': '前面有障碍，我换个方向。', 'en': 'There is an obstacle ahead. I will turn around.'},
    'rest': {'cn': '我有点累了，休息一下。', 'en': 'I am a little tired. I will rest for a moment.'},
    'wake': {'cn': '休息好了，继续探索。', 'en': 'I feel rested. Let us keep exploring.'},
    'arrived': {'cn': '到啦，再找个地方。', 'en': 'I have arrived. Let me find another spot.'},
    'resume': {'cn': '我继续探索啦。', 'en': 'I am exploring again.'},
    'stop': {'cn': '好的，停止探索。', 'en': 'Stopping free exploration.'},
    'tilt': {'cn': '站得不太稳，我先停一下。', 'en': 'I am leaning too far. I will stop for now.'},
    'interrupted': {'cn': '我先停一下。', 'en': 'I will stop for now.'},
}


def feedback_line(language, event):
    if not isinstance(event, str) or event not in FEEDBACK_LINES:
        raise ValueError('unknown exploration feedback event')
    text = FEEDBACK_LINES[event].get(language or 'cn') or FEEDBACK_LINES[event]['cn']
    return text

from audio_devices import CaptureGain, Volume, device_identity, prepare_capture, prepare_portaudio, select_audio, usb_audio_cards
from onboarding import Onboarding, ota_url
from speech_mouth import SpeechMouthPublisher
from mouth_ipc import MouthSender
from connection_sounds import ConnectionSounds
from duck_sound import DuckSoundPlayer
from capture_channels import CaptureChannels, hardware_channels
from audio_devices import capture_capabilities, aec_playback_transform


class Runtime:
    def __init__(self, token, motion_port, config=None, onboarding=None):
        self.token, self.motion_port = token, motion_port
        self.config = config or VoiceConfig()
        self.onboarding = onboarding or Onboarding(self.config)
        self.volume = Volume(self.config)
        self.mouth_sender = MouthSender(os.environ.get('DUCK_MOUTH_SOCKET', str(PRIVATE / 'mouth.sock')), token)
        self.mouth = SpeechMouthPublisher(self.mouth_sender.send)
        self.loop = None
        self.session = None
        self.app = None
        self.gate = self.bench = None
        self.transition = asyncio.Lock()
        self.stop = asyncio.Event()
        self.info_lock = threading.Lock()
        self.info = dict(state='starting', message='', bound=None)
        self.next_attempt = 0.
        self.session_settings = None
        self._applied_aec = None
        self.audio_ready = False
        self.capture_channels = CaptureChannels()
        self.connection_sounds = ConnectionSounds(self.play_connection_sound)
        # Custom emotion clips: one monotonic instance id per request so late
        # IPC packets can never resurrect a cancelled emotion.
        self._emotion_state_lock = threading.Lock()
        self._emotion_audio_lock = None
        self._emotion_wav_task = None
        self._emotion_wav_task_id = 0
        self._emotion_active_id = 0
        self._emotion_cancelled_upto_id = 0
        self._emotion_offline_session = None
        self._emotion_offline_active = 0
        self._feedback_lock = threading.Lock()
        self._feedback_at = 0.0

    def update(self, **values):
        with self.info_lock:
            changed = any(self.info.get(k) != v for k, v in values.items())
            self.info.update(values)
        if changed:
            print('[voice]', values.get('state', ''), values.get('message', ''), flush=True)

    def status(self):
        audio = getattr(self.app, 'audio', None)
        playback_status = getattr(audio, 'playback_status', None)
        playback = playback_status() if callable(playback_status) else {}
        if not isinstance(playback, dict):
            playback = {}
        with self.info_lock:
            return dict(self.info, pid=os.getpid(), enabled=self.config.get()['enabled'],
                        volume=self.config.get()['volume'], media_busy=bool(self.gate and self.gate.busy()),
                        input_auto_gain=self.config.get().get('input_auto_gain'),
                        input_gain_db=self.config.get()['input_gain_db'],
                        output_gain_db=self.config.get()['output_gain_db'],
                        aec_output_headroom_db=self.config.get()['aec_output_headroom_db'],
                        tts_mouth_enabled=self.config.get()['tts_mouth_enabled'],
                        tts_mouth=self.mouth.status(),
                        duck_sound=dict(getattr(getattr(self.app, 'duck_sounds', None), 'last', {'state': 'idle'})),
                        connection_sounds=self.connection_sounds.status(),
                        audio_playback=playback,
                        microphone=self.capture_channels.status(),
                        wake_capture=dict(getattr(getattr(self.app, 'wakeword', None), '_capture_stats', {})),
                        device_id=os.environ.get('DUCK_DEVICE_ID', ''), audio_ready=self.audio_ready,
                        cloud_connected=bool(getattr(getattr(self.app, 'protocol', None), '_mqtt_connected', False)),
                        session_cloud_region=(self.session_settings[0].get('cloud_region')
                                              if self.app is not None and self.session_settings else None),
                        onboarding=self.onboarding.snapshot())

    async def play_connection_sound(self, event, kind, gain):
        if self.gate is None or self.gate.busy() or self.stop.is_set():
            return False
        app = self.app
        if app is not None:
            player = getattr(app, 'duck_sounds', None)
            if (event == 'binding_required' or not self.audio_ready or player is None or getattr(app, '_closing', False)
                    or getattr(app, 'state', None) not in ('idle', 'listening')):
                return False
            await player.play(kind, software_gain=gain)
            return True
        if event not in ('network', 'binding_required'): return False
        # The network cue and binding prompt also work with just a USB speaker.
        # Release ALSA completely before the chat codec starts.
        def offline():
            from duck_sound import sound_pcm, amplify_sound
            cfg = self.config.get()
            output = select_audio(usb_audio_cards(), 'output', cfg['output_device'])
            sample_rate = BINDING_SAMPLE_RATE
            if event == 'binding_required':
                pcm = binding_pcm(cfg['language'], self.onboarding.snapshot().get('ipv4'))
                pause = bytes(sample_rate)  # Half a second of mono PCM16.
                pcm = pause.join([pcm] * 3)
            else:
                pcm = sound_pcm(kind, os.environ.get('DUCK_DEVICE_ID', 'XGO-Duck'), 0, sample_rate, cfg['output_gain_db'])
                pcm = amplify_sound(pcm, gain, cfg['output_gain_db'])
            token = self.gate.acquire()
            try:
                with self.bench.lock:
                    if self.stop.is_set() or self.bench.closed or self.bench.audio or self.bench.tts_busy:
                        return False
                    self.volume.apply()
                    subprocess.run(['aplay', '-q', '-D', f'plughw:{output["card"]},0',
                                    '-t', 'raw', '-f', 'S16_LE', '-r', str(sample_rate), '-c', '1', '-'],
                                   input=self.volume.pcm(pcm), stdout=subprocess.DEVNULL,
                                   stderr=subprocess.PIPE, check=True, timeout=max(4, len(pcm) / (sample_rate * 2) + 2))
                return True
            finally:
                self.gate.release(token)
        return await asyncio.to_thread(offline)

    def react_emotion(self, emotion):
        """Forward the reply emotion to the motion process without blocking."""
        if self.gate is None or self.app is None or not isinstance(emotion, str):
            return

        def send():
            try:
                request(self.motion_port, self.token, '/emotion/reaction',
                        {'emotion': emotion}, timeout=1.5)
            except (OSError, ValueError):
                pass

        threading.Thread(target=send, name='emotion-reaction', daemon=True).start()

    async def stop_session(self):
        self.mouth.stop()
        async with self.transition:
            task, self.session = self.session, None
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    def _get_emotion_audio_lock(self):
        if self._emotion_audio_lock is None:
            self._emotion_audio_lock = asyncio.Lock()
        return self._emotion_audio_lock

    def _mark_emotion_cancelled(self, upto_instance_id=None):
        """Raise the cancelled high-water mark and stop an offline aplay now."""
        with self._emotion_state_lock:
            upto = self._emotion_active_id if upto_instance_id is None else int(upto_instance_id)
            self._emotion_cancelled_upto_id = max(self._emotion_cancelled_upto_id, upto)
            session = self._emotion_offline_session
        if session is not None:
            try:
                session.terminate()
            except Exception:
                pass
        return upto

    def _cancel_emotion_offline(self, upto_instance_id=None):
        with self._emotion_state_lock:
            self._emotion_offline_active = 0
        self._mark_emotion_cancelled(upto_instance_id)

    def _play_offline_emotion(self, pcm, sample_rate, duration_s, inst_id, on_started):
        """Play an emotion WAV through ALSA while no chat codec is open."""
        if self.bench is None:
            raise ValueError('audio bench unavailable')
        cfg = self.config.get()
        output = select_audio(usb_audio_cards(), 'output', cfg['output_device'])
        cmd = ['aplay', '-q', '-D', f'plughw:{output["card"]},0', '-t', 'raw',
               '-f', 'S16_LE', '-r', str(sample_rate), '-c', '1', '-']
        with self.bench.lock:
            if self.stop.is_set() or self.bench.closed or self.bench.audio or self.bench.tts_busy:
                raise ValueError('offline audio busy')
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE)
            with self._emotion_state_lock:
                self._emotion_offline_session = proc
                self._emotion_offline_active = inst_id
            try:
                # Probe block: confirm aplay accepted the format before the
                # motion timeline starts, so a broken device fails fast.
                probe = pcm[:max(2, int(sample_rate * 0.02) * 2)]
                proc.stdin.write(probe)
                proc.stdin.flush()
                time.sleep(0.05)
                if proc.poll() is not None:
                    raise ValueError('offline aplay exited early')
                on_started()
                rest = pcm[len(probe):]
                if rest:
                    proc.stdin.write(rest)
                    proc.stdin.flush()
                proc.stdin.close()
                try:
                    proc.wait(timeout=duration_s + 3.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
            except (BrokenPipeError, ValueError):
                if proc.poll() is None:
                    proc.terminate()
            finally:
                with self._emotion_state_lock:
                    if self._emotion_offline_session is proc:
                        self._emotion_offline_session = None
                    if self._emotion_offline_active == inst_id:
                        self._emotion_offline_active = 0

    async def _run_emotion_wav(self, wav_path, label, inst_id, signal):
        """Worker: enqueue the clip on the chat codec or fall back to ALSA."""
        pcm, sample_rate, duration_s = await asyncio.to_thread(load_wav_pcm16_mono, Path(wav_path))

        def cancelled():
            with self._emotion_state_lock:
                return inst_id <= self._emotion_cancelled_upto_id

        def cancelled_locked():
            return inst_id <= self._emotion_cancelled_upto_id

        def started(mode):
            if not signal['started'].is_set():
                signal.update(mode=mode, ok=True)
                signal['started'].set()

        if cancelled():
            signal.update(ok=False, reason='stale_instance')
            signal['started'].set()
            return False
        app = self.app
        player = getattr(app, 'duck_sounds', None) if app is not None else None
        if (player is not None and self.audio_ready and not getattr(app, '_closing', False)
                and getattr(app, 'state', None) in ('idle', 'listening')):
            try:
                played = await player.play_local_pcm(
                    pcm, sample_rate, label=label, max_duration_s=12.0,
                    on_enqueued=lambda: started('codec'),
                    should_cancel=cancelled,
                    commit_lock=self._emotion_state_lock,
                    should_cancel_locked=cancelled_locked,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f'[custom-emotions] codec emotion audio failed ({label}): {exc}', flush=True)
                played = False
            if played:
                return True
        if cancelled():
            signal.update(ok=False, reason='stale_instance')
            signal['started'].set()
            return False
        try:
            await asyncio.to_thread(self._play_offline_emotion, pcm, sample_rate, duration_s,
                                    inst_id, lambda: started('offline'))
        except Exception as exc:
            print(f'[custom-emotions] offline emotion audio failed ({label}): {exc}', flush=True)
            signal.update(ok=False, reason='offline_error')
            signal['started'].set()
            return False
        if not signal['started'].is_set():
            signal.update(ok=False, reason='offline_error')
            signal['started'].set()
        return True

    async def play_emotion_wav(self, wav_path, label='emotion:unknown', instance_id=None):
        """Start one emotion clip; returns once the audio device accepted it."""
        async with self._get_emotion_audio_lock():
            if instance_id is None:
                with self._emotion_state_lock:
                    self._emotion_wav_task_id += 1
                    inst_id = self._emotion_wav_task_id
            else:
                if isinstance(instance_id, bool) or not isinstance(instance_id, int) or instance_id <= 0:
                    raise ValueError('invalid instance id')
                inst_id = instance_id
                with self._emotion_state_lock:
                    self._emotion_wav_task_id = max(self._emotion_wav_task_id, inst_id)
            with self._emotion_state_lock:
                if (inst_id <= self._emotion_cancelled_upto_id
                        or inst_id <= self._emotion_active_id):
                    return {'ok': False, 'reason': 'stale_instance'}
                self._emotion_active_id = inst_id
            old = self._emotion_wav_task
            if old is not None and not old.done() and old is not asyncio.current_task():
                old.cancel()
                await asyncio.gather(old, return_exceptions=True)
            signal = {'started': asyncio.Event(), 'mode': None, 'ok': False, 'reason': None}
            task = asyncio.create_task(self._run_emotion_wav(wav_path, label, inst_id, signal))
            self._emotion_wav_task = task

            def absorb(done):
                if done.cancelled():
                    return
                exc = done.exception()
                if exc is not None:
                    print(f'[custom-emotions] emotion audio task failed ({label}): {exc}', flush=True)
            task.add_done_callback(absorb)
            try:
                await asyncio.wait_for(signal['started'].wait(), 1.5)
            except asyncio.TimeoutError:
                self._mark_emotion_cancelled(inst_id)
                return {'ok': False, 'reason': 'enqueue_timeout'}
            if not signal['ok']:
                return {'ok': False, 'reason': signal['reason'] or 'unavailable'}
            return {'ok': True, 'mode': signal['mode'], 'instance_id': inst_id, 'label': label}

    async def stop_emotion_wav(self, upto_instance_id=None):
        async with self._get_emotion_audio_lock():
            self._cancel_emotion_offline(upto_instance_id)
            task = self._emotion_wav_task
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if self._emotion_wav_task is task:
                self._emotion_wav_task = None
        return {'ok': True}

    async def pause_for_media(self):
        await self.stop_emotion_wav()
        await self.withdraw_motion()
        await self.stop_session()
        self.next_attempt = 0
        self.update(state='media', message='Web audio owns the USB sound devices; chat will resume afterwards.')

    async def withdraw_motion(self):
        try:
            await asyncio.to_thread(request, self.motion_port, self.token, '/heartbeat', {'session': None}, .5)
        except (OSError, ValueError):
            pass

    def build_application(self, cards, cfg=None):
        cfg = self.config.get() if cfg is None else cfg
        capture_gain = CaptureGain(cfg['input_gain_db'])
        session_id = time.monotonic_ns()
        input_index = output_index = None
        channels = 1
        audio_options = {}
        if self.audio_ready:
            input_card = select_audio(cards, 'input', cfg['input_device'])
            output_card = select_audio(cards, 'output', cfg['output_device'])
            prepare_capture(input_card, cfg.get('input_auto_gain'))
            os.environ['ALSA_CONFIG_PATH'] = str(prepare_portaudio(input_card, output_card))
            # Refresh enumeration only while all PortAudio streams are closed.
            already_imported = 'sounddevice' in sys.modules
            import sounddevice as sd
            if already_imported:
                sd._terminate()
                sd._initialize()
            devices = sd.query_devices()
            channels = hardware_channels(devices, input_card)
            capabilities = capture_capabilities(input_card)
            if capabilities.get('channels'):
                channels = min(2, max(capabilities['channels']))
            # This UAC webcam advertises 16 kHz, but produces USB capture errors
            # on the tested dual-mic unit. Acquire at its supported 48 kHz and
            # let ALSA resample both channels before the product selects mono.
            capture_rate = cfg['input_sample_rate']
            if (capture_rate is None and input_card['key'].startswith('usb:0c45:636b:')
                    and 48000 in capabilities.get('rates', [])):
                capture_rate = 48000
            prepare_portaudio(input_card, output_card, capture_rate, channels)
            sd._terminate()
            sd._initialize()
            devices = sd.query_devices()
            def audio_index(name, direction):
                choices = [i for i, d in enumerate(devices) if name in d['name'] and d['max_' + direction + '_channels'] > 0]
                if not choices:
                    raise ValueError('ALSA plug device unavailable: ' + name)
                return choices[0]
            input_index, output_index = audio_index('duck_input', 'input'), audio_index('duck_output', 'output')
            self.volume.apply()
            print(f'[capture] channels={channels} mode={cfg["input_channel_mode"]} '
                  f'hardware_rate={capture_rate or "automatic"} app_rate=16000', flush=True)
        else:
            from no_audio import NoAudio
            audio_options['audio_factory'] = NoAudio
        from application import Application
        from duck_thing import DuckThing
        from voice_media import vision_type
        DuckApplication = application_type(Application, self)
        USBVision = vision_type()
        (private_directory() / 'language.ini').write_text(cfg['language'])
        self.capture_channels = CaptureChannels(channels, cfg['input_channel_mode'])
        wake_phrase, wakeword = wake_profile(cfg)
        app = DuckApplication(dict(ota_url=ota_url(cfg), enable_wakeword=cfg['enable_wakeword'] and self.audio_ready,
            enable_aec=cfg['enable_aec'], enable_camera=cfg['enable_camera'], enable_robot=True,
            audio_available=self.audio_ready, provisioned_mqtt=dict(self.onboarding.mqtt),
            provisioned_bound=self.onboarding.bound, **audio_options,
            send_wake_word_data=False, auto_start_chat=False, ambient_sound={'enabled': False},
            reminder_url=reminder_base(cfg),
            battery_provider=lambda: _battery_snapshot(self.motion_port, self.token),
            audio=dict(output_sample_rate=16000, input_device=input_index, output_device=output_index,
                       input_channels=channels, input_latency=.32, output_latency=.5, prebuffer_ms=360, aec_ref_delay_ms=600),
            wakeword=dict(wakeword, interrupt_playback=True), wake_phrase=wake_phrase,
            input_transform=capture_gain.pcm,
            output_transform=aec_playback_transform(self.volume, cfg['aec_output_headroom_db'],
                lambda: (app.audio is not None and (app.audio.aec_enabled or app.audio.wake_echo_cancel)
                         and app.audio._capture_enabled and app.audio.input_stream is not None),
                knee_volume=30),
            input_downmix=self.capture_channels.pcm,
            tts_mouth_enabled=cfg['tts_mouth_enabled'], output_observer=self.mouth.observe,
            output_reset_observer=self.mouth.stop, output_stall_observer=self._on_output_stall,
            robot_factory=lambda: DuckThing(self.motion_port, self.token, self.config, session=session_id,
                                            sound_player=lambda kind: app.mcp_quack(kind)),
            vision_factory=lambda device, client: USBVision(device, client, self.bench)))
        app.status_callback = lambda state, text: self.update(state=state, message=text, bound=app.bound)
        app._duck_session = session_id
        return app

    @staticmethod
    def _on_output_stall(stall_ms):
        print(f'[voice] USB speaker ALSA stream wedged for {stall_ms:.0f}ms; '
              'exiting (75) so kernel releases card and supervisor restarts voice.', flush=True)
        os._exit(75)

    async def chat_session(self, cfg):
        url = ota_url(cfg)
        if ota_url(self.config.get()) != url or not self.onboarding.ready_for(url):
            return
        app = None
        try:
            self.update(state='connecting', message='Opening USB audio and connecting AI Chat Pro.')
            cards = usb_audio_cards()
            before = ([(c['key'], c['card']) for c in cards], self.bench.camera_path())
            self.audio_ready = any(c['input'] for c in cards) and any(c['output'] for c in cards)
            if self.audio_ready:
                try:
                    select_audio(cards, 'input', cfg['input_device'])
                    select_audio(cards, 'output', cfg['output_device'])
                except ValueError:
                    self.audio_ready = False  # A removed selected device must not take MCP down.
            app = self.build_application(cards, cfg)
            self.app = app
            if not await app.start():
                self.update(state='unconfigured', message='Check device binding and server credentials in App logs.')
                return
            if app.bound is not True:
                self.update(state='awaiting_binding', message='Waiting for account binding.', bound=app.bound)
                return
            self.update(state='idle' if self.audio_ready else 'waiting_audio',
                message='Listening for the wake word.' if self.audio_ready else
                        'MCP service running; waiting for USB microphone and speaker.', bound=app.bound)
            while True:
                await asyncio.sleep(2)
                if before != ([(c['key'], c['card']) for c in usb_audio_cards()], self.bench.camera_path()):
                    self.update(state='waiting_audio', message='USB audio/video changed; reopening devices.')
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Network provider exceptions may contain credentials. Keep detailed
            # provider diagnostics in the SDK's own redacted logging paths.
            self.update(state='waiting_audio', message='Chat unavailable: ' + type(exc).__name__)
        finally:
            await self.withdraw_motion()
            if app is not None:
                try:
                    await app.shutdown()
                except Exception as exc:
                    print('[voice] cleanup:', type(exc).__name__, flush=True)
            self.app = None
            self.audio_ready = False
            self.next_attempt = time.monotonic() + 5

    def queue_feedback(self, event):
        """Play one short local exploration line without opening a chat session.

        Local WAVs are required on purpose: routing feedback through the chat
        TTS path leaves the microphone listening and the assistant then answers
        its own prompt.  The normal emotion-audio path does not do that.
        """
        text = feedback_line(self.config.get().get('language', 'cn'), event)
        app, loop = self.app, self.loop
        if app is None or loop is None or not self.audio_ready:
            return {'ok': False, 'reason': 'voice_not_ready', 'text': text}
        audio = getattr(app, 'audio', None)
        sounds = getattr(app, 'duck_sounds', None)
        previous = getattr(sounds, 'last', None)
        ours = (isinstance(previous, dict)
                and str(previous.get('kind') or '').startswith('explore:'))
        audio_busy = audio is not None and not audio.is_playback_idle()
        if (getattr(app, 'state', None) not in ('idle', 'listening')
                or (audio_busy and not ours)
                or (self.gate is not None and self.gate.busy())):
            return {'ok': False, 'reason': 'voice_busy', 'text': text}
        language = self.config.get().get('language', 'cn')
        path = Path(__file__).resolve().parent / 'assets' / 'autonomy' / f'{event}-{language}.wav'
        if not path.is_file():
            return {'ok': False, 'reason': 'prompt_missing', 'text': text}
        now = time.monotonic()
        with self._feedback_lock:
            if now - self._feedback_at < 0.1:
                return {'ok': False, 'reason': 'feedback_throttled', 'text': text}
            self._feedback_at = now
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.play_emotion_wav(str(path), label='explore:' + event), loop)
            result = future.result(timeout=2.5)
        except Exception as exc:
            print('[voice] exploration feedback failed:', event, type(exc).__name__, exc,
                  flush=True)
            return {'ok': False, 'reason': 'playback_error', 'text': text}
        if not isinstance(result, dict) or not result.get('ok'):
            return {'ok': False,
                    'reason': result.get('reason', 'unavailable') if isinstance(result, dict) else 'unavailable',
                    'text': text}
        return {'ok': True, 'queued': True, 'text': text,
                'mode': result.get('mode'), 'label': 'explore:' + event}

    def dispatch(self, method, path, body):
        if method == 'GET' and path == '/status':
            return self.status()
        if method == 'POST' and path == '/config':
            return self.config.update(body)
        if method == 'POST' and path == '/region':
            if not isinstance(body, dict) or set(body) != {'cloud_region'}:
                raise ValueError('Select cn or global.')
            return self.config.select_region(body['cloud_region'])
        if method == 'POST' and path == '/battery-warning':
            self.bench.play_battery_warning(reminder=body.get('reminder') is True)
            return {'ok': True}
        if method == 'POST' and path == '/feedback':
            if not isinstance(body, dict) or set(body) != {'event'}:
                raise ValueError('Expected {event: start|blocked|rest|wake|arrived|resume|stop|tilt|interrupted}.')
            return self.queue_feedback(body.get('event'))
        if method == 'POST' and path == '/duck-call':
            kind = body.get('kind')
            DuckSoundPlayer.validate(kind)
            if self.gate.busy():
                raise ValueError('Audio is busy. Stop playback or recording first.')
            app = self.app
            if app is not None and self.audio_ready:
                return app.duck_sounds.call(kind)
            self.bench.audio_start('playing', source=f'duck-{kind}')
            return {'ok': True}
        if method == 'POST' and path == '/play-wav':
            rel_path = body.get('path')
            label = body.get('label', 'emotion:unknown')
            instance_id = body.get('instance_id')
            if not isinstance(rel_path, str) or not rel_path:
                raise ValueError('path must be a relative WAV path')
            if not isinstance(label, str) or not label.startswith('emotion:'):
                raise ValueError('label must start with emotion:')
            if instance_id is not None and (isinstance(instance_id, bool)
                                            or not isinstance(instance_id, int) or instance_id <= 0):
                raise ValueError('instance_id must be a positive integer')
            full = resolve_emotion_wav_path(default_emotions_dir(), rel_path)
            if self.loop is None:
                raise ValueError('voice runtime is not ready')
            future = asyncio.run_coroutine_threadsafe(
                self.play_emotion_wav(str(full), label=label, instance_id=instance_id), self.loop)
            try:
                return future.result(timeout=2.5)
            except concurrent.futures.TimeoutError:
                future.cancel()
                return {'ok': False, 'reason': 'enqueue_timeout'}
        if method == 'POST' and path == '/stop-wav':
            upto = body.get('upto_instance_id')
            if upto is not None and (isinstance(upto, bool) or not isinstance(upto, int) or upto <= 0):
                raise ValueError('upto_instance_id must be a positive integer')
            self._mark_emotion_cancelled(upto)
            if self.loop is None:
                return {'ok': True}
            future = asyncio.run_coroutine_threadsafe(self.stop_emotion_wav(upto), self.loop)
            future.add_done_callback(lambda f: None if f.cancelled() else f.exception())
            return {'ok': True}
        if method == 'POST' and path == '/stop':
            self.loop.call_soon_threadsafe(self.stop.set)
            return {'ok': True}
        raise ValueError('Unknown voice IPC route')

    def _reminder_loop(self):
        device = os.environ.get('DUCK_DEVICE_ID', '') or getattr(self.app, 'device_id', '')
        print('[reminder] polling for', device, flush=True)
        while not self.stop.is_set():
            # 只是兜底：主路径是服务端推送。间隔太短会在到点那一秒和推送抢，
            # 两边各开一次会话互相拆台。
            time.sleep(60)
            try:
                app = self.app
                if not device or app is None:
                    continue
                base = reminder_base(self.config.get())
                query = f'device_id={urllib.parse.quote(device)}'
                client_id = push_client_id()
                if client_id:
                    # 服务端拿到 MQTT 标识才能主动推送；轮询仍是兜底。
                    query += f'&client_id={urllib.parse.quote(client_id)}'
                with urllib.request.urlopen(
                    f'{base}/api/reminders/due?{query}',
                    timeout=5,
                ) as resp:
                    data = json.load(resp)
                for item in data.get('reminders') or []:
                    print('[reminder] due', item.get('id'), item.get('text'),
                          'state=', getattr(app, 'state', '?'), flush=True)
                    wake = reminder_wake(item)
                    future = asyncio.run_coroutine_threadsafe(
                        app.announce_reminder(wake), self.loop
                    )
                    try:
                        spoken = future.result(timeout=40)
                    except Exception as exc:
                        print('[reminder] notify error:', type(exc).__name__, exc, flush=True)
                        spoken = False
                    print('[reminder] notify ->', spoken, flush=True)
            except Exception as exc:
                print('[reminder] poll error:', type(exc).__name__, exc, flush=True)
                continue

    async def run(self):
        self.loop = asyncio.get_running_loop()
        from voice_media import AudioGate, MediaBench, start_media
        self.gate = AudioGate(self)
        self.bench = MediaBench(self.config, self.volume, self.gate)
        media, media_thread = start_media(self.bench, int(os.environ.get('DUCK_MEDIA_PORT', 9528)))
        threading.Thread(target=self._reminder_loop, daemon=True).start()
        ipc = JsonServer(int(os.environ.get('DUCK_VOICE_PORT', 9530)), self.token, self.dispatch)
        ipc.start()
        self.mouth.start()
        onboarding_task = asyncio.create_task(self.onboarding.run())
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.loop.add_signal_handler(sig, self.stop.set)
        try:
            while not self.stop.is_set():
                cfg = self.config.get()
                if onboarding_task.done():
                    onboarding_task.result()
                    raise RuntimeError('Onboarding lifecycle stopped unexpectedly.')
                settings = ({k: v for k, v in cfg.items()
                             if k not in ('volume', 'voice_motion_enabled', 'remote_motion_enabled', 'enable_aec')},
                            self.onboarding.generation)
                if settings != self.session_settings:
                    await self.stop_session()
                    self.session_settings = settings
                    self._applied_aec = cfg['enable_aec']
                    self.next_attempt = 0
                elif (self.app is not None and not getattr(self.app, '_closing', False)
                      and cfg['enable_aec'] != self._applied_aec):
                    want_aec = bool(cfg['enable_aec'])
                    self._applied_aec = want_aec
                    if bool(getattr(self.app, 'aec_enabled', want_aec)) != want_aec:
                        apply_aec = getattr(self.app, 'apply_aec_enabled', None)
                        if callable(apply_aec):
                            try:
                                apply_aec(want_aec)
                            except Exception as exc:
                                print(f'[voice] Live AEC toggle failed: {exc}', flush=True)
                setup = self.onboarding.snapshot()
                cloud_ready = self.onboarding.ready_for(ota_url(cfg))
                cloud_connected = bool(cloud_ready and self.app is not None and self.app.bound is True
                    and getattr(getattr(self.app, 'protocol', None), '_mqtt_connected', False))
                if cfg['enabled']:
                    binding_required = setup['state'] == 'awaiting_binding' and setup.get('cached') is False
                    self.connection_sounds.poll(setup.get('wifi_connected'), cloud_connected,
                                                binding_required=binding_required)
                emotion_busy = (self._emotion_offline_session is not None
                                or (self._emotion_wav_task is not None
                                    and not self._emotion_wav_task.done()))
                ready = (cfg['enabled'] and not self.gate.busy() and cloud_ready
                         and not (self.app is None and (self.connection_sounds.offline_busy
                                                        or emotion_busy)))
                if not ready and self.session is not None:
                    await self.stop_session()
                if ready and (self.session is None or self.session.done()) and time.monotonic() >= self.next_attempt:
                    self.session = asyncio.create_task(self.chat_session(cfg))
                if not cfg['enabled']:
                    self.update(state='disabled', message='Chat disabled; original web media remains available.')
                elif not cloud_ready:
                    setup = self.onboarding.snapshot()
                    self.update(state=setup['state'], bound=self.onboarding.bound,
                                message=setup.get('hardware_error') or
                                        'Waiting for Wi-Fi and phone account binding; USB audio is optional.')
                try:
                    session_id = (self.app._duck_session if self.app is not None and ready
                                  and not getattr(self.app, '_closing', False) else None)
                    await asyncio.to_thread(request, self.motion_port, self.token, '/heartbeat', {'session': session_id}, .3)
                except (OSError, ValueError):
                    pass
                parent = os.environ.get('DUCK_PARENT_PID')
                if parent and os.getppid() != int(parent):
                    self.stop.set()
                try:
                    await asyncio.wait_for(self.stop.wait(), .2)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.stop_emotion_wav()
            await self.connection_sounds.close()
            await self.stop_session()
            await asyncio.to_thread(self.mouth.close)
            self.mouth_sender.close()
            self.onboarding.stop.set()
            onboarding_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await onboarding_task
            await asyncio.to_thread(self.bench.close)
            await asyncio.to_thread(media.shutdown)
            media.server_close()
            media_thread.join(timeout=2)
            await asyncio.to_thread(ipc.close)


def main():
    # Bound GIL handoff latency between media HTTP/camera threads and voice/wakeword threads.
    sys.setswitchinterval(0.001)
    os.umask(0o077)
    private_directory()
    os.environ.update(LUWU_ROOT=str(VENDOR), DUCK_VOICE_STATE_DIR=str(PRIVATE),
        DUCK_DEVICE_ID=device_identity(), DUCK_BOARD_TYPE='XGO-Duck',
        DUCK_LANGUAGE_FILE=str(PRIVATE / 'language.ini'), DUCK_DOUBAO_CONFIG=str(PRIVATE / 'doubao.json'),
        DUCK_APP_VERSION_FILE=str(Path(__file__).resolve().parents[1] / 'version.txt'))
    sys.path.insert(0, str(VENDOR))
    sys.path.insert(0, str(VENDOR / 'apps/voice_chat'))
    token = os.environ['DUCK_IPC_TOKEN']
    print('[voice] device identity:', os.environ['DUCK_DEVICE_ID'], flush=True)
    asyncio.run(Runtime(token, int(os.environ.get('DUCK_MOTION_PORT', 9531))).run())


if __name__ == '__main__':
    main()
