import copy
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import main  # noqa: E402


def _make_mdst_response(body: bytes = b"fake-jpeg-bytes", status_code: int = 200, content_type: str = "image/jpeg"):
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
    resp.iter_content.return_value = [body]
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    else:
        resp.raise_for_status.return_value = None
    return resp


def _make_json_response(payload: dict, status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


@pytest.fixture
def client(monkeypatch):
    saved_config = copy.deepcopy(main.CONFIG)
    main.CONFIG["mdst"]["base_url"] = "http://192.111.111.80:6688"
    main.CONFIG["ocr_service"] = {
        "enabled": True,
        "url": "http://192.111.111.42:8081",
        "timeout": 55,
        "max_images": 6,
        "early_exit": True,
    }
    yield TestClient(main.app)
    main.CONFIG.clear()
    main.CONFIG.update(saved_config)


def test_ssrf_rejects_wrong_host_port_scheme_and_traversal(client, monkeypatch):
    get_mock = MagicMock()
    post_mock = MagicMock()
    monkeypatch.setattr(main.requests, "get", get_mock)
    monkeypatch.setattr(main.requests, "post", post_mock)

    invalid_urls = [
        "http://127.0.0.1:6688/ccr/20261128-001.jpg",
        "http://evil.example:6688/ccr/20261128-001.jpg",
        "http://192.111.111.80:8080/ccr/20261128-001.jpg",
        "http://192.111.111.80/ccr/20261128-001.jpg",
        "https://192.111.111.80:6688/ccr/20261128-001.jpg",
        "http://192.111.111.80:6688/ccr/../secret.jpg",
        "http://192.111.111.80:6688/ccr/%2e%2e/secret.jpg",
    ]
    for bad_url in invalid_urls:
        res = client.post("/api/tasks/101/ocr-container", json={"image_urls": [bad_url]})
        assert res.status_code == 400, f"Expected 400 for {bad_url}, got {res.status_code}"

    assert get_mock.call_count == 0
    assert post_mock.call_count == 0


def test_ssrf_allows_case_insensitive_host_and_default_port(client, monkeypatch):
    main.CONFIG["mdst"]["base_url"] = "http://MDST.Local"
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: _make_mdst_response())
    monkeypatch.setattr(
        main.requests,
        "post",
        lambda *args, **kwargs: _make_json_response(
            {"container_no": "MSKU1234567", "source_index": 0, "alternatives": []}
        ),
    )

    res = client.post(
        "/api/tasks/101/ocr-container",
        json={"image_urls": ["http://mdst.local:80/ccr/img-001.jpg"]},
    )
    assert res.status_code == 200
    assert res.json()["source_url"] == "http://mdst.local:80/ccr/img-001.jpg"


def test_single_container_priority_ordering_and_source_url_mapping(client, monkeypatch):
    base = "http://192.111.111.80:6688/ccr"
    url1 = f"{base}/scan-001.jpg"
    url2 = f"{base}/scan-002.jpg"
    url3 = f"{base}/scan-003.jpg"

    downloaded_order = []

    def fake_get(url, timeout=5, stream=True):
        downloaded_order.append(url)
        return _make_mdst_response(body=f"bytes-{url}".encode())

    captured_post = {}

    def fake_post(url, files=None, data=None, timeout=None):
        captured_post["url"] = url
        captured_post["files"] = files
        captured_post["data"] = data
        captured_post["timeout"] = timeout
        return _make_json_response(
            {
                "container_no": "MSKU9012345",
                "container_idi": 1,
                "container_type": "Standard",
                "container_num1": "MSKU9012345",
                "container_num2": "",
                "decision": "accept",
                "confidence": 0.97,
                "source_image": "scan-003.jpg",
                "source_index": 0,
                "source_image2": "",
                "source_index2": None,
                "alternatives": [
                    {
                        "container_no": "MSKU9012346",
                        "confidence": 0.62,
                        "source_image": "scan-002.jpg",
                        "source_index": 2,
                    }
                ],
                "elapsed_ms": 420.5,
            }
        )

    monkeypatch.setattr(main.requests, "get", fake_get)
    monkeypatch.setattr(main.requests, "post", fake_post)

    # Include duplicate url1 to confirm deduplication preserves order before active promotion.
    res = client.post(
        "/api/tasks/101/ocr-container",
        json={"image_urls": [url1, url2, url3, url1], "active_image_url": url3},
    )
    assert res.status_code == 200
    body = res.json()

    assert downloaded_order == [url3, url1, url2]
    assert captured_post["url"] == "http://192.111.111.42:8081/ocr/container-images"
    assert captured_post["timeout"] == 55.0
    assert [f[1][0] for f in captured_post["files"]] == ["scan-003.jpg", "scan-001.jpg", "scan-002.jpg"]
    assert captured_post["data"] == [
        ("channels", "left"),
        ("channels", "front"),
        ("channels", "back"),
        ("early_exit", "true"),
        ("time_budget_sec", "45.0"),
    ]
    assert body["source_url"] == url3
    assert body["source_url2"] is None
    assert body["alternatives"][0]["source_url"] == url2


