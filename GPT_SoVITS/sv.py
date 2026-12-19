import sys
import os
import torch

now_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(f"{now_dir}/eres2net")
sv_path = os.environ.get("SV_MODEL_PATH", "pretrained_models/sv/pretrained_eres2netv2w24s4ep4.ckpt")
from ERes2NetV2 import ERes2NetV2
import kaldi as Kaldi


class SV:
    def __init__(self, device, is_half, model_path=None):
        pretrained_state = torch.load(model_path or sv_path, map_location="cpu", weights_only=False)
        embedding_model = ERes2NetV2(baseWidth=24, scale=4, expansion=4)
        embedding_model.load_state_dict(pretrained_state)
        embedding_model.eval()
        self.embedding_model = embedding_model
        if is_half == False:
            self.embedding_model = self.embedding_model.to(device)
        else:
            self.embedding_model = self.embedding_model.half().to(device)
        self.is_half = is_half

    def compute_embedding3(self, wav):
        with torch.no_grad():
            # S4-B1.2: 固定 Kaldi.fbank 在 FP32 计算，规避半精度下 EPSILON 次正规数归零与特征退化
            wav_fp32 = wav.float()
            target_param = next(self.embedding_model.parameters())
            feat = torch.stack(
                [Kaldi.fbank(wav0.unsqueeze(0), num_mel_bins=80, sample_frequency=16000, dither=0) for wav0 in wav_fp32]
            ).to(device=target_param.device, dtype=target_param.dtype)
            sv_emb = self.embedding_model.forward3(feat)
        return sv_emb
