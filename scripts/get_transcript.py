#!/usr/bin/env python3
"""Recupere le titre, la date de publication, la description et la transcription d'une video YouTube.

Utilise les sous-titres YouTube (via yt-dlp si youtube-transcript-api est bloque) ;
a defaut, transcrit l'audio avec faster-whisper.
"""
import argparse
import json
import os
import sys
import tempfile
import time
import webbrowser
from pathlib import Path

import yt_dlp
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import (
    CouldNotRetrieveTranscript,
    NoTranscriptFound,
    RequestBlocked,
    TranscriptsDisabled,
)

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")


def get_video_info(url: str):
    ydl_opts = {"skip_download": True, "quiet": True, "no_warnings": True}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    chapters = [
        {"start": int(c.get("start_time") or 0), "title": c.get("title", "")}
        for c in info.get("chapters") or []
    ]
    upload_date = info.get("upload_date") or ""  # format YYYYMMDD
    if len(upload_date) == 8:
        upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}"
    return {
        "id": info.get("id"),
        "title": info.get("title"),
        "channel": info.get("channel") or info.get("uploader"),
        "upload_date": upload_date,
        "description": info.get("description") or "",
        "chapters": chapters,
        "live_status": info.get("live_status") or "",
        "subtitles": info.get("subtitles") or {},
        "automatic_captions": info.get("automatic_captions") or {},
    }


LIVE_WAIT_MESSAGES = {
    "is_live": "La video est un direct en cours",
    "is_upcoming": "La video est un direct programme qui n'a pas encore commence",
    "post_live": "Le direct vient de se terminer et YouTube traite encore la rediffusion",
}


class LiveStreamPending(RuntimeError):
    """Direct sans sous-titres : il faut attendre la fin de la diffusion."""

    def __init__(self, live_status: str, reason: str):
        super().__init__(
            f"{reason}. {LIVE_WAIT_MESSAGES[live_status]} : "
            "patientez jusqu'a la fin de la diffusion (et la mise en ligne de la "
            "rediffusion), puis relancez la commande."
        )
        self.live_status = live_status


def is_bot_check(message: str) -> bool:
    """Vrai si YouTube exige une verification anti-bot ("Sign in to confirm you're not a bot")."""
    text = message.lower().replace("’", "'")
    return "confirm you're not a bot" in text or "confirm that you're not a bot" in text


class BotCheckRequired(RuntimeError):
    """YouTube exige une verification anti-bot : inutile d'insister, il faut s'arreter."""

    def __init__(self, detail: str):
        super().__init__(
            "YouTube demande une verification anti-bot (\"Sign in to confirm you're not "
            "a bot\") : l'adresse IP est signalee. Arretez les requetes, repondez a la "
            "verification dans le navigateur si elle s'affiche, puis relancez plus tard. "
            f"Detail : {detail}"
        )


def pick_ytdlp_track(tracks: dict, langs):
    """Choisit (langue, url json3) dans un dict de pistes yt-dlp, sans les traductions automatiques."""
    for lang in langs:
        for key in (lang, f"{lang}-orig"):
            for fmt in tracks.get(key, []):
                # les pistes traduites par YouTube portent un parametre tlang=
                if fmt.get("ext") == "json3" and "tlang=" not in fmt.get("url", ""):
                    return lang, fmt["url"]
    return None


def fetch_subtitles_ytdlp(url: str, info: dict, langs):
    """Repli quand youtube-transcript-api est bloque : sous-titres via yt-dlp. Retourne (texte, source)."""
    picked = pick_ytdlp_track(info["subtitles"], langs)
    generated = False
    if not picked:
        picked = pick_ytdlp_track(info["automatic_captions"], langs)
        generated = True
    if not picked:
        raise RuntimeError("Aucun sous-titre disponible via yt-dlp pour cette video.")

    lang, track_url = picked
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
        data = json.loads(ydl.urlopen(track_url).read().decode("utf-8"))
    pieces = (
        seg.get("utf8", "")
        for event in data.get("events", [])
        for seg in event.get("segs") or []
    )
    transcript = " ".join(" ".join(pieces).split())
    return transcript, f"{lang}{'(auto)' if generated else ''}(yt-dlp)"


def fetch_subtitles(url: str, info: dict, langs):
    """Retourne (texte, source) depuis les sous-titres YouTube."""
    try:
        fetched = YouTubeTranscriptApi().fetch(info["id"], languages=langs)
    except RequestBlocked as exc:
        print(
            "youtube-transcript-api est bloque par YouTube, repli sur les sous-titres via yt-dlp.",
            file=sys.stderr,
        )
        try:
            return fetch_subtitles_ytdlp(url, info, langs)
        except Exception as ytdlp_exc:  # noqa: BLE001 - on remonte les deux causes
            raise RuntimeError(
                f"Impossible de recuperer la transcription (IP bloquee par YouTube, "
                f"repli yt-dlp en echec : {ytdlp_exc})"
            ) from exc
    except TranscriptsDisabled as exc:
        raise RuntimeError("Les sous-titres sont desactives pour cette video.") from exc
    except NoTranscriptFound as exc:
        raise RuntimeError(
            "Aucun sous-titre disponible pour cette video (ni manuel, ni automatique)."
        ) from exc
    except CouldNotRetrieveTranscript as exc:
        raise RuntimeError(f"Impossible de recuperer la transcription: {exc}") from exc

    transcript = " ".join(
        snippet.text.strip() for snippet in fetched.snippets if snippet.text.strip()
    )
    source = f"{fetched.language_code}{'(auto)' if fetched.is_generated else ''}"
    return transcript, source


