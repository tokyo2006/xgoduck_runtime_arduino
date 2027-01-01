"""Small product adapter around the production AI Chat Pro SDK."""
from ipaddress import IPv4Address
import math
import os
from pathlib import Path
import httpx
import numpy as np
from app_paths import DATA
from duck_sound import DuckSoundPlayer
from local_ipc import request as local_ipc_request

BATTERY_EMPTY_V = 6.6
BATTERY_FULL_V = 8.4

WAKE_CUE = Path(__file__).with_name('assets') / 'wake-hello.wav'  # 固定双声鸭叫


def reaction_emotion_from_message(data):
    """Reply emotion from the server's one-per-answer `llm` packet.

    State transitions also use `emotion` (listen/thinking/neutral), so only
    the `llm` message may drive a gesturing reaction.
    """
    if (isinstance(data, dict) and data.get('type') == 'llm'
            and isinstance(data.get('emotion'), str) and data['emotion']):
        return data['emotion']
    return None


def application_type(base, runtime):
    class DuckApplication(base):
        def __init__(self, config):
            super().__init__(config)
            self.aec_enabled = bool(config.get('enable_aec', False))
            self.duck_sounds = DuckSoundPlayer(self, getattr(runtime, 'config', None))

        def _init_wakeword(self):
            super()._init_wakeword()
            ww = self.wakeword
            # 这颗 USB 麦克风输入偏小（实测 RMS 只有 ~200/32768），唤醒模型
            # 需要 ×12 增益才能到训练时的电平（旧版 _wake_feed 的做法）。
            if ww is not None and not getattr(ww, '_gain_wrapped', False):
                raw = ww.feed_pcm
                def feed(pcm, *args, **kwargs):
                    # 自适应归一化到模型熟悉的电平：固定 ×12 在嘈杂房间会把
                    # 语音推到削波，唤醒分反而掉到 0.002（实测）。这里按 RMS
                    # 拉到 ~3000，最多放大 30 倍。
                    try:
                        arr = np.frombuffer(pcm, dtype='<i2').astype(np.float32)
                        rms = float(np.sqrt(np.mean(arr * arr))) if arr.size else 0.0
                        # 实测拉到 3000 时唤醒分只有 0.20；旧版固定 ×12（约 2000）能到 0.3-0.8
                        target = 2000.0
                        gain = min(30.0, target / rms) if 0 < rms < target else 1.0
                        if gain != 1.0:
                            arr *= gain
                            np.clip(arr, -32768, 32767, out=arr)
                            pcm = arr.astype('<i2').tobytes()
                    except Exception:
                        pass
                    return raw(pcm, *args, **kwargs)
                ww.feed_pcm = feed
                ww._gain_wrapped = True
                # super()._init_wakeword() 已经把原始 feed_pcm 绑到 on_idle_audio，
                # 换掉包装后会绑定不更新，这里重新挂一次。
                if self.audio is not None and getattr(self, '_shared_wake_capture', False):
                    self.audio.on_idle_audio = feed
                if self.audio is not None and self.audio.on_chat_wake_audio is not None:
                    self.audio.on_chat_wake_audio = feed

        def _get_volume(self):
            return runtime.config.get()['volume']

        def _wake_word(self):
            return self.config.get('wake_phrase') or ('Hi Luka' if self._lang() == 'en' else '小鸭小鸭')

        def _play_wake_sound(self):
            self.audio.play_wav(str(WAKE_CUE))

        def _handle_tts(self, data):
            if (data.get('state') == 'stop'
                    and getattr(self, '_is_server_tts_interrupt', lambda _: False)(data)):
                # An abort must not wait behind a local Duck.Quack sound or
                # replay its deferred old answer after the interruption.
                self.duck_sounds.cancel('server interrupted')
            if self.duck_sounds.defer('tts', dict(data)):
                return
            result = super()._handle_tts(data)
            mouth = getattr(runtime, 'mouth', None)
            if (mouth is not None and data.get('state') == 'start' and self.state == 'speaking'
                    and not getattr(self, 'aborted', False) and self.config.get('tts_mouth_enabled', True)):
                mouth.begin(self._duck_session)
            return result

        def _on_incoming_audio(self, payload, timestamp):
            if not self.duck_sounds.defer('audio', payload, timestamp):
                return super()._on_incoming_audio(payload, timestamp)

        def _on_incoming_json(self, data):
            emotion = reaction_emotion_from_message(data)
            if emotion is not None:
                print(f'[emotion] llm -> {emotion}', flush=True)
                runtime.react_emotion(emotion)
            if data.get('type') == 'stt' and data.get('text'):
                self.duck_sounds.cancel('new user speech')
            return super()._on_incoming_json(data)

        def _set_state(self, state):
            if state != self.state and hasattr(self, 'duck_sounds'):
                # Rendering/waiting for the previous answer can span normal
                # LISTENING/SPEAKING transitions. No local PCM is owned yet.
                # Active playback and session-ending transitions still cancel.
                player = self.duck_sounds
                if player.playing or state not in ('listening', 'speaking'):
                    player.cancel('chat state changed')
            result = super()._set_state(state)
            if self.state != 'speaking' and getattr(runtime, 'mouth', None) is not None:
                runtime.mouth.stop()
            return result

        async def abort_speaking(self, *args, **kwargs):
            self.duck_sounds.cancel('chat interrupted')
            if getattr(runtime, 'mouth', None) is not None:
                runtime.mouth.stop()
            return await super().abort_speaking(*args, **kwargs)

        async def shutdown(self):
            self.duck_sounds.cancel('chat stopped')
            if getattr(runtime, 'mouth', None) is not None:
                runtime.mouth.stop()
            return await super().shutdown()

        def _luwuos_version(self):
            return Path(os.environ['DUCK_APP_VERSION_FILE']).read_text().strip()

        def _device_sn(self):
            return os.environ.get('DUCK_DEVICE_ID', '').replace(':', '').upper()

        @staticmethod
        def _valid_ipv4(value):
            if not isinstance(value, str):
                return None
            text = value.strip()
            if not text:
                return None
            try:
                address = IPv4Address(text)
            except ValueError:
                return None
            if (address.is_unspecified or address.is_loopback or address.is_link_local
                    or address.is_multicast or address.is_reserved):
                return None
            return str(address)

        def _onboarding_ipv4(self):
            onboarding = getattr(runtime, 'onboarding', None)
            snapshot_fn = getattr(onboarding, 'snapshot', None)
            if not callable(snapshot_fn):
                return None
            try:
                snapshot = snapshot_fn()
            except Exception:
                return None
            if not isinstance(snapshot, dict) or snapshot.get('wifi_connected') is False:
                return None
            return self._valid_ipv4(snapshot.get('ipv4'))

        def _wifi_info(self):
            socket = os.environ.get('DUCK_GAMEPAD_SOCKET', str(DATA / 'gamepad.sock'))
            info = {'type': 'wifi'}
            ip = None
            try:
                with httpx.Client(transport=httpx.HTTPTransport(uds=socket), base_url='http://gamepad',
                                  timeout=1.5, trust_env=False) as client:
                    try:
                        response = client.get('/network')
                        response.raise_for_status()
                        data = response.json()
                        if isinstance(data, dict):
                            info = dict(data)
                            info.setdefault('type', 'wifi')
                            ip = self._valid_ipv4(info.get('ip') or info.get('ipv4'))
                    except (OSError, httpx.HTTPError, ValueError):
                        pass
                    if not ip:
                        ip = self._onboarding_ipv4()
                    if not ip:
                        try:
                            status_resp = client.get('/status')
                            status_resp.raise_for_status()
                            status_data = status_resp.json()
                            provisioning = status_data.get('provisioning') if isinstance(status_data, dict) else None
                            network = provisioning.get('network') if isinstance(provisioning, dict) else None
                            if isinstance(network, dict) and network.get('connected') is True:
                                ip = self._valid_ipv4(network.get('ipv4'))
                        except (OSError, httpx.HTTPError, ValueError):
                            pass
            except (OSError, httpx.HTTPError, ValueError):
                ip = self._onboarding_ipv4()
            if ip:
                info['ip'] = ip
            else:
                info.pop('ip', None)
            return info

        @staticmethod
        def _battery_level_from_voltage(voltage_v):
            if isinstance(voltage_v, bool) or not isinstance(voltage_v, (int, float)):
                return None
            if not math.isfinite(voltage_v) or voltage_v < 0.1:
                return None
            # 2S Li-ion (6.6 V cutoff .. 8.4 V full), matching RIG-Omni 2S boards and controller.LOW_BATTERY_MV.
            return max(0, min(100, round((voltage_v - BATTERY_EMPTY_V) / (BATTERY_FULL_V - BATTERY_EMPTY_V) * 100.0)))

        def _battery_info(self):
            port = getattr(runtime, 'motion_port', None)
            token = getattr(runtime, 'token', None)
            if isinstance(port, bool) or not isinstance(port, int) or port <= 0 or not isinstance(token, str) or not token:
                return None
            try:
                data = local_ipc_request(port, token, '/state', timeout=1.0)
            except (OSError, ValueError, TypeError):
                return None
            motion = data.get('motion') if isinstance(data, dict) else None
            if not isinstance(motion, dict):
                return None
            raw_battery = motion.get('battery') if isinstance(motion.get('battery'), dict) else {}
            voltage_v = raw_battery.get('voltage_v')
            level = self._battery_level_from_voltage(voltage_v)
            if level is None:
                voltage_v = motion.get('voltage_v')
                level = self._battery_level_from_voltage(voltage_v)
            if level is None:
                return None
            info = {
                'level': level,
                'charging': False,
                'voltage_v': round(float(voltage_v), 2),
            }
            if isinstance(raw_battery.get('low'), bool):
                info['low'] = raw_battery['low']
            return info

        def mcp_get_device_status(self):
            status = super().mcp_get_device_status()
            battery = self._battery_info()
            if battery is not None:
                status['battery'] = battery
            return status

        def mcp_get_system_info(self):
            info = super().mcp_get_system_info()
            info.update(mac_address=os.environ.get('DUCK_DEVICE_ID', ''), chip_model_name='Arduino UNO Q')
            info['application'].update(name='xgoduck-ai', version=self._luwuos_version())
            board = dict(model='XGO-Duck / Arduino UNO Q', sn=self._device_sn())
            ip = self._wifi_info().get('ip')
            if ip:
                board['ip'] = ip
            info['board'] = board
            info['screen'] = dict(present=False, width=0, height=0)
            info['audio'] = dict(available=bool(self.config.get('audio_available', True)))
            return info

        def _screen_resolution(self):
            return 0, 0

        def mcp_camera_set_light(self, enabled):
            if enabled is True and not self.mcp_camera_available():
                raise ValueError('摄像头不可用。')
            return runtime.bench.set_camera_light(enabled)

        def mcp_camera_close(self):
            return runtime.bench.camera_stop()

        def mcp_screen_get_info(self):
            return dict(present=False, width=0, height=0, monochrome=False)

        async def start_chat(self, wake_word=None):
            if not self.config.get('audio_available', True):
                runtime.update(state='waiting_audio', message='MCP service running; waiting for USB microphone and speaker.')
                return
            return await super().start_chat(wake_word)

        async def _refresh_credentials(self):
            if self._closing:
                return None
            settings = await runtime.onboarding.refresh_credentials(self.config.get('ota_url', ''))
            if self._closing:
                return None
            self.bound = runtime.onboarding.bound
            return settings

        def mcp_set_volume(self, volume):
            runtime.volume.apply(volume)
            return True

        def mcp_quack(self, kind):
            return self.duck_sounds.call(kind)

        def mcp_set_language(self, language):
            code = {'zh-CN': 'cn', 'en-US': 'en', 'cn': 'cn', 'en': 'en'}.get(language)
            if code is None:
                raise ValueError('language must be zh-CN/en-US')
            runtime.config.update({'language': code})
            # Runtime reopens the session. A preset region keeps its wake phrase.
            return 'Language set to: ' + ('zh-CN' if code == 'cn' else 'en-US')

        def mcp_set_aec(self, enable):
            result = super().mcp_set_aec(enable)
            runtime.config.update({'enable_aec': self.aec_enabled})
            return result

        def mcp_reboot(self):
            return False

    return DuckApplication