def test_dual_container_six_images_forwarding_and_dual_source_urls(client, monkeypatch):
    base = "http://192.111.111.80:6688/ccr"
    urls = [f"{base}/dual-00{i}.jpg" for i in range(1, 7)]

    captured_post = {}

    def fake_get(url, timeout=5, stream=True):
        return _make_mdst_response(body=b"img")

    def fake_post(url, files=None, data=None, timeout=None):
        captured_post["files"] = files
        captured_post["data"] = data
        return _make_json_response(
            {
                "container_no": "TEMU1234567\\MSKU7654321",
                "container_idi": 2,
                "container_type": "Two Short Containers",
                "container_num1": "TEMU1234567",
                "container_num2": "MSKU7654321",
                "decision": "accept",
                "confidence": 0.94,
                "source_image": "dual-002.jpg",
                "source_index": 1,
                "source_image2": "dual-005.jpg",
                "source_index2": 4,
                "alternatives": [],
                "elapsed_ms": 1150.0,
            }
        )

    monkeypatch.setattr(main.requests, "get", fake_get)
    monkeypatch.setattr(main.requests, "post", fake_post)

    # With >= 5 images, active_image_url must NOT reorder dual-container channels.
    res = client.post(
        "/api/tasks/202/ocr-container",
        json={"image_urls": urls, "active_image_url": urls[2]},
    )
    assert res.status_code == 200
    body = res.json()

    assert [f[1][0] for f in captured_post["files"]] == [f"dual-00{i}.jpg" for i in range(1, 7)]
    assert captured_post["data"][:6] == [
        ("channels", "front"),
        ("channels", "back"),
        ("channels", "left"),
        ("channels", "right"),
        ("channels", "extra1"),
        ("channels", "extra2"),
    ]
    assert body["container_no"] == "TEMU1234567\\MSKU7654321"
    assert body["source_url"] == urls[1]
    assert body["source_url2"] == urls[4]


def test_disabled_ocr_returns_503(client):
    main.CONFIG["ocr_service"]["enabled"] = False
    res = client.post(
        "/api/tasks/101/ocr-container",
        json={"image_urls": ["http://192.111.111.80:6688/ccr/img-001.jpg"]},
    )
    assert res.status_code == 503
    assert "dinonaktifkan" in res.json()["detail"]


def test_offline_ocr_returns_503_without_tripping_circuit_breakers(client, monkeypatch):
    bpm_failures_before = main.bpm_circuit_breaker.failure_count
    idr_failures_before = main.idr_circuit_breaker.failure_count

    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: _make_mdst_response())

    def raise_conn_error(*args, **kwargs):
        raise requests.exceptions.ConnectionError("Connection refused")

    monkeypatch.setattr(main.requests, "post", raise_conn_error)

    res = client.post(
        "/api/tasks/101/ocr-container",
        json={"image_urls": ["http://192.111.111.80:6688/ccr/img-001.jpg"]},
    )
    assert res.status_code == 503
    assert "tidak dapat dijangkau" in res.json()["detail"]
    assert main.bpm_circuit_breaker.state == "closed"
    assert main.idr_circuit_breaker.state == "closed"
    assert main.bpm_circuit_breaker.failure_count == bpm_failures_before
    assert main.idr_circuit_breaker.failure_count == idr_failures_before


def test_timeout_ocr_returns_504_without_tripping_circuit_breakers(client, monkeypatch):
    bpm_failures_before = main.bpm_circuit_breaker.failure_count
    idr_failures_before = main.idr_circuit_breaker.failure_count

    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: _make_mdst_response())

    def raise_timeout(*args, **kwargs):
        raise requests.exceptions.Timeout("Read timed out")

    monkeypatch.setattr(main.requests, "post", raise_timeout)

    res = client.post(
        "/api/tasks/101/ocr-container",
        json={"image_urls": ["http://192.111.111.80:6688/ccr/img-001.jpg"]},
    )
    assert res.status_code == 504
    assert "batas waktu" in res.json()["detail"]
    assert main.bpm_circuit_breaker.state == "closed"
    assert main.idr_circuit_breaker.state == "closed"
    assert main.bpm_circuit_breaker.failure_count == bpm_failures_before
    assert main.idr_circuit_breaker.failure_count == idr_failures_before


