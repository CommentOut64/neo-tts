import torch

from GPT_SoVITS.module.models import SynthesizerTrn, TextEncoder


class _FakeQuantizer:
    def decode(self, codes: torch.Tensor) -> torch.Tensor:
        batch_size, _, semantic_length = codes.shape
        return torch.ones((batch_size, 768, semantic_length), dtype=torch.float32)


class _RecordingEncoder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(
        self,
        quantized: torch.Tensor,
        y_lengths: torch.Tensor,
        text: torch.Tensor,
        text_lengths: torch.Tensor,
        ge,
        speed: float = 1,
        test=None,
        result_length: int | None = None,
        overlap_frames: torch.Tensor | None = None,
        padding_length: int | None = None,
        window_mode: str = "suffix",
    ):
        del text, text_lengths, ge, speed, test
        effective_length = int(result_length) if result_length is not None else int(quantized.shape[-1])
        self.calls.append(
            {
                "quantized_shape": list(quantized.shape),
                "y_lengths": y_lengths.detach().cpu().tolist(),
                "result_length": result_length,
                "padding_length": padding_length,
                "window_mode": window_mode,
                "overlap_shape": None if overlap_frames is None else list(overlap_frames.shape),
            }
        )
        latent = torch.zeros((quantized.shape[0], 2, effective_length), dtype=torch.float32)
        y_mask = torch.ones((quantized.shape[0], 1, effective_length), dtype=torch.float32)
        return latent, torch.zeros_like(latent), torch.zeros_like(latent), y_mask, latent.clone(), y_mask.clone()


def _build_streaming_model(*, semantic_frame_rate: str = "25hz") -> tuple[SynthesizerTrn, _RecordingEncoder]:
    model = SynthesizerTrn.__new__(SynthesizerTrn)
    torch.nn.Module.__init__(model)
    model.version = "v2"
    model.is_v2pro = False
    model.semantic_frame_rate = semantic_frame_rate
    model.quantizer = _FakeQuantizer()
    encoder = _RecordingEncoder()
    model.enc_p = encoder
    model.flow = lambda z_p, y_mask, g=None, reverse=False: z_p
    model.dec = lambda z, g=None: z[:, :1, :]
    return model, encoder


def _build_real_text_encoder_with_frame_indices() -> TextEncoder:
    encoder = TextEncoder.__new__(TextEncoder)
    torch.nn.Module.__init__(encoder)
    encoder.out_channels = 1
    encoder.version = "v2"
    encoder.ssl_proj = lambda x: x
    encoder.encoder_ssl = lambda x, x_mask: x
    encoder.text_embedding = lambda text: torch.zeros(text.shape[0], text.shape[1], 1, dtype=torch.float32)
    encoder.encoder_text = lambda text, text_mask: text
    encoder.mrte = lambda y, y_mask, text, text_mask, ge: y
    encoder.encoder2 = lambda y, y_mask: y
    encoder.proj = lambda y: torch.cat([y, torch.zeros_like(y)], dim=1)
    return encoder


def test_decode_streaming_keeps_requested_boundary_window_lengths_for_25hz():
    model, encoder = _build_streaming_model(semantic_frame_rate="25hz")

    model.decode_streaming(
        codes=torch.ones((1, 1, 8), dtype=torch.long),
        text=torch.ones((1, 5), dtype=torch.long),
        refer=None,
        result_length=6,
        overlap_frames=torch.zeros((1, 1, 6), dtype=torch.float32),
        padding_length=4,
    )

    assert encoder.calls[0]["quantized_shape"] == [1, 768, 16]
    assert encoder.calls[0]["y_lengths"] == [16]
    assert encoder.calls[0]["result_length"] == 6
    assert encoder.calls[0]["padding_length"] == 4
    assert encoder.calls[0]["window_mode"] == "suffix"


