"""Transmission locale de la session Claude, sans fichier ni secret dans l'environnement."""
from contextlib import contextmanager
import fcntl
import glob
import json
import math
import os
import subprocess
import sys
import time
import uuid


class SessionUnavailable(RuntimeError):
    pass


CURSOR_READER_HOME = "cursor-home"
CURSOR_READER_LINK = "cursor-home.link"
# Verrou tenu par le processus lecteur pendant toute sa vie (descripteur transmis) : libre,
# le lecteur est mort, sa session oubliée peut être retirée (`sweep_cursor_readers`).
CURSOR_READER_LOCK = ".potato-reader.lock"


def _remove_reader_session(home: str, link: str | None) -> None:
    path = os.path.join(home, ".cursor", "auth.json")
    if os.path.lexists(path):
        os.unlink(path)
    if link and link.startswith("/private/tmp/potato-cursor-") and os.path.islink(link):
        os.unlink(link)


def sweep_cursor_readers() -> None:
    """Sessions de lecteurs Cursor que ni la fin du processus ni un arrêt n'ont retirées
    (Potato tué, arrêt non confirmé) : retirées dès que leur verrou est libre. Un lien sans
    verrou (lancements d'avant ce mécanisme) n'est jamais touché."""
    # /private/tmp est partagé : seuls les liens de cet utilisateur, vers un HOME de lecteur
    # privé à lui, sans lien symbolique en chemin ; une entrée suspecte est ignorée.
    for link in glob.glob("/private/tmp/potato-cursor-*"):
        try:
            if not _own_reader_home(link):
                continue
            home = os.path.realpath(link)
            descriptor = os.open(os.path.join(home, CURSOR_READER_LOCK),
                                 os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(descriptor)
            continue  # lecteur encore vivant
        try:
            _remove_reader_session(home, link)
        except OSError:
            pass
        finally:
            os.close(descriptor)


def _own_reader_home(link: str) -> bool:
    """Lien de cet utilisateur vers un `cursor-home` 0700 à lui, dont `.cursor`, la
    session et le verrou sont de vrais fichiers (jamais suivis s'ils sont des liens)."""
    import stat

    uid = os.getuid()
    entry = os.lstat(link)
    if not stat.S_ISLNK(entry.st_mode) or entry.st_uid != uid:
        return False
    home = os.path.realpath(link)
    if os.path.basename(home) != CURSOR_READER_HOME:
        return False
    info = os.lstat(home)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        return False
    for name in (".cursor", os.path.join(".cursor", "auth.json"), CURSOR_READER_LOCK):
        path = os.path.join(home, name)
        if os.path.lexists(path):
            item = os.lstat(path)
            if stat.S_ISLNK(item.st_mode) or item.st_uid != uid:
                return False
    return os.path.isfile(os.path.join(home, CURSOR_READER_LOCK))


def cursor_reader_config(temp_dir, home, link) -> dict:
    """Configuration du CLI d'un lecteur : aucun outil ne lit le HOME jetable ni le
    dossier du lancement (session, journaux), sous leurs chemins réel et court."""
    roots = dict.fromkeys(os.path.realpath(path) for path in (
        os.path.dirname(os.path.dirname(temp_dir)), home))  # <log>/environment/tmp
    roots = [*roots, link]
    deny = [rule for root in roots for rule in (f"Read({root})", f"Read({root}/**)")]
    return {"version": 1, "permissions": {"allow": [], "deny": deny}}


def finish_cursor_reader(temp_dir) -> None:
    """Fin d'un lecteur Cursor : sa session enregistrée et le lien court sont retirés."""
    home = os.path.join(temp_dir, CURSOR_READER_HOME)
    record = os.path.join(temp_dir, CURSOR_READER_LINK)
    link = None
    if os.path.isfile(record):
        with open(record, encoding="utf-8") as stream:
            link = stream.read().strip()
    _remove_reader_session(home, link)
    if os.path.isfile(record):
        os.unlink(record)


def cursor_session_token():
    """Jeton de session Cursor lu par Potato, hors confinement ; rien d'autre du trousseau."""
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-a", "cursor-user", "-s",
             "cursor-access-token", "-w"], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        raise SessionUnavailable("Session Cursor inaccessible au trousseau.") from None
    token = result.stdout.strip()
    if result.returncode or not token or len(token) > 8192 or "\n" in token:
        raise SessionUnavailable("Session Cursor absente : lance `cursor-agent login`.")
    return token


