"""Only identical, complete, checksum-valid session partitions can be reused."""
import json

from bowaka_v2_lab.scanner import scan_matrix as sm
from tests.fixtures.scan_matrix_parity import build_matrix_parity_fixture


def test_matrix_reuse_and_corruption_rebuild(tmp_path, lab_root, monkeypatch):
    fixture = build_matrix_parity_fixture(tmp_path, lab_root)
    calls = []
    original = sm.build_session_partition
    def track(day, *args, **kwargs):
        calls.append(day)
        return original(day, *args, **kwargs)
    monkeypatch.setattr(sm, "build_session_partition", track)
    def rebuild():
        sm.build_scan_matrix(fixture.cfg_path, workers=1, reserve_gib=0.1, max_optuna_workers=1,
                             store_root=fixture.store_root)
    rebuild()
    assert calls == []
    day = fixture.sessions[0]
    part = fixture.store_root / f"session={day}"
    (part / "dyn_f64__last_price.npy").write_bytes(b"corrupt")
    rebuild()
    assert calls == [day]
    calls.clear()
    manifest_path = part / "session_manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.pop("build_input_identity")
    manifest_path.write_text(json.dumps(manifest))
    rebuild()
    assert calls == [day]  # legacy/unidentified inputs are never trusted
    calls.clear()
    import yaml
    cfg = yaml.safe_load(fixture.cfg_path.read_text())
    cfg["session"]["scan_interval_seconds"] = 900
    fixture.cfg_path.write_text(yaml.safe_dump(cfg))
    rebuild()
    assert calls == fixture.sessions  # changed cadence invalidates every partition
