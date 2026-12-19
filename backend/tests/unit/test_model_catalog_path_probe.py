"""Weight-path probing: a moved/deleted external checkpoint must not stay 'supported'."""

import pytest

from backend.app.schemas.model_catalog import ExternalModelImportRequest
from backend.app.services.model_catalog import CatalogError, ModelCatalogService


def test_missing_external_weights_report_missing_and_block_resolve(tmp_path, monkeypatch):
    monkeypatch.setattr(ModelCatalogService, "_static_validate", staticmethod(lambda *_: ()))
    gpt = tmp_path / "model.ckpt"
    sovits = tmp_path / "model.pth"
    gpt.write_bytes(b"gpt")
    sovits.write_bytes(b"sovits")

    service = ModelCatalogService(user_data_root=tmp_path / "user-data")
    service.import_external(
        ExternalModelImportRequest(model_id="ext", gpt_path=str(gpt), sovits_path=str(sovits))
    )
    assert service.get_model("ext").version_status == "supported"

    gpt.unlink()
    tree = service.list_tree()
    assert tree[0].model.version_status == "missing"
    with pytest.raises(CatalogError) as excinfo:
        service.resolve(model_id="ext")
    assert excinfo.value.code == "MODEL_MISSING"
    assert "权重文件不存在" in str(excinfo.value)

    # 文件恢复后状态回到 supported：missing 是读取时计算，不写死。
    gpt.write_bytes(b"gpt")
    assert service.get_model("ext").version_status == "supported"
