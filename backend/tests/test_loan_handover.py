"""借展交接单业务测试。

覆盖从展项导出交接单、库房验收、展项更正作品后的签收失效、
取消单签收失败、已签出借出照原编号归还、收回落到原借出等规则。
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.seed import SEED_ROWS
from app.store import store

client = TestClient(app)


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    """每个测试前使用临时目录重置数据库。"""
    tmpdir = tempfile.mkdtemp()
    db_path = f"{tmpdir}/test_loan.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", db_path)
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(p))
    db.execute("CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
    db.executemany(
        "INSERT OR IGNORE INTO modules VALUES (?,?)",
        [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
    )
    db.commit()
    db.close()
    store.path = p
    store.active.set(None)
    store.__init__()
    yield


def export_handover(exhibition_id: int) -> dict:
    resp = client.post(f"/api/exhibition/{exhibition_id}/loan-handover/export")
    assert resp.status_code == 200
    return resp.json()


def act(handover_id: int, action: str) -> dict:
    return client.post(
        f"/api/loan_handover/{handover_id}/actions", json={"action": action}
    ).json()


# ==================== 1. 从展项导出借展交接单 ====================

def test_export_handover_lists_loan_no_hall_and_sign_authority():
    """H1: 交接单列清借出编号、展馆和签收权限，并固化展项快照。"""
    result = export_handover(1)
    assert result["ok"] is True
    entry = result["entry"]
    assert entry["借出编号"].startswith("LOAN-")
    assert entry["展馆"] == "中国非遗博览馆"
    assert entry["作品名称"] == "青花缠枝莲纹梅瓶"
    assert entry["签收权限"]
    assert entry["status"] == "待验收"
    assert entry["warehouse_accepted"] is False
    assert entry["exhibition_id"] == 1
    assert entry["artifact_id"] == 1
    assert entry["exhibition_version"] == "v1.0"


def test_export_handover_csv_contains_required_columns():
    """H2: 借展交接模块导出的 CSV 含借出编号、展馆、签收权限列。"""
    export_handover(1)
    resp = client.get("/api/loan_handover/export")
    assert resp.status_code == 200
    header = resp.text.splitlines()[0]
    for column in ("借出编号", "展馆", "签收权限", "作品名称"):
        assert column in header


def test_export_handover_requires_existing_exhibition():
    """H3: 不存在的展项不能导出交接单。"""
    resp = client.post("/api/exhibition/999/loan-handover/export")
    assert resp.json()["ok"] is False


def test_generic_create_requires_exhibition_link():
    """H3b: 借展交接单不能脱离展项凭空登记，必须带 exhibition_id。"""
    resp = client.post("/api/loan_handover", json={"values": {"借出编号": "LOAN-X"}})
    assert resp.json()["ok"] is False
    assert "exhibition_id" in resp.json()["message"]


def test_generic_create_builds_snapshot_from_exhibition():
    """H3c: 带 exhibition_id 的登记同样固化展项快照并落库。"""
    resp = client.post("/api/loan_handover", json={"values": {"exhibition_id": 2}})
    data = resp.json()
    assert data["ok"] is True
    entry = data["entry"]
    assert entry["exhibition_id"] == 2
    assert entry["作品名称"] == "苏绣双面猫"
    assert store.find("loan_handover", entry["id"]) is not None


# ==================== 2. 库房验收与签收门槛 ====================

def test_unaccepted_handover_cannot_sign_out():
    """H4: 未在库房登记验收的交接单不能办理实际签收。"""
    entry = export_handover(2)["entry"]
    result = act(entry["id"], "实际签收")
    assert result["ok"] is False
    assert "未在库房登记验收" in result["message"]


def test_warehouse_accept_then_sign_out_succeeds():
    """H5: 库房验收后可按单签收，作品收录登记实际借出。"""
    entry = export_handover(2)["entry"]
    assert act(entry["id"], "库房验收")["ok"] is True
    result = act(entry["id"], "实际签收")
    assert result["ok"] is True
    assert result["entry"]["status"] == "已签出"

    artifact = store.find("artifact", 2)
    assert artifact["active_loan_no"] == entry["借出编号"]
    assert artifact["active_loan_id"] == entry["id"]
    assert artifact["loan_history"][0]["状态"] == "已签出"


def test_cancelled_unaccepted_handover_sign_out_fails():
    """H6: 未验收且已取消的交接单签收失败，不能用于签出原作品。"""
    entry = export_handover(1)["entry"]
    assert act(entry["id"], "取消交接")["ok"] is True
    result = act(entry["id"], "实际签收")
    assert result["ok"] is False
    assert "已取消" in result["message"]


def test_same_artifact_cannot_be_signed_out_twice():
    """H7: 同一件作品在未归还前不能凭第二张单重复签出。"""
    first = export_handover(3)["entry"]
    act(first["id"], "库房验收")
    assert act(first["id"], "实际签收")["ok"] is True

    second = export_handover(3)["entry"]
    act(second["id"], "库房验收")
    result = act(second["id"], "实际签收")
    assert result["ok"] is False
    assert "重复签出" in result["message"]


# ==================== 3. 展项更正作品后的交接单失效 ====================

def test_accepted_handover_blocked_after_exhibition_correction():
    """H8（题面核心）：已验收的梅瓶单在展项换成青花作品后不能签出原作品，须退回等新单。"""
    meiping = export_handover(1)["entry"]
    # 库房已登记收到梅瓶单并验收，司机尚未扫码出门（未签收）
    assert act(meiping["id"], "库房验收")["ok"] is True

    # 策展人把展项1更正为作品4（青花山水大盘，先收录确认）
    assert client.post("/api/artifact/4/actions", json={"action": "收录作品"}).json()["ok"] is True
    correction = client.post(
        "/api/exhibition/1/actions", json={"action": "更正作品", "values": {"artifact_id": 4}}
    )
    assert correction.json()["ok"] is True
    assert store.find("exhibition", 1)["生效版本"] == "v1.1"

    # 库房拿已验收的旧单签梅瓶 -> 失败，提示退回等待新单
    result = act(meiping["id"], "实际签收")
    assert result["ok"] is False
    assert "退回" in result["message"]

    # 新交接单列明青花作品，验收后可正常签收
    new_entry = export_handover(1)["entry"]
    assert new_entry["作品名称"] == "青花山水大盘"
    assert new_entry["exhibition_version"] == "v1.1"
    act(new_entry["id"], "库房验收")
    signed = act(new_entry["id"], "实际签收")
    assert signed["ok"] is True
    assert store.find("artifact", 4)["active_loan_no"] == new_entry["借出编号"]


def test_correction_requires_confirmed_verified_artifact():
    """H9: 更正到未确认/未验证的作品被拒绝。"""
    resp = client.post(
        "/api/exhibition/1/actions", json={"action": "更正作品", "values": {"artifact_id": 5}}
    )
    data = resp.json()
    assert data["ok"] is False
    assert "须先确认作品" in data["message"]


def test_correction_blocked_when_exhibition_not_confirmed():
    """H10: 仅已确认展项可更正作品。"""
    resp = client.post(
        "/api/exhibition/4/actions", json={"action": "更正作品", "values": {"artifact_id": 1}}
    )
    assert resp.json()["ok"] is False


# ==================== 4. 已完成借出凭原文件归还 ====================

def test_completed_loan_returned_by_original_no_despite_correction():
    """H11: 已签出的借出不受展项后续版本影响，照原借出编号归还，收回落到原借出。"""
    entry = export_handover(2)["entry"]
    act(entry["id"], "库房验收")
    assert act(entry["id"], "实际签收")["ok"] is True

    artifact = store.find("artifact", 2)
    assert artifact["active_loan_id"] == entry["id"]

    # 展项后续再更正作品，不影响已完成借出凭原文件核对归还
    client.post(
        "/api/exhibition/2/actions", json={"action": "更正作品", "values": {"artifact_id": 1}}
    )
    result = act(entry["id"], "核对归还")
    assert result["ok"] is True
    assert entry["借出编号"] in result["message"]
    assert result["entry"]["status"] == "已归还"

    artifact = store.find("artifact", 2)
    assert artifact["active_loan_id"] is None
    assert artifact["active_loan_no"] is None
    assert artifact["loan_history"][0]["状态"] == "已归还"


def test_return_requires_signed_out_loan():
    """H12: 未实际签出的交接单不能办理归还。"""
    entry = export_handover(1)["entry"]
    result = act(entry["id"], "核对归还")
    assert result["ok"] is False
    assert "已签出" in result["message"]


def test_signed_out_handover_cannot_be_cancelled():
    """H13: 已办理实际借出的交接单不能取消，只能走归还。"""
    entry = export_handover(3)["entry"]
    act(entry["id"], "库房验收")
    act(entry["id"], "实际签收")
    result = act(entry["id"], "取消交接")
    assert result["ok"] is False
