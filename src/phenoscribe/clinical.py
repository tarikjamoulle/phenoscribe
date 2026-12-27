"""Local, immutable interview snapshots and append-only coding decisions."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from phenoscribe.findings import row_key
from phenoscribe.hpo_index import check_obo_version, fold_name, parse_obo
from phenoscribe.naming import interview_details
from phenoscribe.output import ResultsWorkbook, _append, _style_header_row, dedup_by_code
from phenoscribe.review import clean_text
from phenoscribe.timeline import Transcript, add_timeline, mention_rows


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def copy_audio(folder, source):
    """Retain a seekable mono WAV only when requested. Reuse identical uploads."""
    import av

    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    with Path(source).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    target = folder / (digest.hexdigest() + ".wav")
    if not target.exists():
        with TemporaryDirectory(dir=folder) as temp:
            path = Path(temp) / "audio.wav"
            with av.open(str(source)) as src, av.open(str(path), "w") as dst:
                track = dst.add_stream("pcm_s16le", rate=16000)
                track.layout = "mono"
                for frame in src.decode(audio=0):
                    dst.mux(track.encode(frame))
                dst.mux(track.encode(None))
            os.replace(path, target)
    return target.name


@contextmanager
def database(folder):
    folder.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(folder / "reviews.sqlite3", timeout=15)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS cases
                   (id TEXT PRIMARY KEY, patient TEXT, created TEXT, snapshot TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS events
                   (id INTEGER PRIMARY KEY, case_id TEXT, finding INTEGER, action TEXT,
                    code TEXT, term TEXT, note TEXT, created TEXT)""")
        db.execute("CREATE INDEX IF NOT EXISTS case_events ON events(case_id, id)")
        yield db


def archive_batch(batch, config, folder):
    with database(folder) as db:
        for result in batch.files:
            review = result.review
            if result.error or not review or not result.matches:
                continue
            text, _ = clean_text(review)
            transcript = Transcript(text)
            findings = dedup_by_code(result.matches, "detailed")
            for finding in findings:
                quotes = []
                for item in result.matches:
                    if row_key(item) == row_key(finding):
                        quotes.extend(item.get("mentions") or [item.get("patient_verbatim")])
                finding["mentions"] = list(dict.fromkeys(q for q in quotes if q))
                finding["evidence"] = sorted({
                    span for quote in finding["mentions"] for span in transcript.locate_all(quote)
                })
            snapshot = {
                "text": text, "audio": review.clinical_audio, "findings": findings,
                "release": config.hpo.release, "stamps": transcript.stamps,
                "interview": interview_details(review.source, config.patient.id_prefix),
                "privacy": {"language": review.language, "models": review.models},
            }
            db.execute("INSERT INTO cases VALUES(?,?,?,?)",
                       (uuid4().hex, result.patient_id, now(), json.dumps(snapshot)))


def cases(folder):
    with database(folder) as db:
        return [{"id": key, "patient": patient, "created": created}
                for key, patient, created in db.execute("SELECT id,patient,created FROM cases ORDER BY rowid DESC")]


def read_case(db, key):
    row = db.execute("SELECT patient,snapshot FROM cases WHERE id=?", (key,)).fetchone()
    if not row:
        raise ValueError("This interview is unavailable.")
    data = json.loads(row[1])
    events = db.execute("SELECT id,finding,action,code,term,note,created FROM events WHERE case_id=? ORDER BY id",
                        (key,))
    names = [col[0] for col in events.description]
    history = [dict(zip(names, entry, strict=True)) for entry in events]
    data.update(patient=row[0], id=key, history=history, revision=history[-1]["id"] if history else 0)
    for event in history:
        data["findings"][event["finding"]]["decision"] = event
    return data


@lru_cache(maxsize=2)
def vocabulary(path, release):
    check_obo_version(path, release)
    return {t["id"]: (t["name"], fold_name(" ".join([t["name"], *(s["text"] for s in t["synonyms"])])))
            for t in parse_obo(path)}


def lookup(config, query):
    terms = vocabulary(config.paths.hpo_obo, config.hpo.release)
    query = query.strip()
    if len(query) < 2:
        return []
    needle = fold_name(query)
    matches = [(code, name) for code, (name, aliases) in terms.items()
               if query.upper() in code or needle in aliases]
    matches.sort(key=lambda pair: (pair[0] != query.upper(), fold_name(pair[1]) != needle,
                                    not fold_name(pair[1]).startswith(needle), len(pair[1])))
    return matches[:15]


def decide(folder, config, key, revision, index, action, code="", note=""):
    with database(folder) as db:
        db.execute("BEGIN IMMEDIATE")
        data = read_case(db, key)
        if revision != data["revision"]:
            raise ValueError("This review changed in another window. Reload before saving.")
        if not 0 <= index < len(data["findings"]) or action not in {"accept", "correct", "reject", "reopen"}:
            raise ValueError("Invalid finding or decision.")
        original = data["findings"][index]
        term = ""
        if action in {"accept", "correct"}:
            if action == "accept":
                code = original.get("hpo_id") or ""
            terms = vocabulary(config.paths.hpo_obo, data["release"])
            if code not in terms:
                raise ValueError("Choose an active HPO term from the list.")
            term = terms[code][0]
        else:
            code = ""
        db.execute("INSERT INTO events(case_id,finding,action,code,term,note,created) VALUES(?,?,?,?,?,?,?)",
                   (key, index, action, code, term, note.strip(), now()))
        return read_case(db, key)


def export_case(data, config, output):
    check_obo_version(config.paths.hpo_obo, data["release"])
    reviewed = []
    for original in data["findings"]:
        decision = original.get("decision", {})
        if decision.get("action") in {None, "reopen"}:
            raise ValueError("Decide every finding before exporting.")
        if decision["action"] != "reject":
            finding = dict(original, hpo_id=decision["code"], hpo_term=decision["term"], needs_review=False)
            if decision["action"] == "correct":
                finding["confidence"] = None
            reviewed.append(finding)
    mentions = mention_rows(reviewed, data["text"])
    add_timeline(reviewed, mentions)
    path = output / f"reviewed_{data['id'][:12]}_r{data['revision']}.xlsx"
    with TemporaryDirectory(dir=output) as temp:
        book = ResultsWorkbook(Path(temp) / path.name, "detailed", config.output.propagate_ancestors,
                               config.paths.hpo_obo)
        book.add_patient(data["patient"], reviewed, mentions, data["interview"], data["release"], data["privacy"])
        headers = ["Patient", "Finding", "Original quote", "Original code", "Original term",
                   "Decision", "Reviewed code", "Reviewed term", "Note", "UTC"]
        sheet = book._sheet("Correction history", headers)
        _style_header_row(sheet, len(headers))
        for event in data["history"]:
            item = data["findings"][event["finding"]]
            _append(sheet, [data["patient"], event["finding"] + 1, item.get("patient_verbatim"),
                            item.get("hpo_id"), item.get("hpo_term"), event["action"], event["code"],
                            event["term"], event["note"], event["created"]])
        sheet.freeze_panes = "A2"
        for col in "ABCDEFGHIJ":
            sheet.column_dimensions[col].width = 38 if col in "CEHI" else 22
        book.save()
        os.replace(book.path, path)
    return path