@contextmanager
def isolated_session(profile, environment, *, isolated):
    adapter = profile.get("adapter")
    if isolated and adapter == "cursor" and sys.platform == "darwin":
        # Lecteur Cursor confiné : ni trousseau (services refusés) ni ~/.cursor
        # inscriptible. HOME jetable dans le dossier temporaire du run, session
        # transmise par l'environnement du seul client (mode ask : aucune commande).
        # Le CLI refuse un dossier de données de plus de 83 caractères et se replie
        # sur /tmp/.cursor, interdit : HOME est un lien court vers ce dossier.
        #
        # Réel (2 nov.) : le CLI retire CURSOR_AUTH_TOKEN de l'environnement de ses
        # processus enfants ; celui qui exécute les outils cherchait alors la session
        # enregistrée, dans le trousseau (refusé) : NOT_LOGGED_IN, puis « Tool failed »
        # pour chaque lecture. Magasin fichier du CLI (`AGENT_CLI_CREDENTIAL_STORE=file`) :
        # la session va dans `<HOME>/.cursor/auth.json`, dans ce HOME jetable du run, et
        # en est retirée à la fin du processus (`finish_cursor_reader`). Le trousseau
        # reste fermé.
        sweep_cursor_readers()
        home = os.path.join(environment["TMPDIR"], CURSOR_READER_HOME)
        os.makedirs(home, mode=0o700, exist_ok=True)
        lock = os.open(os.path.join(home, CURSOR_READER_LOCK), os.O_RDONLY | os.O_CREAT, 0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        link = os.path.join("/private/tmp", f"potato-cursor-{uuid.uuid4().hex[:16]}")
        token = cursor_session_token()
        os.symlink(home, link)
        # Le confinement laisse ce HOME lisible (le client y lit sa session) : les outils
        # du modèle, eux, n'y lisent rien (règles `deny` du CLI, qui ne visent que les
        # appels d'outils). Réel (2 nov.) : sans elles, Grok lisait un témoin posé à côté
        # de `auth.json`.
        os.makedirs(os.path.join(home, ".cursor"), mode=0o700, exist_ok=True)
        with open(os.path.join(home, ".cursor", "cli-config.json"), "w",
                  encoding="utf-8") as config:
            json.dump(cursor_reader_config(environment["TMPDIR"], home, link), config)
        with open(os.path.join(environment["TMPDIR"], CURSOR_READER_LINK), "w",
                  encoding="utf-8") as record:
            record.write(link)
        try:
            # Le descripteur du verrou suit le processus (pass_fds) ; la copie de Potato
            # est fermée au retour du lancement.
            yield dict(environment, HOME=link, CURSOR_AUTH_TOKEN=token,
                       AGENT_CLI_CREDENTIAL_STORE="file"), (lock,)
        finally:
            os.close(lock)
        return
    # Seul le client Claude isolé sur macOS a besoin du relais du trousseau.
    if not isolated or adapter != "claude" or sys.platform != "darwin":
        yield environment, ()
        return
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-a", environment["USER"],
             "-w", "-s", "Claude Code-credentials"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
        if result.returncode:
            raise ValueError()
        session = json.loads(result.stdout)["claudeAiOauth"]
        token = session["accessToken"]
        expires = float(session["expiresAt"])
        # Aucun renouvellement automatique : un jeton expiré demande une reconnexion.
        if (not isinstance(token, str) or not token or len(token.encode()) > 4096
                or "\n" in token or "\r" in token
                or not math.isfinite(expires) or expires <= time.time() * 1000):
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise SessionUnavailable("Session Claude absente, expirée ou inaccessible au trousseau.") from None
    read_fd, write_fd = os.pipe()
    try:
        # Le CLI lit ce descripteur documenté par son implémentation installée.
        # Seul son numéro est transmis ; ni jeton de renouvellement, ni fichier copié.
        os.write(write_fd, token.encode())
        os.close(write_fd)
        write_fd = None
        env = dict(environment, CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR=str(read_fd))
        yield env, (read_fd,)
    finally:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