def add_cuda_dll_dirs():
    """Rend visibles les DLL CUDA 12 des paquets pip nvidia-* (cuBLAS, cuDNN) pour ctranslate2."""
    if sys.platform != "win32":
        return
    try:
        import nvidia
    except ImportError:
        return
    for base in nvidia.__path__:
        for bin_dir in Path(base).glob("*/bin"):
            os.add_dll_directory(str(bin_dir))
            os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


def run_whisper(audio_file: Path, model_name: str, device: str, compute_type: str):
    from faster_whisper import WhisperModel

    model = WhisperModel(model_name, device=device, compute_type=compute_type)
    segments, info = model.transcribe(str(audio_file), vad_filter=True)
    # segments est un generateur : la transcription (et les erreurs CUDA) arrive ici
    transcript = " ".join(seg.text.strip() for seg in segments if seg.text.strip())
    return transcript, info.language


def transcribe_audio(url: str, model_name: str):
    """Telecharge la piste audio et la transcrit avec faster-whisper. Retourne (texte, source)."""
    with tempfile.TemporaryDirectory() as tmp:
        print("Telechargement de l'audio...", file=sys.stderr)
        ydl_opts = {
            "format": "bestaudio/best",
            "outtmpl": str(Path(tmp) / "audio.%(ext)s"),
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
        audio_file = next(Path(tmp).glob("audio.*"))

        print(f"Transcription avec Whisper ({model_name})...", file=sys.stderr)
        add_cuda_dll_dirs()
        try:
            transcript, language = run_whisper(audio_file, model_name, "cuda", "float16")
        except Exception as exc:  # noqa: BLE001 - pas de GPU/CUDA utilisable
            print(f"GPU indisponible ({exc}), transcription sur CPU.", file=sys.stderr)
            transcript, language = run_whisper(audio_file, model_name, "cpu", "int8")
    return transcript, f"{language}(whisper:{model_name})"


LAST_REQUEST_FILE = Path(tempfile.gettempdir()) / "transcription_to_joplin_last_request"


def wait_min_interval(min_interval: float):
    """Espace les appels a YouTube d'au moins `min_interval` secondes, d'une execution a l'autre.

    L'heure du dernier appel est conservee dans un fichier temporaire, pour que
    l'espacement s'applique quelle que soit la facon dont les videos sont enchainees.
    """
    if min_interval <= 0:
        return
    try:
        elapsed = time.time() - float(LAST_REQUEST_FILE.read_text())
    except (OSError, ValueError):
        elapsed = min_interval
    if 0 <= elapsed < min_interval:
        delay = min_interval - elapsed
        print(f"Pause de {delay:.0f} s pour espacer les requetes a YouTube...", file=sys.stderr)
        time.sleep(delay)
    LAST_REQUEST_FILE.write_text(str(time.time()))


def get_transcript(url: str, langs, whisper_model: str | None):
    info = get_video_info(url)
    video_id = info["id"]
    if not video_id:
        raise RuntimeError("Impossible de recuperer les informations de la video.")

    try:
        transcript, source = fetch_subtitles(url, info, langs)
    except RuntimeError as exc:
        if is_bot_check(str(exc)):
            # le repli Whisper telechargerait l'audio et buterait sur la meme verification
            raise BotCheckRequired(str(exc)) from exc
        if not whisper_model:
            raise
        if info["live_status"] in LIVE_WAIT_MESSAGES:
            raise LiveStreamPending(info["live_status"], str(exc).rstrip(".")) from exc
        print(f"{exc} Repli sur la transcription audio.", file=sys.stderr)
        transcript, source = transcribe_audio(url, whisper_model)

    if not transcript:
        raise RuntimeError("La transcription recuperee est vide.")

    return {
        "id": video_id,
        "title": info["title"],
        "url": url,
        "channel": info["channel"],
        "upload_date": info["upload_date"],
        "description": info["description"],
        "chapters": info["chapters"],
        "subtitle_source": source,
        "transcript": transcript,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Recupere le titre, la description et la transcription d'une video YouTube (JSON sur stdout)."
    )
    parser.add_argument("url", help="URL de la video YouTube")
    parser.add_argument(
        "--langs",
        default="fr,en",
        help="Langues preferees pour les sous-titres, separees par des virgules (defaut: fr,en)",
    )
    parser.add_argument(
        "--whisper-model",
        default="large-v3-turbo",
        help="Modele faster-whisper utilise si la video n'a pas de sous-titres (defaut: large-v3-turbo)",
    )
    parser.add_argument(
        "--no-whisper",
        action="store_true",
        help="Ne pas transcrire l'audio quand les sous-titres sont absents",
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=61,
        help="Delai minimal en secondes entre deux executions, pour ne pas etre bloque "
        "par YouTube (defaut: 61, 0 pour desactiver)",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Ne pas ouvrir la video dans le navigateur quand YouTube demande une "
        "verification anti-bot",
    )
    args = parser.parse_args()
    langs = [lang.strip() for lang in args.langs.split(",") if lang.strip()]

    wait_min_interval(args.min_interval)
    try:
        result = get_transcript(args.url, langs, None if args.no_whisper else args.whisper_model)
    except Exception as exc:  # noqa: BLE001 - on veut renvoyer toute erreur a l'appelant
        if not isinstance(exc, BotCheckRequired) and is_bot_check(str(exc)):
            exc = BotCheckRequired(str(exc))
        error = {"error": str(exc)}
        if isinstance(exc, LiveStreamPending):
            error["live_status"] = exc.live_status
        if isinstance(exc, BotCheckRequired):
            error["bot_check"] = True
            opened = False
            if not args.no_browser:
                try:
                    opened = webbrowser.open(args.url)
                except Exception:  # noqa: BLE001 - pas de navigateur : on le signale simplement
                    opened = False
            error["browser_opened"] = bool(opened)
        print(json.dumps(error, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