def test_partial_and_total_mdst_download_failure(client, monkeypatch):
    base = "http://192.111.111.80:6688/ccr"
    bad_url = f"{base}/missing-001.jpg"
    good_url = f"{base}/valid-002.jpg"

    def fake_get(url, timeout=5, stream=True):
        if url == bad_url:
            raise requests.exceptions.ConnectionError("MDST read failed")
        return _make_mdst_response(body=b"ok")

    monkeypatch.setattr(main.requests, "get", fake_get)
    monkeypatch.setattr(
        main.requests,
        "post",
        lambda *args, **kwargs: _make_json_response(
            {"container_no": "MSKU1111111", "source_index": 0, "alternatives": []}
        ),
    )

    res = client.post("/api/tasks/101/ocr-container", json={"image_urls": [bad_url, good_url]})
    assert res.status_code == 200
    assert res.json()["source_url"] == good_url

    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: _make_mdst_response(status_code=404))
    res_all_fail = client.post("/api/tasks/101/ocr-container", json={"image_urls": [bad_url]})
    assert res_all_fail.status_code == 502


def test_empty_image_urls_falls_back_to_bpm_and_idr_or_404(client, monkeypatch):
    def make_db():
        conn = sqlite3.connect(":memory:", check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE Object (id INTEGER, _id TEXT, model TEXT)")
        conn.execute("CREATE TABLE Link (objId1 INTEGER, objId2 INTEGER, model2 TEXT)")
        conn.execute("INSERT INTO Object VALUES (55, 'TRUCK55', 'truck')")
        conn.execute("INSERT INTO Object VALUES (56, 'PICNO55', 'container')")
        conn.execute("INSERT INTO Link VALUES (55, 56, 'container')")
        conn.commit()
        return conn

    monkeypatch.setattr(main, "get_db_connection", make_db)
    monkeypatch.setattr(main, "fetch_ips_realtime_data", lambda picno: ({"ccr_images": []}, {}))

    res = client.post("/api/tasks/55/ocr-container")
    assert res.status_code == 404
    assert "tidak memiliki foto CCR" in res.json()["detail"]

    fallback_url = "http://192.111.111.80:6688/ccr/PICNO55-001.jpg"
    monkeypatch.setattr(
        main,
        "fetch_ips_realtime_data",
        lambda picno: ({"ccr_images": [fallback_url]}, {}),
    )
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: _make_mdst_response())
    monkeypatch.setattr(
        main.requests,
        "post",
        lambda *args, **kwargs: _make_json_response(
            {"container_no": "MSKU5555555", "source_index": 0, "alternatives": []}
        ),
    )

    res_ok = client.post("/api/tasks/55/ocr-container", json={})
    assert res_ok.status_code == 200
    assert res_ok.json()["source_url"] == fallback_url


def test_health_stays_healthy_when_ocr_offline(client, monkeypatch):
    real_connect = sqlite3.connect

    def make_bpm_conn(*args, **kwargs):
        conn = real_connect(":memory:", check_same_thread=False)
        conn.execute("CREATE TABLE Object (id INTEGER)")
        conn.execute("INSERT INTO Object VALUES (1)")
        conn.commit()
        return conn

    cache_conn = real_connect(":memory:", check_same_thread=False)
    cache_conn.execute("CREATE TABLE container_cache (id INTEGER)")
    cache_conn.commit()

    monkeypatch.setattr(main.sqlite3, "connect", make_bpm_conn)
    monkeypatch.setattr(main.pymssql, "connect", lambda *args, **kwargs: MagicMock())
    monkeypatch.setattr(main, "_get_cache_conn", lambda: cache_conn)

    def offline_ocr_health(url, timeout=1.5):
        raise requests.exceptions.ConnectionError("OCR down")

    monkeypatch.setattr(main.requests, "get", offline_ocr_health)

    res = client.get("/api/health")
    assert res.status_code == 200
    body = res.json()
    assert body["ocr_service"] == "unavailable"
    assert body["overall"] == "healthy"

    main.CONFIG["ocr_service"]["enabled"] = False
    res_disabled = client.get("/api/health")
    assert res_disabled.status_code == 200
    assert res_disabled.json()["ocr_service"] == "disabled"
    assert res_disabled.json()["overall"] == "healthy"
