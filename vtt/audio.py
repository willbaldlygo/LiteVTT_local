"""Audio capture module for LiteType.

Captures audio from the microphone and returns numpy arrays
suitable for Whisper transcription (16kHz mono float32).
"""

import numpy as np
import sounddevice as sd
from typing import Optional
import threading


class MicrophoneStuck(RuntimeError):
    """The audio system stopped responding while LiteType was releasing
    the microphone. Only restarting LiteType clears it."""

    def __init__(self):
        super().__init__("The microphone stopped responding. Restart LiteType to fix it.")


class AudioRecorder:
    """Records audio from the default microphone."""

    SAMPLE_RATE = 16000  # Whisper expects 16kHz
    CHANNELS = 1  # Mono
    # How long to wait for PortAudio to stop or reset before giving up on it.
    # A healthy stop takes a few milliseconds.
    STOP_TIMEOUT = 2.0

    def __init__(self, preferred_mics: list[str] | None = None):
        # Device names in priority order, matched case-insensitively by
        # substring. Empty means follow the system default input.
        self.preferred_mics = list(preferred_mics or [])
        self._recording = False
        self._audio_buffer: list[np.ndarray] = []
        self._stream: Optional[sd.InputStream] = None
        self._lock = threading.Lock()
        self._device_sample_rate = self.SAMPLE_RATE
        # Set once a stop/reset hangs. After that any PortAudio call could
        # hang too, so LiteType stops touching the mic until restarted.
        self.stuck = False

    def _run_with_timeout(self, action, label: str) -> bool:
        """Run action() on a helper thread, waiting up to STOP_TIMEOUT.

        PortAudio's stop on macOS can deadlock with CoreAudio's own audio
        thread when the device has gone dead (another app took the mic, the
        input device changed, sleep/wake). That call never returns and
        raises nothing, so running it directly would freeze LiteType. If it
        hangs, leave the helper thread behind, mark the recorder stuck and
        carry on. Returns True if the action finished in time.
        """
        done = threading.Event()

        def run():
            try:
                action()
            except Exception as e:
                print(f"Warning: {label} failed: {e}")
            finally:
                done.set()

        threading.Thread(target=run, daemon=True, name=f"litetype-{label}").start()
        if done.wait(self.STOP_TIMEOUT):
            return True
        print(f"!!! LiteType: {label} did not finish within {self.STOP_TIMEOUT:.0f}s; "
              f"the audio system is stuck. Restart LiteType to use the mic again.")
        self.stuck = True
        return False

    def _release_stream(self) -> None:
        """Stop and close the current stream without ever blocking for long."""
        stream, self._stream = self._stream, None
        if stream is None:
            return

        def close():
            stream.stop()
            stream.close()

        self._run_with_timeout(close, "stopping the microphone")

    def reset_audio_system(self) -> None:
        """Re-initialise PortAudio after the mic handed back pure silence,
        so the next recording opens a fresh connection instead of reusing a
        dead one. Safe to call only while no stream is open."""
        if self._stream is None and not self.stuck:
            self._run_with_timeout(self.refresh_devices, "resetting audio")

    def _audio_callback(self, indata: np.ndarray, frames: int,
                        time_info, status) -> None:
        """Called by sounddevice for each audio chunk."""
        if status:
            print(f"Audio status: {status}")
        if self._recording:
            with self._lock:
                self._audio_buffer.append(indata.copy())

    @staticmethod
    def refresh_devices() -> None:
        """Make PortAudio re-scan audio devices (takes a few ms). It only
        enumerates once at start-up otherwise, so it misses mics plugged in
        later. Never call this while a stream is open."""
        sd._terminate()
        sd._initialize()

    @staticmethod
    def list_input_devices() -> list[str]:
        """Names of all devices that can record, in PortAudio's order."""
        try:
            return [d['name'] for d in sd.query_devices() if d['max_input_channels'] > 0]
        except Exception as e:
            print(f"Warning: Could not list input devices: {e}")
            return []

    def _find_preferred_device(self) -> Optional[int]:
        """Index of the first connected preferred mic, or None."""
        try:
            devices = list(sd.query_devices())
        except Exception as e:
            print(f"Warning: Could not list input devices: {e}")
            return None
        for wanted in self.preferred_mics:
            for index, d in enumerate(devices):
                if d['max_input_channels'] > 0 and wanted.lower() in d['name'].lower():
                    return index
        return None

    def _resolve_device(self) -> Optional[int]:
        """Pick the input device to record from. None = system default."""
        if not self.preferred_mics:
            return None
        device = self._find_preferred_device()
        if device is None:
            # Maybe it was plugged in after launch -- rescan once
            self.refresh_devices()
            device = self._find_preferred_device()
        if device is None:
            print(f"Preferred mic(s) {self.preferred_mics} not connected; using system default.")
        return device

    def _open_stream(self) -> sd.InputStream:
        """Open a new input stream at the current default device's own
        native sample rate, rather than forcing SAMPLE_RATE on the
        hardware. Demanding a fixed rate the device doesn't currently
        support is a common trigger for PortAudio's "Invalid Property
        Value" error, especially right after the OS has changed what the
        default input device is. stop_recording() resamples to
        SAMPLE_RATE in software afterwards."""
        device = self._resolve_device()
        try:
            device_info = sd.query_devices(device, kind='input')
            self._device_sample_rate = int(device_info['default_samplerate'])
            print(f">>> Mic: {device_info.get('name', '?')}")
        except Exception as e:
            print(f"Warning: Could not query input device samplerate: {e}")
            self._device_sample_rate = self.SAMPLE_RATE

        stream = sd.InputStream(
            device=device,
            samplerate=self._device_sample_rate,
            channels=self.CHANNELS,
            dtype='float32',
            callback=self._audio_callback
        )
        stream.start()
        return stream

    def start_recording(self) -> None:
        """Start capturing audio from the microphone."""
        if self.stuck:
            raise MicrophoneStuck()

        # Ensure previous stream is closed
        self._release_stream()
        if self.stuck:
            raise MicrophoneStuck()

        with self._lock:
            self._audio_buffer = []

        try:
            self._stream = self._open_stream()
            self._recording = True
        except Exception as first_error:
            # PortAudio only enumerates audio devices once, at process
            # start, so it can hold a stale view of the world after a
            # device change (a call app switching devices, a sleep/wake
            # cycle). Force it to re-scan and retry once before giving up
            # -- without this, every future attempt fails identically,
            # forever, until the process is restarted.
            print(f"Error starting recording stream: {first_error}")
            print("Refreshing audio devices and retrying once...")
            try:
                self.refresh_devices()
                self._stream = self._open_stream()
                self._recording = True
            except Exception as retry_error:
                print(f"!!! LiteType: microphone failed to open twice in a row "
                      f"({retry_error}). Try restarting LiteType, or check "
                      f"System Settings > Sound.")
                self._recording = False
                self._stream = None
                raise retry_error

    def stop_recording(self) -> np.ndarray:
        """Stop recording and return the captured audio as float32 at 16kHz.

        Never hangs: if the stream won't stop, the audio captured so far is
        still returned and `stuck` is set for the caller to report."""
        self._recording = False
        self._release_stream()

        with self._lock:
            if not self._audio_buffer:
                return np.array([], dtype=np.float32)

            # Concatenate all chunks and flatten to 1D
            audio = np.concatenate(self._audio_buffer, axis=0)
            audio = audio.flatten()
            self._audio_buffer = []

        return self._resample_to_target(audio, self._device_sample_rate)

    def _resample_to_target(self, audio: np.ndarray, orig_rate: int) -> np.ndarray:
        """Resample captured audio to SAMPLE_RATE (Whisper expects 16kHz)."""
        if orig_rate == self.SAMPLE_RATE or audio.size == 0:
            return audio
        duration = audio.shape[0] / orig_rate
        target_len = int(round(duration * self.SAMPLE_RATE))
        orig_x = np.linspace(0, duration, num=audio.shape[0], endpoint=False)
        target_x = np.linspace(0, duration, num=target_len, endpoint=False)
        return np.interp(target_x, orig_x, audio).astype(np.float32)

    def is_recording(self) -> bool:
        """Check if currently recording."""
        return self._recording
