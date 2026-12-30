"""
gdrive_rclone.py — Intégration Google Drive via rclone (montage FUSE).

Principes de sécurité :
- Aucun client ID ni secret OAuth n'est stocké dans le dépôt.
- L'utilisateur configure son propre client ID OAuth via `rclone config`.
- Gestion propre du mode hors-ligne (timeout, absence de réseau, rclone absent).
- Le point de montage est ~/.local/share/fila/mounts/<remote>.
- fuse3 requis pour `rclone mount`.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib

from app_paths import DATA_DIR

MOUNT_BASE = DATA_DIR / "mounts"


@dataclass
class RcloneStatus:
    installed: bool
    remotes: list[str]
    offline: bool = False
    error: str = ""


# Attente maximale du montage. Au-delà, rclone arrête lui-même son démon (--daemon-wait).
MOUNT_WAIT_S = 20


def is_rclone_installed() -> bool:
    return shutil.which("rclone") is not None


def is_fuse_available() -> bool:
    """Vérifie que fusermount3 (fuse3) est disponible."""
    return shutil.which("fusermount3") is not None or shutil.which("fusermount") is not None


def list_drive_remotes_sync(timeout: float = 4.0) -> RcloneStatus:
    """Liste les remotes rclone de type `drive` configurés par l'utilisateur."""
    if not is_rclone_installed():
        return RcloneStatus(
            installed=False,
            remotes=[],
            error="rclone n'est pas installé. Installez-le avec : sudo apt install rclone",
        )
    try:
        proc = subprocess.run(
            ["rclone", "listremotes", "--long"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            return RcloneStatus(
                installed=True,
                remotes=[],
                error=(proc.stderr or "Impossible de lire la configuration rclone.").strip(),
            )
        drive_remotes: list[str] = []
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].lower() == "drive":
                drive_remotes.append(parts[0].rstrip(":"))
        return RcloneStatus(installed=True, remotes=drive_remotes)
    except subprocess.TimeoutExpired:
        return RcloneStatus(installed=True, remotes=[], offline=True, error="Délai dépassé (hors-ligne ?).")
    except Exception as exc:
        return RcloneStatus(installed=True, remotes=[], error=f"Erreur rclone : {exc}")


def lsjson_remote_sync(remote: str, subpath: str = "", timeout: float = 10.0) -> tuple[list[dict], bool, str]:
    """Liste le contenu d'un remote Google Drive via `rclone lsjson`."""
    if not is_rclone_installed():
        return [], False, "rclone n'est pas installé."
    target = f"{remote}:{subpath.strip('/')}" if subpath.strip("/") else f"{remote}:"
    try:
        proc = subprocess.run(
            ["rclone", "lsjson", target, "--fast-list"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            err = (proc.stderr or "Erreur Google Drive.").strip()
            low = err.lower()
            is_offline = any(
                tok in low
                for tok in ("no such host", "network is unreachable", "dial tcp", "connection refused", "timeout", "i/o timeout")
            )
            return [], is_offline, (
                "Mode hors-ligne : impossible de joindre Google Drive." if is_offline else err
            )
        data = json.loads(proc.stdout or "[]")
        return data if isinstance(data, list) else [], False, ""
    except subprocess.TimeoutExpired:
        return [], True, "Mode hors-ligne : délai dépassé lors de l'accès à Google Drive."
    except Exception as exc:
        return [], False, f"Erreur rclone : {exc}"


def get_mountpoint(remote: str) -> str:
    """Retourne le chemin du point de montage pour ce remote."""
    safe = remote.replace("/", "_").replace(" ", "_")
    return str(MOUNT_BASE / safe)


def is_drive_root(path: str) -> bool:
    """True si path est le dossier racine d'un Drive (monté ou non)."""
    return os.path.dirname(path) == str(MOUNT_BASE)


def drive_root_of(path: str) -> str:
    """Racine du Drive contenant path, ou chaîne vide."""
    base = str(MOUNT_BASE) + os.sep
    return base + path[len(base):].split(os.sep, 1)[0] if path.startswith(base) else ""


def mounted_drives() -> list[str]:
    """Racines des Drive actuellement montés."""
    try:
        names = sorted(os.listdir(MOUNT_BASE))
    except OSError:
        return []
    return [path for path in (str(MOUNT_BASE / name) for name in names) if os.path.ismount(path)]


def is_mounted(remote: str) -> bool:
    """True si le remote est actuellement monté.

    Seul le point de montage fait foi : avec `--daemon`, le processus rclone
    lancé se termine dès que le montage est prêt.
    """
    return os.path.ismount(get_mountpoint(remote))


def mount_remote_sync(remote: str) -> tuple[bool, str]:
    """Monte remote: sur son point de montage FUSE (bloquant jusqu'à ce qu'il soit prêt)."""
    if is_mounted(remote):
        return True, get_mountpoint(remote)
    if not is_rclone_installed():
        return False, "rclone n'est pas installé."
    if not is_fuse_available():
        return False, "fuse3 n'est pas disponible (installez le paquet fuse3)."

    mp = get_mountpoint(remote)
    try:
        Path(mp).mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return False, f"Impossible de créer le point de montage : {exc}"

    # stderr va dans un fichier : un tube hérité par le démon bloquerait la lecture
    try:
        with tempfile.TemporaryFile() as err_file:
            proc = subprocess.run(
                [
                    "rclone", "mount",
                    f"{remote}:",
                    mp,
                    "--daemon",
                    "--daemon-wait", f"{MOUNT_WAIT_S}s",
                    "--vfs-cache-mode", "writes",
                    # L'arborescence reste en mémoire ; Drive signale les changements
                    "--dir-cache-time", "24h",
                    "--poll-interval", "30s",
                ],
                # Précharge les dossiers. Par variable, car les anciens rclone refusent l'option inconnue
                env={**os.environ, "RCLONE_VFS_REFRESH": "true"},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_file,
                start_new_session=True,
                timeout=MOUNT_WAIT_S + 10,
            )
            if proc.returncode == 0 and os.path.ismount(mp):
                return True, mp
            err_file.seek(0)
            stderr = err_file.read().decode("utf-8", errors="replace").strip()
        unmount_remote_sync(remote)
        return False, f"rclone mount a échoué : {stderr or 'erreur inconnue'}"
    except subprocess.TimeoutExpired:
        unmount_remote_sync(remote)
        return False, "Délai dépassé lors du montage Google Drive."
    except Exception as exc:
        return False, f"Erreur de montage : {exc}"


def unmount_remote_sync(remote: str) -> tuple[bool, str]:
    """Démonte le remote FUSE."""
    mp = get_mountpoint(remote)
    fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
    if fusermount:
        try:
            subprocess.run([fusermount, "-u", mp], capture_output=True, timeout=6.0)
        except Exception:
            pass
    if os.path.ismount(mp):
        return False, f"Le point de montage {mp} est encore actif."
    return True, mp


def mount_remote_async(
    remote: str,
    on_success: Callable[[str], None],
    on_error: Callable[[str], None],
) -> None:
    """Monte un remote Google Drive en arrière-plan."""
    def worker() -> None:
        ok, result = mount_remote_sync(remote)
        if ok:
            GLib.idle_add(on_success, result)
        else:
            GLib.idle_add(on_error, result)
    threading.Thread(target=worker, daemon=True).start()


def unmount_remote_async(
    remote: str,
    on_success: Callable[[], None],
    on_error: Callable[[str], None],
) -> None:
    """Démonte un remote Google Drive en arrière-plan."""
    def worker() -> None:
        ok, msg = unmount_remote_sync(remote)
        if ok:
            GLib.idle_add(on_success)
        else:
            GLib.idle_add(on_error, msg)
    threading.Thread(target=worker, daemon=True).start()


def list_drive_remotes_async(on_done: Callable[[RcloneStatus], None]) -> None:
    def worker() -> None:
        status = list_drive_remotes_sync()
        GLib.idle_add(on_done, status)

    threading.Thread(target=worker, daemon=True).start()


def lsjson_remote_async(
    remote: str,
    subpath: str,
    on_done: Callable[[list[dict], bool, str], None],
) -> None:
    def worker() -> None:
        items, offline, err = lsjson_remote_sync(remote, subpath)
        GLib.idle_add(on_done, items, offline, err)

    threading.Thread(target=worker, daemon=True).start()


@dataclass(frozen=True)
class GuideAction:
    """Bouton d'une étape : ouvre une page (`url`), copie un texte (`copy`) ou lance une commande (`terminal`)."""
    label: str
    kind: str
    value: str


@dataclass(frozen=True)
class GuideStep:
    title: str
    intro: str
    points: tuple[str, ...]  # balisage Pango
    actions: tuple[GuideAction, ...] = ()
    note: str = ""


CONSOLE = "https://console.cloud.google.com"

# Suit https://rclone.org/drive/#making-your-own-client-id
SETUP_GUIDE: tuple[GuideStep, ...] = (
    GuideStep(
        "Avant de commencer",
        "Fila affiche votre Drive comme un dossier du PC grâce à <b>rclone</b>. Google demande pour cela une "
        "autorisation personnelle, gratuite, à créer une seule fois.",
        (
            "Il vous faut un compte Google et un navigateur connecté à ce compte.",
            "Vérifiez que <b>rclone</b> et <b>fuse3</b> sont installés. Sinon, lancez la commande ci-dessous.",
            "Gardez cette fenêtre ouverte à côté du navigateur : chaque étape a ses boutons.",
        ),
        (GuideAction("Copier la commande d'installation", "copy", "sudo apt install rclone fuse3"),),
        "Les noms anglais sont entre parenthèses, car la console Google n'est pas toujours traduite. "
        "Google peut aussi déplacer ou renommer certains boutons.",
    ),
    GuideStep(
        "Créer un projet Google",
        "Le projet contient l'autorisation que Fila utilisera.",
        (
            "Ouvrez <b>Nouveau projet</b> avec le premier bouton.",
            "Donnez-lui un nom, par exemple <b>Fila</b>, puis cliquez sur <b>Créer</b> (Create).",
            "Attendez quelques secondes, puis vérifiez que ce projet est bien sélectionné en haut de la page.",
            "Ouvrez <b>Google Drive API</b> avec le deuxième bouton, puis cliquez sur <b>Activer</b> (Enable).",
        ),
        (
            GuideAction("1. Nouveau projet", "url", f"{CONSOLE}/projectcreate"),
            GuideAction("2. Google Drive API", "url", f"{CONSOLE}/apis/library/drive.googleapis.com"),
        ),
    ),
    GuideStep(
        "Présenter l'application",
        "Google veut savoir quelle application demande l'accès. Ici, c'est la vôtre.",
        (
            "Ouvrez la page ci-dessous, puis cliquez sur <b>Commencer</b> (Get started).",
            "Nom de l'application : <b>Fila</b>. Adresse d'assistance : votre adresse Gmail.",
            "Audience : choisissez <b>Externe</b> (External).",
            "Coordonnées : votre adresse Gmail. Acceptez les conditions, puis cliquez sur <b>Créer</b>.",
            "Menu <b>Accès aux données</b> (Data Access) : cliquez sur <b>Ajouter ou supprimer des niveaux d'accès</b> "
            "(Add or remove scopes), collez l'accès Drive dans le champ de saisie manuelle, en bas, "
            "puis <b>Ajouter au tableau</b>, <b>Mettre à jour</b> et <b>Enregistrer</b>.",
        ),
        (
            GuideAction("Ouvrir la page", "url", f"{CONSOLE}/auth/overview"),
            GuideAction("Copier l'accès Drive", "copy", "https://www.googleapis.com/auth/drive"),
        ),
    ),
    GuideStep(
        "Autoriser votre compte",
        "Sans votre adresse dans la liste, Google refuse la connexion.",
        (
            "Ouvrez le menu <b>Audience</b> avec le bouton ci-dessous.",
            "Sous <b>Utilisateurs tests</b> (Test users), cliquez sur <b>Ajouter</b> (Add users), "
            "saisissez l'adresse Gmail de votre Drive et enregistrez.",
            "Facultatif : cliquez sur <b>Publier l'application</b> (Publish app), puis confirmez. "
            "Si le bouton est grisé, passez à l'étape suivante.",
        ),
        (
            GuideAction("Ouvrir Audience", "url", f"{CONSOLE}/auth/audience"),
            GuideAction("Ouvrir Branding", "url", f"{CONSOLE}/auth/branding"),
        ),
        "Sans publication, tout fonctionne, mais Google coupe l'accès au bout de 7 jours et il faut se reconnecter. "
        "Pour débloquer « Publier », indiquez dans Branding l'adresse d'une page d'accueil et d'une page de confidentialité "
        "(un site GitHub Pages gratuit convient), puis enregistrez.",
    ),
    GuideStep(
        "Obtenir vos identifiants",
        "Ce sont les deux codes que rclone vous demandera à l'étape suivante.",
        (
            "Ouvrez <b>Clients</b> avec le bouton ci-dessous, puis cliquez sur <b>Créer un client</b> (Create client).",
            "Type d'application : <b>Application de bureau</b> (Desktop app). Laissez le nom proposé.",
            "Cliquez sur <b>Créer</b> : l'<b>ID client</b> et le <b>code secret du client</b> s'affichent.",
            "Gardez cette page ouverte, ou téléchargez le fichier JSON : le code secret peut ne plus être visible ensuite.",
        ),
        (GuideAction("Ouvrir Clients", "url", f"{CONSOLE}/auth/clients"),),
        "Le code secret est personnel : ne le partagez pas et ne le publiez pas.",
    ),
    GuideStep(
        "Configurer rclone",
        "Lancez la commande avec le bouton, puis répondez aux questions dans cet ordre :",
        (
            "<tt>n/s/q&gt;</tt>  tapez <b>n</b> (nouvelle connexion)",
            "<tt>name&gt;</tt>  tapez un nom sans espace, par exemple <b>gdrive</b>",
            "<tt>Storage&gt;</tt>  tapez <b>drive</b>",
            "<tt>client_id&gt;</tt>  collez votre <b>ID client</b> (Ctrl+Maj+V dans le terminal)",
            "<tt>client_secret&gt;</tt>  collez votre <b>code secret</b>",
            "<tt>scope&gt;</tt>  tapez <b>1</b> (lire et modifier tous vos fichiers), ou <b>2</b> pour la lecture seule",
            "<tt>service_account_file&gt;</tt>  appuyez sur <b>Entrée</b>",
            "<tt>Edit advanced config?</tt>  tapez <b>n</b>",
            "<tt>Use web browser…?</tt>  tapez <b>y</b> : le navigateur s'ouvre",
        ),
        (
            GuideAction("Lancer rclone config", "terminal", "rclone config"),
            GuideAction("Copier la commande", "copy", "rclone config"),
        ),
    ),
    GuideStep(
        "Donner l'accès et terminer",
        "Le navigateur affiche la demande d'autorisation de votre application.",
        (
            "Choisissez le compte Google de votre Drive.",
            "Google affiche « <b>Google n'a pas validé cette application</b> ». C'est normal : l'application est la "
            "vôtre. Cliquez sur <b>Paramètres avancés</b>, puis sur <b>Accéder à Fila</b>.",
            "Cliquez sur <b>Continuer</b> ou <b>Autoriser</b>. La page affiche <b>Success!</b>.",
            "De retour dans le terminal, <tt>Shared Drive?</tt> : tapez <b>n</b>.",
            "<tt>Keep this remote?</tt> : tapez <b>y</b>, puis <b>q</b> pour quitter.",
            "Cliquez ici sur <b>Vérifier et ouvrir mon Drive</b>.",
        ),
    ),
    GuideStep(
        "En cas de problème",
        "Les blocages les plus fréquents :",
        (
            "<b>Erreur 403 : access_denied</b> : votre adresse manque dans les utilisateurs tests (étape 4).",
            "<b>Google Drive API has not been used</b> : l'API n'est pas activée dans le bon projet (étape 2). "
            "Après l'activation, attendez quelques minutes.",
            "<b>invalid_client</b> : l'ID ou le code secret est mal copié. Relancez <tt>rclone config</tt>, "
            "tapez <b>e</b> et corrigez-les.",
            "<b>invalid_grant</b> ou Drive déconnecté après 7 jours : l'application n'est pas publiée (étape 4). "
            "Pour vous reconnecter : <tt>rclone config reconnect gdrive:</tt>",
            "<b>Le navigateur ne s'ouvre pas</b> : copiez dans le navigateur le lien <tt>http://127.0.0.1:53682/…</tt> "
            "affiché par le terminal.",
        ),
        (GuideAction("Documentation de rclone", "url", "https://rclone.org/drive/"),),
        "Pour retirer l'accès plus tard : myaccount.google.com/connections, puis rclone config, d (Delete remote).",
    ),
)
