"""Tests for microphone capture and recovery logic in vtt.audio.AudioRecorder."""

import threading
import time

import numpy as np
import pytest
from unittest.mock import MagicMock, patch

from vtt.audio import AudioRecorder, MicrophoneStuck


# ---------------------------------------------------------------------------
# Resampling to Whisper's expected 16kHz
# ---------------------------------------------------------------------------

class TestResampleToTarget:
    def test_same_rate_returns_audio_unchanged(self):
        recorder = AudioRecorder()
        audio = np.array([0.1, 0.2, 0.3], dtype=np.float32)
        result = recorder._resample_to_target(audio, AudioRecorder.SAMPLE_RATE)
        assert result is audio

    def test_empty_audio_returns_unchanged(self):
        recorder = AudioRecorder()
        audio = np.array([], dtype=np.float32)
        result = recorder._resample_to_target(audio, 48000)
        assert result.size == 0

    def test_downsamples_to_expected_length(self):
        recorder = AudioRecorder()
        # 1 second of audio at 48kHz should become ~1 second at 16kHz.
        audio = np.linspace(-1, 1, 48000, dtype=np.float32)
        result = recorder._resample_to_target(audio, 48000)
        assert result.dtype == np.float32
        assert abs(len(result) - 16000) <= 1

    def test_upsamples_to_expected_length(self):
        recorder = AudioRecorder()
        audio = np.linspace(-1, 1, 8000, dtype=np.float32)
        result = recorder._resample_to_target(audio, 8000)
        assert abs(len(result) - 16000) <= 1

    def test_resampled_values_stay_within_original_range(self):
        recorder = AudioRecorder()
        audio = np.sin(np.linspace(0, 2 * np.pi, 4000)).astype(np.float32)
        result = recorder._resample_to_target(audio, 8000)
        assert result.max() <= audio.max() + 1e-3
        assert result.min() >= audio.min() - 1e-3


# ---------------------------------------------------------------------------
# Recovery when opening the microphone fails
# ---------------------------------------------------------------------------

class TestStartRecordingRetry:
    def test_opens_successfully_on_first_try(self):
        recorder = AudioRecorder()
        mock_stream = MagicMock()
        with patch('vtt.audio.sd.query_devices', return_value={'default_samplerate': 16000}), \
             patch('vtt.audio.sd.InputStream', return_value=mock_stream) as mock_input_stream, \
             patch('vtt.audio.sd._terminate') as mock_terminate:
            recorder.start_recording()

        mock_input_stream.assert_called_once()
        mock_terminate.assert_not_called()
        assert recorder.is_recording()
        assert recorder._stream is mock_stream

    def test_refreshes_devices_and_retries_once_on_failure(self):
        recorder = AudioRecorder()
        good_stream = MagicMock()
        with patch('vtt.audio.sd.query_devices', return_value={'default_samplerate': 16000}), \
             patch('vtt.audio.sd.InputStream',
                   side_effect=[RuntimeError("Invalid Property Value"), good_stream]) as mock_input_stream, \
             patch('vtt.audio.sd._terminate') as mock_terminate, \
             patch('vtt.audio.sd._initialize') as mock_initialize:
            recorder.start_recording()

        assert mock_input_stream.call_count == 2
        mock_terminate.assert_called_once()
        mock_initialize.assert_called_once()
        assert recorder.is_recording()
        assert recorder._stream is good_stream

    def test_raises_and_does_not_loop_when_both_attempts_fail(self):
        recorder = AudioRecorder()
        with patch('vtt.audio.sd.query_devices', return_value={'default_samplerate': 16000}), \
             patch('vtt.audio.sd.InputStream',
                   side_effect=RuntimeError("Invalid Property Value")) as mock_input_stream, \
             patch('vtt.audio.sd._terminate') as mock_terminate, \
             patch('vtt.audio.sd._initialize') as mock_initialize:
            with pytest.raises(RuntimeError):
                recorder.start_recording()

        # Exactly one retry -- not an infinite loop.
        assert mock_input_stream.call_count == 2
        mock_terminate.assert_called_once()
        mock_initialize.assert_called_once()
        assert not recorder.is_recording()
        assert recorder._stream is None


