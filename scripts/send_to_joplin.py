#!/usr/bin/env python3
"""Cree une note dans Joplin via l'API locale du Web Clipper Service."""
import argparse
import json
import os
import sys
from pathlib import Path

if os.name == "nt" and not sys.flags.utf8_mode:
    # Sans le mode UTF-8, Windows decode argv avec la codepage console et
    # corrompt les caracteres accentues (ex: --title avec des accents).
    import subprocess

    result = subprocess.run([sys.executable, "-X", "utf8", __file__] + sys.argv[1:])
    sys.exit(result.returncode)

import requests
from dotenv import load_dotenv


def get_base_url() -> str:
    port = os.environ.get("JOPLIN_PORT", "41184")
    return f"http://localhost:{port}"


def get_token() -> str:
    token = os.environ.get("JOPLIN_TOKEN")
    if not token:
        raise RuntimeError(
            "JOPLIN_TOKEN manquant. Copie .env.example vers .env et renseigne le token "
            "(Joplin Desktop > Options > Web Clipper)."
        )
    return token


def check_connection() -> str:
    base_url = get_base_url()
    resp = requests.get(f"{base_url}/ping", timeout=5)
    resp.raise_for_status()
    return resp.text


def get_or_create_notebook_id(base_url: str, token: str, name: str) -> str:
    page = 1
    while True:
        resp = requests.get(
            f"{base_url}/folders", params={"token": token, "page": page}, timeout=10
        )
        resp.raise_for_status()
        data = resp.json()
        for folder in data.get("items", []):
            if folder["title"].lower() == name.lower():
                return folder["id"]
        if not data.get("has_more"):
            break
        page += 1

    resp = requests.post(
        f"{base_url}/folders", params={"token": token}, json={"title": name}, timeout=10
    )
    resp.raise_for_status()
    return resp.json()["id"]


def create_note(title: str, body: str, notebook: str | None = None) -> dict:
    token = get_token()
    base_url = get_base_url()

    payload = {"title": title, "body": body}

    notebook = notebook or os.environ.get("JOPLIN_NOTEBOOK")
    if notebook:
        payload["parent_id"] = get_or_create_notebook_id(base_url, token, notebook)

    resp = requests.post(f"{base_url}/notes", params={"token": token}, json=payload, timeout=15)
    resp.raise_for_status()
    return resp.json()


def find_notes(text: str) -> list[dict]:
    """Retourne les notes dont le titre ou le corps contient `text` (ex. un id de video)."""
    token = get_token()
    base_url = get_base_url()

    # Joplin lit un '-' en tete de terme comme une exclusion ("-abc" = sans "abc") :
    # pour un id YouTube comme '-2ru36qCCvA', la recherche ne renverrait jamais rien.
    # On cherche donc sans les tirets de tete ; la verification exacte ci-dessous
    # utilise toujours le texte complet.
    query_text = text.lstrip("-") or text

    matches = []
    page = 1
    while True:
        resp = requests.get(
            f"{base_url}/search",
            params={"token": token, "query": f'"{query_text}"', "fields": "id,title,body", "page": page},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        # La recherche plein texte est approximative : on confirme par une sous-chaine exacte.
        matches += [
            {"id": n["id"], "title": n["title"]}
            for n in data.get("items", [])
            if text in n.get("body", "") or text in n.get("title", "")
        ]
        if not data.get("has_more"):
            return matches
        page += 1


def update_note(
    note_id: str, title: str | None = None, body: str | None = None, notebook: str | None = None
) -> dict:
    token = get_token()
    base_url = get_base_url()

    payload = {}
    if title:
        payload["title"] = title
    if body is not None:
        payload["body"] = body
    if notebook:
        payload["parent_id"] = get_or_create_notebook_id(base_url, token, notebook)

    resp = requests.put(
        f"{base_url}/notes/{note_id}", params={"token": token}, json=payload, timeout=15
    )
    resp.raise_for_status()
    return resp.json()


VALUE_OPTIONS = ("--title", "--body-file", "--body", "--notebook", "--update", "--find")
FLAG_OPTIONS = ("--check", "-h", "--help")


def attach_dash_values(argv: list[str]) -> list[str]:
    """Colle a son option une valeur commencant par '-' (ex. id YouTube '-ETLneTCnk8').

    Sans cela, argparse prend la valeur pour une option et echoue
    ("expected one argument").
    """
    out = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        if (
            arg in VALUE_OPTIONS
            and nxt is not None
            and nxt.startswith("-")
            and nxt.split("=", 1)[0] not in VALUE_OPTIONS + FLAG_OPTIONS
        ):
            out.append(f"{arg}={nxt}")
            i += 2
        else:
            out.append(arg)
            i += 1
    return out


def main():
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")

    parser = argparse.ArgumentParser(description="Cree une note dans Joplin via l'API Web Clipper.")
    parser.add_argument("--check", action="store_true", help="Verifie juste la connexion a Joplin")
    parser.add_argument("--title", help="Titre de la note")
    parser.add_argument("--body-file", help="Fichier contenant le corps (markdown) de la note")
    parser.add_argument("--body", help="Corps de la note directement en argument")
    parser.add_argument("--notebook", help="Nom du carnet Joplin cible (sinon JOPLIN_NOTEBOOK ou carnet par defaut)")
    parser.add_argument(
        "--update",
        metavar="NOTE_ID",
        help="Met a jour la note existante NOTE_ID au lieu d'en creer une "
        "(seuls les champs fournis sont modifies ; --notebook deplace la note)",
    )
    parser.add_argument(
        "--find",
        metavar="TEXTE",
        help="Liste les notes contenant TEXTE (ex. l'id d'une video YouTube) pour detecter un doublon",
    )
    args = parser.parse_args(attach_dash_values(sys.argv[1:]))

    if args.find:
        try:
            notes = find_notes(args.find)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            sys.exit(1)
        print(json.dumps({"matches": notes}, ensure_ascii=False))
        return

    if args.check:
        try:
            result = check_connection()
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            sys.exit(1)
        print(json.dumps({"status": "ok", "response": result}))
        return

    has_body = args.body_file or args.body is not None
    if args.update:
        if not (args.title or has_body or args.notebook):
            parser.error("--update requiert au moins --title, --body-file, --body ou --notebook")
    elif not args.title or not has_body:
        parser.error("--title et (--body-file ou --body) sont requis (sauf avec --check)")

    if args.body_file:
        with open(args.body_file, encoding="utf-8") as f:
            body = f.read()
    else:
        body = args.body

    try:
        if args.update:
            note = update_note(args.update, args.title, body, args.notebook)
        else:
            note = create_note(args.title, body, args.notebook)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        sys.exit(1)

    print(json.dumps({"id": note.get("id"), "title": note.get("title")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