def test_decode_boundary_prefix_returns_requested_window_length_for_25hz():
    model, encoder = _build_streaming_model(semantic_frame_rate="25hz")

    boundary_audio, boundary_frame_count, trace = model.decode_boundary_prefix(
        codes=torch.ones((1, 1, 8), dtype=torch.long),
        text=torch.ones((1, 5), dtype=torch.long),
        refer=None,
        left_overlap_frames=torch.zeros((1, 1, 6), dtype=torch.float32),
        boundary_overlap_frame_count=6,
        boundary_padding_frame_count=4,
        boundary_result_frame_count=6,
    )

    assert boundary_audio.shape[-1] == 6
    assert boundary_frame_count == 6
    assert trace["requested_result_frame_count"] == 6
    assert trace["window_mode"] == "prefix"
    assert encoder.calls[0]["window_mode"] == "prefix"


def test_real_text_encoder_prefix_vs_suffix_window_selection():
    enc = _build_real_text_encoder_with_frame_indices()
    y = torch.arange(100, dtype=torch.float32).reshape(1, 1, 100)
    y_lengths = torch.tensor([100], dtype=torch.long)
    text = torch.ones((1, 5), dtype=torch.long)
    text_lengths = torch.tensor([5], dtype=torch.long)

    _, _, _, _, y_prefix, _ = enc(
        y,
        y_lengths,
        text,
        text_lengths,
        ge=None,
        result_length=6,
        padding_length=4,
        window_mode="prefix",
    )
    _, _, _, _, y_suffix, _ = enc(
        y,
        y_lengths,
        text,
        text_lengths,
        ge=None,
        result_length=6,
        padding_length=4,
        window_mode="suffix",
    )

    assert y_prefix.reshape(-1).tolist() == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
    assert y_suffix.reshape(-1).tolist() == [90.0, 91.0, 92.0, 93.0, 94.0, 95.0]


def test_real_text_encoder_decode_boundary_prefix_slices_right_prefix_and_caps_overlap():
    enc = _build_real_text_encoder_with_frame_indices()
    model = SynthesizerTrn.__new__(SynthesizerTrn)
    torch.nn.Module.__init__(model)
    model.version = "v2"
    model.is_v2pro = False
    model.semantic_frame_rate = "25hz"

    class _IndexedQuantizer:
        def decode(self, codes: torch.Tensor) -> torch.Tensor:
            # 50 semantic tokens -> 100 frames after 2x interpolation
            return torch.arange(codes.shape[-1], dtype=torch.float32).reshape(1, 1, -1)

    model.quantizer = _IndexedQuantizer()
    model.enc_p = enc
    model.flow = lambda z_p, y_mask, g=None, reverse=False: z_p
    model.dec = lambda z, g=None: z

    # 8 frames of left overlap provided, but boundary_overlap_frame_count=6
    left_overlap = torch.full((1, 1, 8), 1000.0, dtype=torch.float32)
    boundary_audio, boundary_frame_count, trace = model.decode_boundary_prefix(
        codes=torch.ones((1, 1, 50), dtype=torch.long),
        text=torch.ones((1, 5), dtype=torch.long),
        refer=None,
        left_overlap_frames=left_overlap,
        boundary_overlap_frame_count=6,
        boundary_padding_frame_count=4,
        boundary_result_frame_count=6,
        noise_scale=0.0,
    )

    assert boundary_frame_count == 6
    assert boundary_audio.shape[-1] == 6
    assert trace["actual_overlap_frame_count"] == 6
    # Verify short right segment (< overlap_len) also succeeds without shape error
    short_audio, _, _ = model.decode_boundary_prefix(
        codes=torch.ones((1, 1, 2), dtype=torch.long),
        text=torch.ones((1, 5), dtype=torch.long),
        refer=None,
        left_overlap_frames=left_overlap,
        boundary_overlap_frame_count=6,
        boundary_padding_frame_count=4,
        boundary_result_frame_count=6,
        noise_scale=0.0,
    )
    assert short_audio.shape[-1] == 4
