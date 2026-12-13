#!/usr/bin/env python3
"""Täglicher Kids-Short: Story → Figur → Keyframes → 2 Veo-Clips → Schnitt → Thumbnail → Upload → Report.

  python run_kids_short.py --dry-run                      # Funktionstest ohne API-Kosten (Platzhalter-Clips)
  python run_kids_short.py --out build/kids/test          # alles erzeugen, kein Upload
  python run_kids_short.py --upload --private             # Upload privat (Testlauf)
  python run_kids_short.py --upload --publish-at 2026-10-04T14:00:00Z   # geplante Veröffentlichung (UTC)
  python run_kids_short.py --upload --public              # sofort öffentlich
  python run_kids_short.py --mail                         # zusätzlich Report-Mail per Gmail-API (GMAIL_REFRESH_TOKEN)
  python run_kids_short.py --theme "kitten and a bouncing ball of yarn"   # Thema vorgeben
  python run_kids_short.py --no-drive                     # ohne Ablage in Google Drive (Standard: Ablage unter „Giggle Meadow Shorts/<Datum – Titel>“)

Ergebnis: <out>/result.json (url, video_id, story, Kosten, QC), <out>/short.mp4, <out>/thumbnail.jpg,
<out>/contact_sheet.jpg (Prüfbild), <out>/costs.json, <out>/story.json.
Exit-Code 0 = fertig, 2 = Budget überschritten (nichts hochgeladen), 1 = anderer Fehler,
7 = wartet auf Gemini (PC), 8 = --resume-gemini: kein offener Auftrag / heute schon fertig.

Gemini-Weg (Rolf 13.12.2026): Reicht das fal.ai-Guthaben nicht mehr für ein Video (Abfrage zu Beginn, sonst Fehler
„Exhausted balance“ beim Video-Aufruf), entstehen Bilder und Videos über Rolfs Gemini-Konto in Chrome auf seinem PC
(kids/gemini_job.py + geplante Aufgabe „Giggle Meadow Gemini (PC)“). Der Lauf wartet bis --gemini-wait Minuten auf
die Dateien; kommen sie später, setzt `python run_kids_short.py --resume-gemini --publish-local 09:00` fort.
  python run_kids_short.py --gemini --publish-local 09:00   # Gemini-Weg erzwingen (Test)
"""
import argparse
import json
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import kids  # noqa: F401  – zuerst: installiert fehlende Pakete in genau dieses Python nach (kids/__init__.py)
from PIL import Image

from kids import config, costs, drive, fal, gemini, gemini_job, history, mail, render, review, sfx_library, social, story as story_mod, veo
from kids import youtube as yt

BERLIN = ZoneInfo("Europe/Berlin")


def log(msg: str) -> None:
    print(f"[{datetime.now(BERLIN).strftime('%H:%M:%S')}] {msg}", flush=True)


def dry_clip(out: Path, color: str, seconds: int = 8) -> Path:
    """Platzhalter-Clip mit Ton (ohne API) für Trockenläufe."""
    import subprocess
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"color=c={color}:s=1080x1920:r=30:d={seconds}",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(out)], check=True)
    return out