# ---------------------------------------------------------------------------
# start_recording -> stop_recording integration: the captured device rate
# is what stop_recording resamples from.
# ---------------------------------------------------------------------------

class TestStartStopIntegration:
    def test_stop_recording_resamples_using_the_rate_start_recording_opened_at(self):
        recorder = AudioRecorder()
        mock_stream = MagicMock()
        with patch('vtt.audio.sd.query_devices', return_value={'default_samplerate': 48000}), \
             patch('vtt.audio.sd.InputStream', return_value=mock_stream):
            recorder.start_recording()

        # Simulate the callback having captured 48kHz audio.
        chunk = np.zeros((4800, 1), dtype=np.float32)  # 0.1s at 48kHz
        recorder._audio_buffer.append(chunk)

        audio = recorder.stop_recording()
        # 0.1s should resample down to ~1600 samples at 16kHz.
        assert abs(len(audio) - 1600) <= 1


# ---------------------------------------------------------------------------
# Choosing which microphone to record from
# ---------------------------------------------------------------------------

DEVICES = [
    {'name': "Will's Earbuds", 'max_input_channels': 1},
    {'name': 'MacBook Pro Speakers', 'max_input_channels': 0},
    {'name': 'RODE Podcaster v2', 'max_input_channels': 1},
    {'name': 'MacBook Pro Microphone', 'max_input_channels': 1},
]


class TestMicrophoneSelection:
    def test_no_preference_uses_system_default_without_rescanning(self):
        recorder = AudioRecorder()
        with patch('vtt.audio.sd._terminate') as mock_terminate:
            assert recorder._resolve_device() is None
        mock_terminate.assert_not_called()

    def test_preferred_mic_matched_by_case_insensitive_substring(self):
        recorder = AudioRecorder(["rode"])
        with patch('vtt.audio.sd.query_devices', return_value=DEVICES):
            assert recorder._resolve_device() == 2

    def test_falls_back_through_preferences_in_order(self):
        recorder = AudioRecorder(["Yeti", "MacBook Pro Microphone", "RODE"])
        with patch('vtt.audio.sd.query_devices', return_value=DEVICES), \
             patch('vtt.audio.sd._terminate'), patch('vtt.audio.sd._initialize'):
            assert recorder._resolve_device() == 3

    def test_output_only_devices_never_chosen(self):
        recorder = AudioRecorder(["MacBook Pro"])
        with patch('vtt.audio.sd.query_devices', return_value=DEVICES):
            assert recorder._resolve_device() == 3   # the mic, not the speakers

    def test_missing_mic_rescans_once_then_uses_system_default(self):
        recorder = AudioRecorder(["Yeti"])
        with patch('vtt.audio.sd.query_devices', return_value=DEVICES), \
             patch('vtt.audio.sd._terminate') as mock_terminate, \
             patch('vtt.audio.sd._initialize') as mock_initialize:
            assert recorder._resolve_device() is None
        mock_terminate.assert_called_once()
        mock_initialize.assert_called_once()

    def test_mic_plugged_in_after_launch_found_after_rescan(self):
        recorder = AudioRecorder(["Yeti"])
        after = DEVICES + [{'name': 'Blue Yeti', 'max_input_channels': 2}]
        with patch('vtt.audio.sd.query_devices', side_effect=[DEVICES, after]), \
             patch('vtt.audio.sd._terminate'), patch('vtt.audio.sd._initialize'):
            assert recorder._resolve_device() == 4

    def test_stream_opened_on_chosen_device(self):
        recorder = AudioRecorder(["rode"])

        def query(device=None, kind=None):
            return {'name': 'RODE Podcaster v2', 'default_samplerate': 96000} if kind else DEVICES

        with patch('vtt.audio.sd.query_devices', side_effect=query), \
             patch('vtt.audio.sd.InputStream', return_value=MagicMock()) as mock_input_stream:
            recorder.start_recording()
        assert mock_input_stream.call_args.kwargs['device'] == 2
        assert mock_input_stream.call_args.kwargs['samplerate'] == 96000

    def test_list_input_devices_excludes_outputs(self):
        with patch('vtt.audio.sd.query_devices', return_value=DEVICES):
            names = AudioRecorder.list_input_devices()
        assert names == ["Will's Earbuds", 'RODE Podcaster v2', 'MacBook Pro Microphone']


