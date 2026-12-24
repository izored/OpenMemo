"""Speech-to-text has to decode a real file from its path.

faster-whisper 1.2.1 opens files with an argument PyAV 19 removed, so an
unpinned `av` made every transcription die with a TypeError before the model
heard anything. Nothing caught it: the other tests stub transcribe_audio().

This one runs the app's transcribe_audio() on a real mp4, through the installed
WhisperModel.transcribe(), PyAV decode and voice filter. Only the neural network
is faked, so it needs no model download.
"""
import asyncio
from types import SimpleNamespace

import numpy as np
import pytest

from backend.core import transcribe

pytest.importorskip("faster_whisper")

CLIP_SECONDS = 3
RATE = 44100


def _write_mp4(path) -> None:
    """A stereo AAC tone in an mp4: resampled and downmixed like a real clip."""
    import av

    t = np.arange(RATE * CLIP_SECONDS) / RATE
    tone = (0.5 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    with av.open(str(path), mode="w") as out:
        stream = out.add_stream("aac", rate=RATE)
        frame = av.AudioFrame.from_ndarray(np.stack([tone, tone]), format="fltp", layout="stereo")
        frame.sample_rate = RATE
        frame.pts = 0
        out.mux(stream.encode(frame))
        out.mux(stream.encode(None))


class _Vocabulary:
    """Just enough tokenizer for transcribe() to build its options."""

    def token_to_id(self, token):
        return 1

    def encode(self, text, add_special_tokens=False):
        return SimpleNamespace(ids=[0])


def _model_without_weights():
    from faster_whisper import WhisperModel
    from faster_whisper.feature_extractor import FeatureExtractor
    from faster_whisper.utils import get_logger

    class Model(WhisperModel):
        def __init__(self):
            self.logger = get_logger()
            self.model = SimpleNamespace(is_multilingual=False)
            self.hf_tokenizer = _Vocabulary()
            self.feature_extractor = FeatureExtractor()
            self.frames_heard = []

        def generate_segments(self, features, *args, **kwargs):
            frames = features.shape[-1]
            self.frames_heard.append(frames)
            # The voice filter strips a pure tone, so the first pass hears next
            # to nothing and the app's ungated second pass hears the whole clip.
            if frames >= CLIP_SECONDS * 100:
                yield SimpleNamespace(start=0.0, end=float(CLIP_SECONDS), text=" heard it ")

    return Model()


def test_transcribe_audio_decodes_a_real_mp4_from_its_path(tmp_path, monkeypatch):
    clip = tmp_path / "clip.mp4"
    _write_mp4(clip)
    model = _model_without_weights()
    monkeypatch.setattr(transcribe, "_get_model", lambda: model)

    result = asyncio.run(transcribe.transcribe_audio(str(clip)))

    assert result == {"text": "[00:00] heard it", "language": "en"}
    # 100 feature frames per second: the whole clip arrived, at the right rate.
    assert model.frames_heard[-1] == pytest.approx(CLIP_SECONDS * 100, abs=15)
