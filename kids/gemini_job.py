"""Gemini-Weg für die Kids-Shorts (Rolf 13.12.2026): ist das fal.ai-Guthaben aufgebraucht, entstehen Bilder und Videos
NICHT mehr über fal.ai/API, sondern in Rolfs normalem Gemini-Konto (gemini.google.com, Nano Banana + Video) – gesteuert
über Chrome auf Rolfs PC durch eine eigene geplante Aufgabe („Giggle Meadow Gemini (PC)“).

Ablauf:
  1. Cloud-Lauf (Sonntag): Story + Musik wie immer, dann `create()` → Drive-Ordner
     „Giggle Meadow Shorts/_gemini_auftrag/<Datum>/“ mit auftrag.json (Schritte + Prompts), story.json, music.mp3 und
     für JEDE Zieldatei einem PLATZHALTER (11 Bytes). Der Platzhalter ist wichtig: Die Pipeline darf in Drive nur
     Dateien lesen, die sie selbst angelegt hat (Scope drive.file). Der PC überschreibt die Platzhalter auf G: an Ort
     und Stelle (gleiche Datei-ID, getestet 13.12.2026) → die Pipeline sieht danach den echten Inhalt.
  2. PC-Aufgabe: liest G:\\Meine Ablage\\Giggle Meadow Shorts\\_gemini_auftrag\\<Datum>\\auftrag.json, erzeugt in Chrome
     Schritt für Schritt Bilder (Nano Banana) und Videos (Gemini „Video erstellen“, 9:16), lädt sie herunter (Chrome
     legt sie auf den Desktop) und schreibt sie in die Platzhalter. pc_status.txt wird ebenfalls überschrieben.
  3. Cloud: `wait()` fragt die Größen ab und lädt fertige Dateien; danach Schnitt, Prüfung, Upload wie sonst.
     Startet der PC erst später, setzt ein späterer Cloud-Lauf mit `run_kids_short.py --resume-gemini` fort.
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config
from . import drive as kdrive
from . import story as story_mod

BERLIN = ZoneInfo("Europe/Berlin")
JOB_FOLDER = "_gemini_auftrag"
PLACEHOLDER = b"PLATZHALTER"
READY_MIN_BYTES = 20_000          # alles darüber ist eine echte Datei (Bilder ~1 MB, Videos ~3 MB)
STATE_FILES = ["story.json", "music.mp3"]
VIDEO_SEC = 10                    # Gemini liefert 10-s-Clips (gemessen 13.12.2026: 720×1280, 24 fps, mit Ton)
CLIP1_KEEP_SEC = 7.9              # von Clip 1 werden 7,9 s genutzt, Clip 2 füllt bis 15 s (Schnitt in render.assemble)


def _svc():
    from pipeline import drive as base
    return base, base.service()


# ------------------------------------------------------------------------------------------------ Prompts
def _kf2_prompt(st: dict) -> str:
    """Startbild für Clip 2 = Schlussbild von Szene 1 (keyframe_prompt(…, 1) wäre das Ende von Szene 2)."""
    shot = st["shots"][0]
    return (f"{story_mod._cast(st)} Place: {st['setting']}. Exact moment: {story_mod._clean_action(shot['ends_with'])} "
            f"All characters fully visible, centered, camera at child eye level, props clearly visible. "
            f"{config.KEYFRAME_STYLE}")


def _video_prompt(st: dict, idx: int) -> str:
    shot = st["shots"][idx]
    rest = ("Then the characters hold the happy final pose calmly until the end." if idx == 1 else
            "Then the characters stay calm in that position until the end.")
    return (f"Animate this image. Pixar-style 3D animation for toddlers, ONE continuous shot, static camera, no cuts, "
            f"no zoom. {story_mod._cast(st)} {story_mod._clean_action(shot['action'])} The whole action is finished "
            f"within the first 7 seconds. {rest} Ending: {story_mod._clean_action(shot['ends_with'])} "
            f"Audio: {shot.get('sounds', '')} Only soft cute animal sounds and gentle cartoon sound effects matching "
            f"the visible actions – absolutely no speech, no words, no babbling, no singing, no music. Each character "
            f"keeps exactly the same look, correct anatomy for its species, never hands or fingers, objects stay "
            f"solid and do not appear, disappear or duplicate. Slow, calm, clearly readable motion. Vertical 9:16, "
            f"no text on screen.")


def steps_for(st: dict, images: bool) -> list[dict]:
    """Arbeitsschritte für den PC in fester Reihenfolge. images=False → Bilder kommen schon aus der Cloud."""
    out: list[dict] = []
    if images:
        out += [
            {"file": "character_sheet.png", "kind": "image", "refs": [],
             "prompt": story_mod.character_sheet_prompt(st) + " Square format 1:1."},
            {"file": "keyframe_1.png", "kind": "image", "refs": ["character_sheet.png"],
             "prompt": "Use the attached image only as the character reference (same character, same look). "
                       + story_mod.keyframe_prompt(st, 0) + " Portrait format 9:16."},
            {"file": "keyframe_2.png", "kind": "image", "refs": ["character_sheet.png", "keyframe_1.png"],
             "prompt": "Use the attached images as reference: same characters, same place, same look. "
                       + _kf2_prompt(st) + " Portrait format 9:16."},
            {"file": "thumbnail_art.png", "kind": "image", "refs": ["character_sheet.png", "keyframe_1.png"],
             "prompt": "Use the attached images as character reference. " + story_mod.thumbnail_prompt(st)
                       + " Portrait format 9:16."},
        ]
    else:   # Bilder 1 + Figurenblatt kamen schon aus der Cloud – Startbild 2 macht der PC
        out.append({"file": "keyframe_2.png", "kind": "image", "refs": ["character_sheet.png", "keyframe_1.png"],
                    "prompt": "Use the attached images as reference: same characters, same place, same look. "
                              + _kf2_prompt(st) + " Portrait format 9:16."})
    out += [
        {"file": "clip_1.mp4", "kind": "video", "start": "keyframe_1.png", "aspect": "9:16",
         "prompt": _video_prompt(st, 0)},
        {"file": "clip_2.mp4", "kind": "video", "start": "keyframe_2.png", "aspect": "9:16",
         "prompt": _video_prompt(st, 1)},
    ]
    return out


# ------------------------------------------------------------------------------------------------ Drive
def _folder(base, svc, date: str, create: bool) -> str | None:
    root = base.ensure_folder(svc, kdrive.ROOT_FOLDER)
    jobs = base.ensure_folder(svc, JOB_FOLDER, root)
    return base.ensure_folder(svc, date, jobs) if create else base._find_folder(svc, date, jobs)


def _placeholder(base, svc, name: str, parent: str) -> str:
    from googleapiclient.http import MediaInMemoryUpload
    fid = base.find_file(svc, name, parent)
    media = MediaInMemoryUpload(PLACEHOLDER, mimetype="application/octet-stream", resumable=False)
    if fid:
        svc.files().update(fileId=fid, media_body=media).execute()
        return fid
    return svc.files().create(body={"name": name, "parents": [parent]}, media_body=media,
                              fields="id").execute()["id"]


def _upload_real(base, svc, f: Path, parent: str) -> str:
    """Echte Datei anlegen (bzw. Inhalt ersetzen) und ID liefern."""
    from googleapiclient.http import MediaFileUpload
    fid = base.find_file(svc, f.name, parent)
    media = MediaFileUpload(str(f), resumable=True)
    if fid:
        svc.files().update(fileId=fid, media_body=media).execute()
        return fid
    return svc.files().create(body={"name": f.name, "parents": [parent]}, media_body=media,
                              fields="id").execute()["id"]


def create(out: Path, st: dict, date: str, images: bool, publish_local: str | None, log=print) -> dict:
    """Legt den Auftrag an. Bereits vorhandene echte Bilder in `out` (images=False) werden mit hochgeladen."""
    base, svc = _svc()
    folder = _folder(base, svc, date, create=True)
    steps = steps_for(st, images)
    ids: dict[str, str] = {}
    for name in STATE_FILES:
        f = out / name
        if f.exists():
            ids[name] = _upload_real(base, svc, f, folder)
    if not images:   # Bilder kamen aus der Cloud – als echte Dateien ablegen, der PC braucht die Startbilder
        for name in ("character_sheet.png", "keyframe_1.png", "keyframe_2.png", "thumbnail_art.png"):
            if (out / name).exists():
                ids[name] = _upload_real(base, svc, out / name, folder)
    for s in steps:
        ids[s["file"]] = _placeholder(base, svc, s["file"], folder)
    ids["pc_status.txt"] = _placeholder(base, svc, "pc_status.txt", folder)
    job = {"date": date, "created": datetime.now(BERLIN).isoformat(timespec="seconds"), "status": "wartet_auf_pc",
           "images_by_pc": images, "publish_local": publish_local, "folder_id": folder,
           "drive_path": f"{kdrive.ROOT_FOLDER}/{JOB_FOLDER}/{date}",
           "pc_path": f"G:\\Meine Ablage\\{kdrive.ROOT_FOLDER}\\{JOB_FOLDER}\\{date}",
           "video_sec": VIDEO_SEC, "steps": steps, "ids": ids,
           "hinweis": "Platzhalter (11 Bytes) an Ort und Stelle überschreiben, NICHT löschen/neu anlegen – sonst "
                      "sieht die Pipeline die Datei nicht (Drive-Scope drive.file)."}
    base.write_text(svc, "auftrag.json", json.dumps(job, indent=2, ensure_ascii=False), folder)
    (out / "gemini_job.json").write_text(json.dumps(job, indent=2, ensure_ascii=False))
    log(f"Gemini-Auftrag angelegt: Drive „{job['drive_path']}“ ({len(steps)} Schritte für den PC)")
    return job


def load(date: str) -> dict | None:
    base, svc = _svc()
    folder = _folder(base, svc, date, create=False)
    if not folder:
        return None
    fid = base.find_file(svc, "auftrag.json", folder)
    return json.loads(base.read_text(svc, fid)) if fid else None


def busy(job: dict, hours: float = 2.0) -> bool:
    """Wird der Auftrag gerade von einem anderen Lauf fertiggestellt (Status „in_arbeit“, jünger als `hours`)?"""
    if job.get("status") != "in_arbeit":
        return False
    try:
        t = datetime.fromisoformat(job.get("status_time", ""))
    except ValueError:
        return True
    return (datetime.now(BERLIN) - t).total_seconds() < hours * 3600


def set_status(job: dict, status: str) -> None:
    base, svc = _svc()
    job["status"] = status
    job["status_time"] = datetime.now(BERLIN).isoformat(timespec="seconds")
    base.write_text(svc, "auftrag.json", json.dumps(job, indent=2, ensure_ascii=False), job["folder_id"])


def _sizes(svc, ids: dict) -> dict[str, int]:
    out = {}
    for name, fid in ids.items():
        try:
            out[name] = int(svc.files().get(fileId=fid, fields="size").execute().get("size", 0))
        except Exception:  # noqa: BLE001
            out[name] = 0
    return out


def pc_status(job: dict) -> str:
    base, svc = _svc()
    fid = job["ids"].get("pc_status.txt")
    try:
        txt = base.read_text(svc, fid) if fid else ""
    except Exception:  # noqa: BLE001
        return ""
    return "" if txt.strip() == PLACEHOLDER.decode() else txt.strip()


def ready(job: dict) -> tuple[bool, dict[str, int]]:
    base, svc = _svc()
    need = {s["file"]: job["ids"][s["file"]] for s in job["steps"]}
    sz = _sizes(svc, need)
    return all(v >= READY_MIN_BYTES for v in sz.values()), sz


def fetch(job: dict, out: Path, log=print) -> None:
    """Lädt Zustand + alle fertigen Dateien nach `out`."""
    base, svc = _svc()
    out.mkdir(parents=True, exist_ok=True)
    for name, fid in job["ids"].items():
        if name in ("pc_status.txt",):
            continue
        base.download(svc, fid, out / name)
    log(f"Gemini-Dateien geladen nach {out}")


def wait(job: dict, minutes: float, log=print, poll_s: int = 120) -> bool:
    """Wartet bis alle Zieldateien echt sind (oder die Zeit um ist bzw. der PC einen Fehler meldet)."""
    t_end = time.time() + minutes * 60
    last = None
    while True:
        ok, sz = ready(job)
        done = sum(1 for v in sz.values() if v >= READY_MIN_BYTES)
        if done != last:
            log(f"Gemini-Auftrag: {done} von {len(sz)} Dateien fertig")
            last = done
        if ok:
            return True
        st = pc_status(job)
        if st.lower().startswith("fehler"):
            log(f"PC meldet: {st[:200]}")
            return False
        if time.time() >= t_end:
            return False
        time.sleep(poll_s)


def trash(job: dict) -> None:
    """Auftragsordner nach erfolgreichem Upload in den Papierkorb (Rolf: in Drive nur Genutztes ablegen;
    die genutzten Dateien liegen danach im normalen Short-Ordner)."""
    base, svc = _svc()
    try:
        svc.files().update(fileId=job["folder_id"], body={"trashed": True}).execute()
    except Exception:  # noqa: BLE001
        pass


def trim_clip(src: Path, dst: Path, seconds: float = CLIP1_KEEP_SEC) -> Path:
    import subprocess
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-t", f"{seconds}",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "17", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-b:a", "192k", str(dst)], check=True)
    return dst