# ---------------------------------------------------------------------------
# A microphone that never stops: PortAudio's stop can deadlock with the OS
# audio thread when the device has gone dead. LiteType must not hang with it.
# ---------------------------------------------------------------------------

class HangingStream:
    """Stands in for a stream whose stop() never returns (until released)."""

    def __init__(self):
        self.release = threading.Event()
        self.stop_called = threading.Event()
        self.closed = False

    def stop(self):
        self.stop_called.set()
        self.release.wait()

    def close(self):
        self.closed = True


@pytest.fixture
def hanging_recorder():
    recorder = AudioRecorder()
    recorder.STOP_TIMEOUT = 0.2
    stream = HangingStream()
    recorder._stream = stream
    recorder._recording = True
    yield recorder, stream
    stream.release.set()  # let the abandoned helper thread finish


class TestStopNeverHangs:
    def test_stop_returns_captured_audio_when_stream_hangs(self, hanging_recorder):
        recorder, stream = hanging_recorder
        recorder._audio_buffer.append(np.full((1600, 1), 0.1, dtype=np.float32))

        started = time.monotonic()
        audio = recorder.stop_recording()

        assert time.monotonic() - started < 2
        assert stream.stop_called.is_set()
        assert len(audio) == 1600          # what was said is not lost
        assert recorder.stuck
        assert recorder._stream is None

    def test_start_after_hang_refuses_without_touching_portaudio(self, hanging_recorder):
        recorder, _ = hanging_recorder
        recorder.stop_recording()
        with patch('vtt.audio.sd.InputStream') as mock_input_stream, \
             patch('vtt.audio.sd._terminate') as mock_terminate:
            with pytest.raises(MicrophoneStuck):
                recorder.start_recording()
        mock_input_stream.assert_not_called()
        mock_terminate.assert_not_called()

    def test_hang_closing_a_leftover_stream_on_start_is_reported(self, hanging_recorder):
        recorder, _ = hanging_recorder
        with patch('vtt.audio.sd.InputStream') as mock_input_stream:
            with pytest.raises(MicrophoneStuck):
                recorder.start_recording()
        mock_input_stream.assert_not_called()

    def test_healthy_stop_is_not_marked_stuck(self):
        recorder = AudioRecorder()
        stream = MagicMock()
        recorder._stream = stream
        recorder.stop_recording()
        stream.stop.assert_called_once()
        stream.close.assert_called_once()
        assert not recorder.stuck

    def test_stop_error_is_not_mistaken_for_a_hang(self):
        recorder = AudioRecorder()
        stream = MagicMock()
        stream.stop.side_effect = RuntimeError("PaErrorCode -9988")
        recorder._stream = stream
        recorder.stop_recording()
        assert not recorder.stuck


class TestResetAudioSystem:
    def test_reset_reinitialises_portaudio(self):
        recorder = AudioRecorder()
        with patch('vtt.audio.sd._terminate') as mock_terminate, \
             patch('vtt.audio.sd._initialize') as mock_initialize:
            recorder.reset_audio_system()
        mock_terminate.assert_called_once()
        mock_initialize.assert_called_once()

    def test_reset_skipped_once_stuck(self):
        recorder = AudioRecorder()
        recorder.stuck = True
        with patch('vtt.audio.sd._terminate') as mock_terminate:
            recorder.reset_audio_system()
        mock_terminate.assert_not_called()

    def test_reset_that_hangs_marks_stuck(self):
        recorder = AudioRecorder()
        recorder.STOP_TIMEOUT = 0.2
        release = threading.Event()
        try:
            with patch('vtt.audio.sd._terminate', side_effect=lambda: release.wait()), \
                 patch('vtt.audio.sd._initialize'):
                recorder.reset_audio_system()
            assert recorder.stuck
        finally:
            release.set()
