from types import SimpleNamespace

import numpy as np
import pytest
import torch

from backend.app.inference.editable_types import split_segment_audio
from runtime.gsv.acoustic import AcousticOutput, AcousticRunner, split_audio_margins


@pytest.mark.parametrize(
    ("speed", "expected_samples"),
    [
        (0.5, 7680),
        (1.0, 3840),
        (2.0, 1920),
    ],
)
def test_split_audio_margins_aligns_with_speed_and_reconstructs_full_audio(speed, expected_samples):
    count = 30
    stride = 640
    total_samples = int(round((count / speed) * stride))
    audio = np.linspace(-0.5, 0.5, total_samples, dtype=np.float32)
    frames = torch.arange(count, dtype=torch.float32).reshape(1, 1, count)

    split = split_audio_margins(audio, frames, margin_frames=6, stride=stride, speed=speed)
    reconstructed = np.concatenate(
        [split["left_margin_audio"], split["core_audio"], split["right_margin_audio"]]
    )

    assert split["left_margin_audio"].size == expected_samples
    assert split["right_margin_audio"].size == expected_samples
    assert len(split["left_margin_frames"][0]) == 6
    assert len(split["right_margin_frames"][0]) == 6
    assert np.allclose(reconstructed, audio)


def test_split_audio_margins_and_segment_audio_never_empty_core_on_fast_short_segment():
    count = 22
    stride = 640
    speed = 2.0
    total_samples = int(round((count / speed) * stride))  # 7040 samples
    audio = np.arange(total_samples, dtype=np.float32)
    frames = torch.arange(count, dtype=torch.float32).reshape(1, 1, count)

    split = split_audio_margins(audio, frames, margin_frames=6, stride=stride, speed=speed)
    legacy_split = split_segment_audio(
        audio=audio,
        encoder_frames=frames,
        requested_margin_frame_count=6,
        generator_stride_samples=stride,
        speed=speed,
    )

    assert split["core_audio"].size >= 3200
    assert split["left_margin_audio"].size == 1920
    assert split["right_margin_audio"].size == 1920
    assert np.allclose(
        np.concatenate([split["left_margin_audio"], split["core_audio"], split["right_margin_audio"]]),
        audio,
    )
    assert legacy_split["core_sample_count"] == split["core_audio"].size
    assert legacy_split["left_margin_sample_count"] == 1920
    assert legacy_split["right_margin_sample_count"] == 1920


def test_split_audio_margins_returns_zero_margin_when_frames_at_or_below_ten():
    audio = np.arange(6400, dtype=np.float32)
    frames = torch.arange(10, dtype=torch.float32).reshape(1, 1, 10)

    split = split_audio_margins(audio, frames, margin_frames=6, stride=640, speed=1.0)

    assert split["left_margin_audio"].size == 0
    assert split["right_margin_audio"].size == 0
    assert split["left_margin_frames"] == []
    assert split["right_margin_frames"] == []
    assert np.allclose(split["core_audio"], audio)


def test_render_boundary_falls_back_to_crossfade_when_margin_frames_missing():
    runner = AcousticRunner(vq_model=object(), hps=SimpleNamespace(data=SimpleNamespace(hop_length=640)))
    request = SimpleNamespace(strategy="latent_overlap_then_equal_power_crossfade", effective_strategy=None)
    left = SimpleNamespace(
        right_margin_audio=np.asarray([0.2, 0.4], dtype=np.float32),
        edit_context={"right_margin_frames": []},
        trace={},
    )
    right = SimpleNamespace(
        left_margin_audio=np.asarray([0.6, 0.8], dtype=np.float32),
        semantic=(1, 2, 3),
        phones=(10, 11),
    )
    config = SimpleNamespace(
        boundary_overlap_frame_count=6,
        boundary_padding_frame_count=4,
        boundary_result_frame_count=6,
        noise_scale=0.35,
        speed=1.0,
    )

    out = runner.render_boundary(
        request=request,
        left=left,
        right=right,
        spec=torch.zeros(1),
        sv_emb=torch.zeros(1),
        config=config,
        device="cpu",
        dtype=torch.float32,
    )

    assert out.boundary_strategy == "crossfade_only"
    assert out.trace["boundary_kind"] == "crossfade_fallback_missing_margin"
    assert out.boundary_audio.size == 2


def test_equal_power_crossfade_and_fallback_prevent_peak_clipping():
    from runtime.gsv.acoustic import _equal_power_crossfade

    left_hi = np.full(16, 0.8, dtype=np.float32)
    right_hi = np.full(16, 0.8, dtype=np.float32)
    mixed = _equal_power_crossfade(left_hi, right_hi)

    assert float(np.max(np.abs(mixed))) <= 1.0 + 1e-6

    runner = AcousticRunner(vq_model=object(), hps=SimpleNamespace(data=SimpleNamespace(hop_length=640)))
    request = SimpleNamespace(strategy="latent_overlap_then_equal_power_crossfade", effective_strategy=None)
    left = SimpleNamespace(
        right_margin_audio=left_hi,
        edit_context={"right_margin_frames": []},
        trace={},
    )
    right = SimpleNamespace(
        left_margin_audio=right_hi,
        semantic=(1, 2, 3),
        phones=(10, 11),
    )
    config = SimpleNamespace(
        boundary_overlap_frame_count=6,
        boundary_padding_frame_count=4,
        boundary_result_frame_count=6,
        noise_scale=0.35,
        speed=1.0,
    )
    out = runner.render_boundary(
        request=request,
        left=left,
        right=right,
        spec=torch.zeros(1),
        sv_emb=torch.zeros(1),
        config=config,
        device="cpu",
        dtype=torch.float32,
    )
    assert out.boundary_strategy == "crossfade_only"
    assert float(np.max(np.abs(out.boundary_audio))) <= 1.0 + 1e-6
