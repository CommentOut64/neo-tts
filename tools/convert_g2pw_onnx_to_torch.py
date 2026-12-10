"""离线转换脚本：将 pretrained_models/g2pw/G2PWModel/g2pW.onnx 转换为纯 PyTorch safetensors 权重。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import onnx
from onnx import numpy_helper
import torch
from safetensors.torch import save_file as save_safetensors

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
GPT_ROOT = REPO_ROOT / "GPT_SoVITS"
if str(GPT_ROOT) not in sys.path:
    sys.path.insert(0, str(GPT_ROOT))

from GPT_SoVITS.text.g2pw.torch_model import G2PWTorchModel


def extract_state_dict_from_onnx(onnx_path: Path) -> dict[str, torch.Tensor]:
    model = onnx.load(str(onnx_path))
    graph = model.graph
    initializers = {item.name: numpy_helper.to_array(item) for item in graph.initializer}

    # 构建 output_name -> 消费该张量的节点列表，用于解析 MatMul 匿名转置权重
    consumers: dict[str, list[onnx.NodeProto]] = {}
    for node in graph.node:
        for inp in node.input:
            consumers.setdefault(inp, []).append(node)

    state_dict: dict[str, torch.Tensor] = {}

    # 1. 直接保留所有具名参数（bert.* 与尾部 5 组头参数）
    direct_prefixes = (
        "bert.",
        "pos_classifier.",
        "classifier.",
        "descriptor_bias.",
        "char_descriptor.",
        "second_order_descriptor.",
    )
    for name, arr in initializers.items():
        if name == "bert.embeddings.position_ids":
            continue
        if name.startswith(direct_prefixes):
            state_dict[name] = torch.from_numpy(np.ascontiguousarray(arr, dtype=np.float32))

    # 2. 解析所有匿名 MatMul 权重（导出 ONNX 时 nn.Linear.weight 被预转置为 [in, out] 匿名 initializer）
    mapped_anonymous = 0
    for node in graph.node:
        if node.op_type != "MatMul" or len(node.input) != 2:
            continue
        weight_name = node.input[1]
        if weight_name not in initializers or weight_name.startswith(direct_prefixes):
            continue
        out_name = node.output[0]
        next_nodes = consumers.get(out_name, [])
        bias_name = None
        for next_node in next_nodes:
            if next_node.op_type == "Add":
                for candidate in next_node.input:
                    if candidate.startswith("bert.") and candidate.endswith(".bias"):
                        bias_name = candidate
                        break
            if bias_name is not None:
                break
        if bias_name is None:
            raise RuntimeError(f"无法为匿名 MatMul 节点 {node.name}（权重 {weight_name}）匹配对应的 BERT bias")
        target_key = bias_name[: -len(".bias")] + ".weight"
        arr = initializers[weight_name]
        # ONNX MatMul 为 x @ W，PyTorch nn.Linear 为 x @ W.T，因此需要转置回 [out, in]
        state_dict[target_key] = torch.from_numpy(np.ascontiguousarray(arr.T, dtype=np.float32))
        mapped_anonymous += 1

    # 3. 与 G2PWTorchModel 做严格 state_dict 键与形状对齐校验
    reference_model = G2PWTorchModel()
    expected = reference_model.state_dict()
    missing = sorted(set(expected) - set(state_dict))
    unexpected = sorted(set(state_dict) - set(expected))
    if missing or unexpected:
        raise RuntimeError(f"权重键对齐失败: missing={missing[:10]}, unexpected={unexpected[:10]}")
    for key, ref_tensor in expected.items():
        if tuple(state_dict[key].shape) != tuple(ref_tensor.shape):
            raise RuntimeError(
                f"权重形状不匹配 {key}: expected={tuple(ref_tensor.shape)}, actual={tuple(state_dict[key].shape)}"
            )
    reference_model.load_state_dict(state_dict, strict=True)
    print(f"[convert_g2pw] 提取完成: 共 {len(state_dict)} 个张量（含 {mapped_anonymous} 个匿名 MatMul 转置权重）")
    return state_dict


def main() -> int:
    parser = argparse.ArgumentParser(description="将 g2pW.onnx 转换为纯 PyTorch safetensors 权重")
    parser.add_argument(
        "--onnx-path",
        type=Path,
        default=REPO_ROOT / "pretrained_models" / "g2pw" / "G2PWModel" / "g2pW.onnx",
        help="源 g2pW.onnx 路径",
    )
    parser.add_argument(
        "--output-path",
        type=Path,
        default=REPO_ROOT / "pretrained_models" / "g2pw" / "G2PWModel" / "g2pW.safetensors",
        help="目标权重输出路径（.safetensors 或 .pt）",
    )
    args = parser.parse_args()

    state_dict = extract_state_dict_from_onnx(args.onnx_path)
    args.output_path.parent.mkdir(parents=True, exist_ok=True)
    if args.output_path.suffix == ".safetensors":
        save_safetensors(state_dict, str(args.output_path))
    else:
        torch.save(state_dict, str(args.output_path))
    print(f"[convert_g2pw] 已保存至 {args.output_path} ({args.output_path.stat().st_size / (1024 * 1024):.2f} MiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