class GeminiPending(RuntimeError):
    """Der PC hat die Gemini-Dateien (noch) nicht geliefert – später mit --resume-gemini fortsetzen."""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--theme", default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--upload", action="store_true")
    ap.add_argument("--private", action="store_true")
    ap.add_argument("--public", action="store_true")
    ap.add_argument("--publish-at", default=None, help="RFC3339 UTC, z. B. 2026-10-04T14:00:00Z")
    ap.add_argument("--publish-local", default=None, help="Uhrzeit Europe/Berlin HEUTE, z. B. 16:00 (wird in UTC umgerechnet)")
    ap.add_argument("--mail", action="store_true", help="Report per Gmail-API senden (GMAIL_REFRESH_TOKEN)")
    ap.add_argument("--no-music", action="store_true")
    ap.add_argument("--skip-review", action="store_true", help="Videoprüfung vor dem Upload überspringen (nur Tests)")
    ap.add_argument("--story-only", action="store_true", help="nur Story schreiben + prüfen (fast kostenlos)")
    ap.add_argument("--no-drive", action="store_true", help="nicht in Google Drive ablegen (Standard: ablegen)")
    ap.add_argument("--no-social", action="store_true", help="keine Instagram/TikTok-Posts über Metricool")
    ap.add_argument("--gemini", action="store_true", help="Gemini-Weg erzwingen (Bilder + Videos über Chrome/PC)")
    ap.add_argument("--resume-gemini", action="store_true", help="offenen Gemini-Auftrag von heute fortsetzen")
    ap.add_argument("--gemini-wait", type=float, default=float(__import__("os").environ.get("KIDS_GEMINI_WAIT_MIN", "150")),
                    help="Minuten, die auf die Gemini-Dateien vom PC gewartet wird")
    args = ap.parse_args()

    today = datetime.now(BERLIN).strftime("%Y-%m-%d")
    target_local = None
    if args.publish_local:
        # Die Zielzeit wird erst DIREKT VOR DEM UPLOAD ausgewertet (Produktion dauert 10–30 Min.): liegt sie dann
        # nicht mehr mindestens 5 Minuten in der Zukunft, geht der Short sofort öffentlich online. (Früher wurde hier
        # beim Start nur die Minute verstellt – bei Start nach 16:00 kam eine vergangene Uhrzeit bei YouTube an.)
        hh, mm = (int(x) for x in args.publish_local.split(":"))
        target_local = datetime.now(BERLIN).replace(hour=hh, minute=mm, second=0, microsecond=0)
        args.upload = True
    out = Path(args.out or (config.BUILD / today))
    out.mkdir(parents=True, exist_ok=True)
    costs.start(out / "costs.json")
    t0 = time.time()
    result: dict = {"date": today, "out": str(out), "warnings": [], "dry_run": args.dry_run}

    est = costs.estimate(standard="fast" not in config.VEO_MODELS[0] and "lite" not in config.VEO_MODELS[0],
                         retries=config.MAX_CLIP_RETRIES)
    log(f"Kostenvoranschlag: {est['usd']:.2f} $ ≈ {est['eur']:.2f} € (Budget {config.BUDGET_USD:.2f} $)")
    for ln in est["lines"]:
        log("  - " + ln)
    if est["usd"] > config.BUDGET_USD:
        result["warnings"].append("Voranschlag über Budget – Lauf kann vorzeitig abbrechen")

    gem_job: dict | None = None
    try:
        if args.resume_gemini:
            gem_job = gemini_job.load(today)
            if gem_job and gemini_job.busy(gem_job):
                log("Gemini-Auftrag wird schon von einem anderen Lauf fertiggestellt – nichts zu tun")
                gem_job = None
            if not gem_job or gem_job.get("status") in ("abgeschlossen",):
                log("Kein offener Gemini-Auftrag für heute – nichts zu tun")
                result.update(status="nichts_zu_tun")
                (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
                return 8
            ok, sz = gemini_job.ready(gem_job)
            if not ok:
                log(f"Gemini-Dateien noch nicht vollständig ({sz}) – später erneut")
                result.update(status="wartet_auf_gemini", gemini=gem_job.get("drive_path"))
                (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
                return 7
            gemini_job.set_status(gem_job, "in_arbeit")      # Sperre gegen einen zweiten gleichzeitigen Lauf
            gemini_job.fetch(gem_job, out, log=log)
            args.gemini = True
        # 1) Bisherige Titel (keine Wiederholung)
        used: list[str] = []
        if not args.dry_run and not args.resume_gemini:
            try:
                used = yt.uploaded_titles()
                log(f"{len(used)} bisherige Uploads gelesen")
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"Upload-Liste nicht lesbar: {e}")

        # 2) Story: neues Tier × neuer Lehrinhalt, strenge Prüfung vor dem Dreh (kids/story.py)
        if args.resume_gemini:
            st = json.loads((out / "story.json").read_text())
        elif args.dry_run:
            st = json.loads((config.ROOT / "kids" / "example_story.json").read_text())
            if args.theme:
                st["theme"] = args.theme
        else:
            past = history.load()
            try:
                past = history.refresh_views(past)
                history.save(past)
            except Exception as e:  # noqa: BLE001
                log(f"Aufrufzahlen nicht aktualisiert ({e}) – wähle ohne Lernen aus der Wirkung")
            log(f"Verlauf: {len(past)} bisherige Shorts")
            st = story_mod.create(past, used, theme=args.theme, log=log)
        (out / "story.json").write_text(json.dumps(st, indent=2, ensure_ascii=False))
        result["story"] = st
        log(f"Story: {st['title']}  |  Figur: {st['character']['name']} ({st['character']['species']})")
        if args.story_only:
            result.update(status="ok", cost_usd=costs.total_usd(), cost_report=costs.report())
            (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
            log(costs.report())
            raise SystemExit(0)

        # 2b) Gemini-Weg? (fal.ai-Guthaben reicht nicht mehr für ein Video → Bilder UND Videos über Rolfs Gemini)
        video_key = f"kling_sec_{config.KLING_TIER}" + ("_audio" if config.KLING_AUDIO else "")
        if not args.gemini and not args.dry_run and config.VIDEO_PROVIDER == "kling":
            bal = fal.balance_usd()
            if bal is not None:
                result["fal_balance_usd"] = bal
                log(f"fal.ai-Guthaben: {bal:.2f} $")
                if bal < costs.price(video_key, 15) + 0.05:
                    args.gemini = True
                    result["warnings"].append(f"fal.ai-Guthaben {bal:.2f} $ reicht nicht für ein Video – Bilder und "
                                              f"Videos entstehen heute über Gemini (Chrome auf Rolfs PC)")
                    log("fal.ai-Guthaben aufgebraucht → Gemini-Weg (Bilder + Videos über Chrome auf dem PC)")
            else:
                log("fal.ai-Guthaben nicht abfragbar – entscheidet der Video-Aufruf")
        if args.gemini:
            result["video_route"] = "gemini (Chrome, Rolfs Konto)"

        # 3) Bilder: Charakter-Sheet, Keyframe 1, Thumbnail
        if args.gemini:
            sheet = kf1 = thumb_art = None    # kommen vom PC (Nano Banana in Chrome), siehe unten
        elif args.dry_run:
            sheet = Image.new("RGB", (1024, 1024), (240, 220, 180))
            kf1 = Image.new("RGB", (1080, 1920), (180, 220, 255))
            thumb_art = kf1
        else:
            sheet = gemini.image(story_mod.character_sheet_prompt(st), aspect="1:1", out=out / "character_sheet.png")
            kf1 = gemini.image(story_mod.keyframe_prompt(st, 0), aspect="9:16", references=[sheet],
                               out=out / "keyframe_1.png")
            thumb_art = gemini.image(story_mod.thumbnail_prompt(st), aspect="9:16", pro=True, references=[sheet, kf1],
                                     out=out / "thumbnail_art.png")
        if thumb_art is not None:
            render.make_thumbnail(thumb_art, out / "thumbnail.jpg")
            log("Charakter-Sheet, Keyframe und Thumbnail fertig")

        # 4)–6b) Video erzeugen → schneiden → prüfen, mit Neuversuch (gleiche Story, neues Video).
        # Vorgabe Rolf (07.10.2026): JEDEN Tag ein Short. Besteht kein Versuch die Videoprüfung, wird trotzdem das
        # beste Video veröffentlicht (mit klarer Warnung im Report) statt gar keins.
        kling = config.VIDEO_PROVIDER == "kling" and not args.dry_run and not args.gemini
        result["veo_model"] = (f"kling-3.0-{config.KLING_TIER} (fal.ai)" if kling
                               else ("gemini-app (Chrome)" if args.gemini else ("dry-run" if args.dry_run else "")))

        # Musikbett einmal vorab (unabhängig vom Video, wird für jeden Versuch wiederverwendet)
        music = None
        if not args.no_music:
            music = out / "music.mp3"
            if args.resume_gemini:
                if not music.exists() or music.stat().st_size < 10_000:
                    music = None
            elif args.dry_run:
                import subprocess
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                                "-i", "sine=frequency=660:duration=16", "-c:a", "libmp3lame", str(music)], check=True)
            else:
                try:
                    gemini.lyria(f"{st['music']} Instrumental, no vocals, playful, light, bouncy, ukulele, "
                                 f"glockenspiel, pizzicato strings, children's cartoon, happy, 20 seconds, "
                                 f"clean start, loopable.", music)
                except Exception as e:  # noqa: BLE001
                    result["warnings"].append(f"Musikbett übersprungen: {str(e)[:120]}")
                    music = None

        def gemini_files(need_images: bool) -> None:
            """Gemini-Auftrag anlegen (falls noch keiner), auf den PC warten, Dateien nach `out` holen."""
            nonlocal gem_job, sheet, kf1, thumb_art
            if gem_job is None:
                gem_job = gemini_job.create(out, st, today, images=need_images, publish_local=args.publish_local,
                                            log=log)
                result["gemini"] = gem_job["drive_path"]
                log(f"Warte bis zu {args.gemini_wait:.0f} Min. auf den PC (Gemini in Chrome) …")
                if not gemini_job.wait(gem_job, args.gemini_wait, log=log):
                    raise GeminiPending(f"Gemini-Dateien nicht innerhalb von {args.gemini_wait:.0f} Min. geliefert "
                                        f"(PC aus oder Fehler: {gemini_job.pc_status(gem_job)[:160] or 'kein Status'})")
                gemini_job.set_status(gem_job, "in_arbeit")  # Sperre: ein Fortsetzungslauf macht jetzt nichts mehr
                gemini_job.fetch(gem_job, out, log=log)
            sheet = Image.open(out / "character_sheet.png").convert("RGB")
            kf1 = Image.open(out / "keyframe_1.png").convert("RGB")
            ta = out / "thumbnail_art.png"
            thumb_art = Image.open(ta).convert("RGB") if ta.exists() and ta.stat().st_size > 20_000 else kf1
            if not (out / "thumbnail.jpg").exists():
                render.make_thumbnail(thumb_art, out / "thumbnail.jpg")

        if args.gemini:
            gemini_files(need_images=True)

        def produce(d: Path) -> dict:
            """Ein kompletter Video-Versuch im Ordner d: Clip → Ton → Schnitt → QC → Prüfbild → Videoprüfung."""
            d.mkdir(parents=True, exist_ok=True)
            c1, c2 = d / "clip_1.mp4", d / "clip_2.mp4"
            sfx: list = []
            if kling:
                kp = story_mod.kling_prompt(st)
                with open(out / "kling_prompt.txt", "a", encoding="utf-8") as fh:   # zum Nachlesen (auch in Drive)
                    fh.write(f"=== Versuch {d.name} – {datetime.now(BERLIN).strftime('%d.%m.%Y %H:%M')} – Kling 3.0 "
                             f"{config.KLING_TIER}, 15 s, Ton {'an' if config.KLING_AUDIO else 'aus'}, cfg_scale 0.5 ===\n"
                             f"PROMPT ({len(kp)} Zeichen):\n{kp}\n\nNEGATIV-PROMPT:\n{fal.negative_prompt()}\n\n")
                fal.kling_clip(kp, kf1, c1, seconds=15, audio=config.KLING_AUDIO)
                log(f"Kling-Clip fertig (Kling 3.0 {config.KLING_TIER}, 15 s, {'mit' if config.KLING_AUDIO else 'ohne'} Ton)")
            if kling and config.KLING_AUDIO:
                st["sfx_cues"] = []    # Kling-Ton ist schon synchron – keine nachträglichen Geräusche
            elif kling:
                try:   # Geräusche an die tatsächlich sichtbaren Aktionen anpassen (Kling hält Zeiten nicht exakt ein)
                    placed = review.place_sounds(c1, st)
                    if placed:
                        st["sfx_cues"] = placed
                        (out / "story.json").write_text(json.dumps(st, indent=2, ensure_ascii=False))
                except Exception as e:  # noqa: BLE001
                    result["warnings"].append(f"Geräusch-Platzierung per Video übersprungen: {str(e)[:120]}")
                sfx = [(sfx_library.path(c["sound"]), c["second"]) for c in st.get("sfx_cues", [])]
                sfx = [(f, t) for f, t in sfx if f]
                if not sfx:
                    result["warnings"].append("keine Geräusche aus der Bibliothek gewählt – nur Musik")
            elif args.gemini:
                gemini_job.trim_clip(out / "clip_1.mp4", d / "clip_1_cut.mp4")
                c1, c2 = d / "clip_1_cut.mp4", out / "clip_2.mp4"
                log("Gemini-Clips übernommen (Clip 1 auf 7,9 s gekürzt)")
            elif args.dry_run:
                dry_clip(c1, "skyblue")
                dry_clip(c2, "pink")
            else:
                veo.generate_clip(story_mod.veo_prompt(st, 0), c1, first_frame=kf1, references=[sheet])
                lf = Image.open(render.last_frame(c1, d / "clip_1_last.png"))
                veo.generate_clip(story_mod.veo_prompt(st, 1), c2, first_frame=lf, references=[sheet])
                result["veo_model"] = veo.current_model()

            if kling:
                final = render.assemble_single(c1, sfx, music, d / "short.mp4")
                if sfx:
                    try:   # Abgleich prüfen, verrutschte Bibliotheks-Geräusche einmal nachsetzen
                        chk = review.check_sync(final, st.get("sfx_cues", []))
                        result["sound_sync"] = chk
                        fixed, changed = [], False
                        for c, k in zip(st.get("sfx_cues", []), chk.get("cues", [])):
                            if not k.get("in_sync") and isinstance(k.get("better_second"), (int, float)):
                                c = {**c, "second": round(float(k["better_second"]), 2)}
                                changed = True
                            fixed.append(c)
                        if changed:
                            st["sfx_cues"] = fixed
                            sfx2 = [(sfx_library.path(c["sound"]), c["second"]) for c in fixed if sfx_library.path(c["sound"])]
                            final = render.assemble_single(c1, sfx2, music, d / "short.mp4")
                            log("Geräusche nachjustiert")
                        lv = render.cue_levels(final, st.get("sfx_cues", []))
                        result["sound_levels"] = lv
                        if not lv["ok"]:
                            result["warnings"].append("mindestens ein Geräusch kaum lauter als die Musik")
                    except Exception as e:  # noqa: BLE001
                        result["warnings"].append(f"Ton-Abgleich übersprungen: {str(e)[:120]}")
            else:
                final = render.assemble(c1, c2, music, d / "short.mp4")
            q = render.qc(final, min_bytes=10_000 if args.dry_run else 500_000)
            render.contact_sheet(final, d / "contact_sheet.jpg")
            if not q["ok"]:
                raise RuntimeError("QC fehlgeschlagen: " + "; ".join(q["reasons"]))
            log(f"Video fertig: {final} ({q['duration']:.2f} s)")
            if args.dry_run or args.skip_review:
                rv = {"passed": True, "scores": {"overall": 10, "critical": 0, "major": 0, "minor": 0},
                      "errors": [], "note": "keine Videoprüfung (Test)"}
            else:
                try:
                    rv = review.review_video(final, st, d / "contact_sheet.jpg")
                except Exception as e:  # noqa: BLE001   Prüfung ausgefallen → nicht am Prüfer scheitern
                    rv = {"passed": True, "scores": {"overall": 0, "critical": 0, "major": 0, "minor": 0},
                          "errors": [], "note": f"Videoprüfung technisch ausgefallen: {str(e)[:120]}"}
                    result["warnings"].append(rv["note"] + " – bitte Sichtprüfung beachten")
            log(f"Videoprüfung: {rv['scores']} → {'bestanden' if rv['passed'] else 'ABGELEHNT'}"
                + (f" | Fehler: {'; '.join(rv.get('errors', []))[:300]}" if rv.get("errors") else ""))
            return {"dir": d, "final": final, "qc": q, "review": rv}

        attempts_max = max(1, config.VIDEO_ATTEMPTS) if kling else 1
        tried: list[dict] = []
        last_err: Exception | None = None
        for n in range(1, attempts_max + 1):
            if n > 1:
                need = costs.price(video_key, 15) + 0.15
                if costs.total_usd() + need > config.BUDGET_USD:
                    msg = (f"kein weiterer Video-Versuch – Budget reicht nicht ({costs.total_usd():.2f} $ + "
                           f"{need:.2f} $ > {config.BUDGET_USD:.2f} $)")
                    log(msg)
                    result["warnings"].append(msg)
                    break
                log(f"Video-Versuch {n} von {attempts_max} (gleiche Story, neues Video)")
            try:
                a = produce(out if n == 1 else out / f"versuch_{n}")
            except fal.BalanceExhausted as e:
                # Guthaben mitten im Lauf leer: Bilder sind schon da – Startbild 2 und beide Videos macht der PC
                log(f"{e} → Gemini-Weg (Videos über Chrome auf dem PC)")
                result["warnings"].append("fal.ai-Guthaben aufgebraucht – Videos entstehen über Gemini (Chrome/PC)")
                args.gemini, kling = True, False
                result["video_route"] = "gemini (Chrome, Rolfs Konto)"
                result["veo_model"] = "gemini-app (Chrome)"
                gemini_files(need_images=False)
                a = produce(out)
                tried.append(a)
                break
            except costs.BudgetExceeded:
                if tried:
                    break
                raise
            except Exception as e:  # noqa: BLE001
                last_err = e
                log(f"Video-Versuch {n} fehlgeschlagen: {e}")
                result["warnings"].append(f"Video-Versuch {n} fehlgeschlagen: {str(e)[:160]}")
                continue
            tried.append(a)
            if a["review"]["passed"] or args.gemini:
                break
            crit = a["review"].get("scores", {}).get("critical", 0)
            if n < attempts_max and crit < config.VIDEO_RETRY_MIN_CRITICAL:
                msg = (f"kein zweites Video: nur {crit} schwere(r) Fehler (Neuversuch erst ab "
                       f"{config.VIDEO_RETRY_MIN_CRITICAL}) – spart {costs.price(video_key, 15):.2f} $")
                log(msg)
                result["warnings"].append(msg)
                break
        if not tried:
            raise RuntimeError(f"Kein Video erzeugt ({attempts_max} Versuch(e)): {last_err}")

        def rank(a: dict) -> tuple:
            s = a["review"].get("scores", {})
            return (not a["review"]["passed"], s.get("critical", 0), s.get("critical", 0) + s.get("major", 0),
                    -s.get("overall", 0))
        best = sorted(tried, key=rank)[0]
        if best["dir"] != out:   # bestes Video an die Standard-Plätze (short.mp4 usw.) kopieren
            import shutil
            for name in ("short.mp4", "contact_sheet.jpg", "clip_1.mp4"):
                if (best["dir"] / name).exists():
                    shutil.copy2(best["dir"] / name, out / name)
            best["final"] = out / "short.mp4"
        final = best["final"]
        result["qc"] = best["qc"]
        result["video_review"] = best["review"]
        result["video_attempts"] = [{"attempt": i + 1, "passed": a["review"]["passed"],
                                     "scores": a["review"].get("scores"), "errors": a["review"].get("errors", [])}
                                    for i, a in enumerate(tried)]
        if not best["review"]["passed"]:
            msg = (f"Videoprüfung bei keinem von {len(tried)} Versuch(en) bestanden – das BESTE Video wird trotzdem "
                   f"veröffentlicht (Vorgabe: sonntags ein Short). Gefundene Fehler: "
                   + "; ".join(best["review"].get("errors", []))[:300])
            result["warnings"].append(msg)
            log(msg)
        log(f"Short fertig: {final} ({best['qc']['duration']:.2f} s)")

        # 7) Upload
        if args.upload and not args.dry_run:
            if target_local is not None:
                if target_local > datetime.now(BERLIN) + timedelta(minutes=5):
                    args.publish_at = target_local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                else:
                    args.publish_at = None
                    args.public = True
                    result["warnings"].append(f"Geplante Zeit {args.publish_local} schon vorbei – sofort öffentlich")
                    log(f"Zielzeit {args.publish_local} ist vorbei → Short geht sofort öffentlich online")
            privacy = "public" if args.public else "private"
            vid = yt.upload(final, st["title"], st["description"], st["tags"], privacy=privacy,
                            publish_at=args.publish_at)
            try:
                yt.set_thumbnail(vid, out / "thumbnail.jpg")
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"Thumbnail nicht gesetzt: {str(e)[:120]}")
            try:
                yt.add_to_playlist(vid)
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"Playlist nicht gesetzt: {str(e)[:120]}")
            s = yt.status(vid).get("status", {})
            result.update({"video_id": vid, "url": f"https://www.youtube.com/shorts/{vid}",
                           "privacy": s.get("privacyStatus", privacy), "publish_at": s.get("publishAt", args.publish_at)})
            when = args.publish_at
            if when:
                dt = datetime.fromisoformat(when.replace("Z", "+00:00")).astimezone(BERLIN)
                result["published_at_local"] = dt.strftime("%d.%m.%Y %H:%M") + " (geplant)"
            else:
                result["published_at_local"] = datetime.now(BERLIN).strftime("%d.%m.%Y %H:%M")
            log(f"Hochgeladen: {result['url']} ({result['privacy']})")
            if gem_job:
                try:
                    gemini_job.set_status(gem_job, "abgeschlossen")
                except Exception as e:  # noqa: BLE001
                    result["warnings"].append(f"Gemini-Auftrag nicht abgeschlossen markiert: {str(e)[:100]}")
            try:
                history.add(history.entry_from_story(st, today, "published", vid))
            except Exception as e:  # noqa: BLE001
                result["warnings"].append(f"Verlauf nicht gespeichert: {str(e)[:120]}")
        # 8) Google Drive: kompletter Short-Ordner unter „Giggle Meadow Shorts/<Datum – Titel>“
        if not args.no_drive and not args.dry_run:
            if drive.available():
                try:
                    (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
                    links = drive.upload_short_package(out, today, st["title"], result.get("video_id"))
                    result["drive"] = links
                    log(f"Drive: {links['_folder']}")
                except Exception as e:  # noqa: BLE001
                    result["warnings"].append(f"Drive-Ablage fehlgeschlagen: {str(e)[:160]}")
                    log(f"Drive-Ablage fehlgeschlagen: {e}")
            else:
                result["warnings"].append("Drive-Ablage übersprungen: DRIVE_REFRESH_TOKEN fehlt")
        # 9) Social: Instagram Reel + TikTok über Metricool (nur wenn Upload erfolgt)
        if not args.no_social and not args.dry_run and result.get("video_id") and result.get("drive"):
            if social.available():
                # Weg A: METRICOOL_TOKEN gesetzt (bezahlter Metricool-Tarif) – Skript postet direkt per REST-API.
                try:
                    result["social"] = social.post_short(st, result["drive"], today)
                    log("Social-Posts angemeldet: " + ", ".join(f"{n} {v.get('when')}" for n, v in result["social"].items()
                                                                if isinstance(v, dict) and "when" in v))
                except Exception as e:  # noqa: BLE001
                    result["warnings"].append(f"Social-Posts fehlgeschlagen: {str(e)[:160]}")
            else:
                # Weg B: kein Token (kostenloser Tarif) – nur vorbereiten, die Tages-Sitzung postet per
                # Metricool-MCP-Connector (kostenlos). Siehe KIDS_ROUTINE_PROMPT.md, Schritt 4d.
                try:
                    sp = social.plan(st, result["drive"], today)
                    plan_path = out / "social_plan.json"
                    plan_path.write_text(json.dumps(sp, indent=2, ensure_ascii=False))
                    result["social"] = {"status": "pending_mcp", "plan_file": str(plan_path)}
                    result["warnings"].append("Social-Posts vorbereitet (social_plan.json) – kein METRICOOL_TOKEN; "
                                              "werden über den kostenlosen Metricool-Connector in dieser Sitzung "
                                              "veröffentlicht (Schritt 4d)")
                    log(f"Social-Plan geschrieben: {plan_path}")
                    try:   # auch in den Drive-Ordner – dort liest ihn die Absicherungs-Aufgabe „Social-Posts“
                        from pipeline import drive as base_drive
                        folder_id = result["drive"]["_folder"].rstrip("/").rsplit("/", 1)[-1]
                        base_drive._upload(base_drive.service(), plan_path, folder_id)
                        log("Social-Plan auch in Drive abgelegt")
                    except Exception as e:  # noqa: BLE001
                        result["warnings"].append(f"Social-Plan nicht in Drive abgelegt: {str(e)[:120]}")
                except Exception as e:  # noqa: BLE001
                    result["warnings"].append(f"Social-Plan fehlgeschlagen: {str(e)[:160]}")
        if gem_job and result.get("drive"):
            gemini_job.trash(gem_job)      # genutzte Dateien liegen jetzt im normalen Short-Ordner
        result["status"] = "ok"
        rc = 0
    except GeminiPending as e:
        result.update({"status": "wartet_auf_gemini", "error": str(e)})
        log(f"WARTET: {e}")
        rc = 7
    except costs.BudgetExceeded as e:
        result.update({"status": "budget_exceeded", "error": str(e)})
        log(f"ABBRUCH: {e}")
        rc = 2
    except Exception as e:  # noqa: BLE001
        result.update({"status": "error", "error": str(e), "trace": traceback.format_exc()[-2000:]})
        log(f"FEHLER: {e}")
        rc = 1

    result.update({"cost_usd": costs.total_usd(), "cost_eur": costs.eur(costs.total_usd()),
                   "cost_report": costs.report(), "elapsed_min": (time.time() - t0) / 60,
                   "finished_utc": datetime.now(timezone.utc).isoformat()})
    (out / "result.json").write_text(json.dumps(result, indent=2, ensure_ascii=False))
    log(result["cost_report"])

    if args.mail and mail.available():
        try:
            subj = (f"[Kids-Short] {today} – {'online' if rc == 0 and result.get('url') else result['status']}")
            body = mail.report_text(result) if rc == 0 else f"Lauf {today}: {result['status']}\n\n{result.get('error', '')}\n\n{result['cost_report']}"
            mail.send(subj, body)
            log("Report-Mail gesendet")
        except Exception as e:  # noqa: BLE001
            log(f"Report-Mail fehlgeschlagen: {e}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
