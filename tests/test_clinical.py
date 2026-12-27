"""Exercise clinical decisions and workbook regeneration on the local mini ontology."""

import wave

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from phenoscribe import clinical
from phenoscribe.batch import BatchResult, FileResult
from phenoscribe.config import Config
from phenoscribe.gui import handlers
from phenoscribe.gui.clinical_routes import launch_options
from phenoscribe.review import Review


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(handlers, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(handlers, "CONFIG_PATH", str(tmp_path / "defaults.yaml"))
    review = Review("001.wav", "001", "[00:00] Hello.\n[00:04] A headache.\n[00:09] A headache.", [])
    matches = [
        {"hpo_id": "HP:0012378", "hpo_term": "Fatigue", "patient_verbatim": "a headache"},
        {"hpo_id": None, "hpo_term": "", "clinical_term": "other", "patient_verbatim": "not found"},
    ]
    folder = tmp_path / "clinical"
    with wave.open(str(tmp_path / "001.wav"), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(32000))
    review.clinical_audio = clinical.copy_audio(folder, tmp_path / "001.wav")
    result = FileResult("001.wav", "001", matches=matches, review=review)
    clinical.archive_batch(BatchResult(None, [result]), Config(), folder)
    api = launch_options()["app_kwargs"]["routes"][0].app
    with TestClient(api, base_url="http://127.0.0.1", headers={"X-PhenoScribe": "review"}) as session:
        yield session


def test_repeated_evidence_and_range_playback(client):
    url = "/cases/" + client.get("/cases").json()[0]["id"]
    case = client.get(url).json()
    assert len(case["findings"][0]["evidence"]) == 2
    assert case["findings"][1]["evidence"] == []
    assert case["stamps"][-1][1] == 9
    response = client.get(url + "/audio", headers={"Range": "bytes=0-3"})
    assert response.status_code == 206 and response.content == b"RIFF"
    assert client.get(url, headers={"Origin": "https://example.com"}).status_code == 403


def test_review_history_and_export(client, tmp_path):
    url = "/cases/" + client.get("/cases").json()[0]["id"]
    assert client.get("/terms?q=cephalgia").json()[0] == ["HP:0002315", "Headache"]
    assert client.post(url + "/export?revision=0").status_code == 409
    edit = {"revision": 0, "index": 0, "action": "correct", "code": "HP:9999999", "note": "=1+2"}
    assert client.post(url, json=edit).status_code == 409
    edit["code"] = "HP:0002315"
    assert client.post(url, json=edit).status_code == 200
    assert client.post(url, json=edit).status_code == 409
    for index, action in [(1, "reject"), (0, "reopen"), (0, "accept"), (0, "correct")]:
        revision = client.get(url).json()["revision"]
        assert client.post(url, json={**edit, "index": index, "action": action, "revision": revision}).is_success
    saved = client.get(url).json()
    assert saved["findings"][0]["hpo_id"] == "HP:0012378"
    assert len(saved["history"]) == 5
    response = client.post(url + "/export?revision=" + str(saved["revision"]))
    book = load_workbook(tmp_path / response.json()["name"])
    assert book.active.max_row == 2
    assert book.active["C2"].value == "HP:0002315"
    assert book["Correction history"]["I2"].data_type == "s"
    assert book["Correction history"].max_row == 6
    assert book["Mentions"].max_row == 3
    book.close()
