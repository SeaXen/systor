"""Regression tests for storage endpoints, SMART unavailable state, and network buckets."""
import time
import urllib.parse

from systor.config import load_config, save_config
from systor.services import smart_service
from systor.storage import Storage
from systor.web import create_app


def _setup_app(tmp_path, monkeypatch):
    monkeypatch.setenv("SYSTOR_DATA_DIR", str(tmp_path))
    root = tmp_path / "storage_root"
    root.mkdir()
    cfg_file = tmp_path / "config.yaml"
    monkeypatch.setattr("systor.config.CONFIG_PATHS", [cfg_file])

    cfg = load_config()
    cfg["auth"] = {"enabled": False}
    cfg["storage_page"] = {
        "enabled": True,
        "allowed_roots": [str(root)],
        "action_password_hash": "",
        "trash_enabled": True,
        "public_readonly": False,
    }
    save_config(cfg)

    app = create_app(start_worker=False)
    app.config["TESTING"] = True
    return app, root


def test_storage_browse_returns_summary_types_and_mount(tmp_path, monkeypatch):
    app, root = _setup_app(tmp_path, monkeypatch)
    (root / "alpha.txt").write_text("hello", encoding="utf-8")
    (root / "beta.log").write_text("world!!", encoding="utf-8")
    (root / "sub").mkdir()

    client = app.test_client()
    res = client.get(
        "/api/storage/browse?" + urllib.parse.urlencode({"path": str(root)}),
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert res.status_code == 200
    data = res.get_json()
    assert data["ok"] is True
    assert data["summary"]["files"] == 2
    assert data["summary"]["dirs"] == 1
    assert data["summary"]["total_size"] == 12
    assert len(data["types"]) == 2
    assert data["mount"] is not None

    # Root / also returns mount and summary
    res_root = client.get("/api/storage/browse?path=/", environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert res_root.status_code == 200
    root_data = res_root.get_json()
    assert root_data["mount"] is not None
    assert "summary" in root_data
    assert "types" in root_data


def test_storage_analysis_alias_deep_scan_and_checksum_dupes(tmp_path, monkeypatch):
    app, root = _setup_app(tmp_path, monkeypatch)
    sub = root / "nested"
    sub.mkdir()
    (root / "dup1.bin").write_bytes(b"identical-payload-1234")
    (sub / "dup2.bin").write_bytes(b"identical-payload-1234")
    (sub / "same_len_diff.bin").write_bytes(b"different-payload-5678")

    client = app.test_client()
    env = {"REMOTE_ADDR": "127.0.0.1"}

    # /api/storage/analysis alias (quick + deep)
    for ep in ("/api/storage/analysis", "/api/storage/analyze"):
        r = client.get(
            f"{ep}?" + urllib.parse.urlencode({"path": str(root), "mode": "quick", "limit": 10}),
            environ_base=env,
        )
        assert r.status_code == 200
        assert r.get_json()["ok"] is True

    r_deep_sync = client.get(
        "/api/storage/analysis?" + urllib.parse.urlencode({"path": str(root), "mode": "deep", "limit": 10}),
        environ_base=env,
    )
    assert r_deep_sync.status_code == 200
    assert r_deep_sync.get_json()["mode"] == "deep"
    assert r_deep_sync.get_json()["summary"]["files"] == 3

    # Background deep-scan POST + GET
    r_start = client.post(
        "/api/storage/deep-scan",
        json={"path": str(root), "limit": 500},
        environ_base=env,
    )
    assert r_start.status_code == 200
    assert r_start.get_json()["ok"] is True

    state = {}
    for _ in range(30):
        r_poll = client.get("/api/storage/deep-scan", environ_base=env)
        assert r_poll.status_code == 200
        state = r_poll.get_json()["state"]
        if not state.get("running") and state.get("done"):
            break
        time.sleep(0.05)
    assert state.get("done") is True
    assert state["result"]["summary"]["files"] == 3

    # Reject / for deep-scan and outside root
    assert client.post("/api/storage/deep-scan", json={"path": "/"}, environ_base=env).status_code == 400
    assert client.post("/api/storage/deep-scan", json={"path": str(tmp_path.parent)}, environ_base=env).status_code == 403

    # Checksum duplicates finds only the true SHA-256 match
    r_dupes = client.get(
        "/api/storage/checksum-duplicates?" + urllib.parse.urlencode({"path": str(root), "limit": 100}),
        environ_base=env,
    )
    assert r_dupes.status_code == 200
    dupes_data = r_dupes.get_json()
    assert dupes_data["ok"] is True
    assert len(dupes_data["groups"]) == 1
    assert dupes_data["groups"][0]["count"] == 2

    # Reject / and outside root for checksum-duplicates
    assert client.get("/api/storage/checksum-duplicates?path=/", environ_base=env).status_code == 400
    assert client.get(
        "/api/storage/checksum-duplicates?" + urllib.parse.urlencode({"path": str(tmp_path.parent)}),
        environ_base=env,
    ).status_code == 403


def test_storage_settings_rejects_invalid_allowed_roots(tmp_path, monkeypatch):
    app, _root = _setup_app(tmp_path, monkeypatch)
    client = app.test_client()
    r = client.post(
        "/api/storage/settings",
        json={"allowed_roots": ["/nonexistent/systor/path", "/etc"]},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    )
    assert r.status_code == 400
    assert r.get_json()["ok"] is False


def test_smart_sysfs_note_when_smartctl_present_without_devices(monkeypatch):
    monkeypatch.setattr(smart_service.shutil, "which", lambda _name: "/usr/sbin/smartctl")
    monkeypatch.setattr(smart_service, "_probe_with_smartctl", lambda _bin: [])
    smart_service._smart_cache["ts"] = 0.0
    smart_service._smart_cache["drives"] = []

    drives = smart_service.get_drive_health(force_refresh=True)
    for d in drives:
        assert d["passed"] is None
        assert d["smart_available"] is False
        assert "SYS_RAWIO" in d["note"]


def test_network_usage_buckets_consistency(tmp_path):
    store = Storage(db_path=tmp_path / "net.db")
    base_ts = 1795478400
    for i in range(6):
        store.insert_sample({
            "ts": base_ts + i * 3600,
            "cpu": {"percent": 10.0},
            "network": {
                "rx_bytes": 1000 + i * 500,
                "tx_bytes": 2000 + i * 250,
            },
        })
    day_rows = store.network_usage_buckets(granularity="day", limit=10)
    assert len(day_rows) == 1
    assert day_rows[0]["rx_bytes"] == 2500
    assert day_rows[0]["tx_bytes"] == 1250
    assert day_rows[0]["samples"] == 5
