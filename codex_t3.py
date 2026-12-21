"""Use T3's per-account Codex homes. Only T3 owns the shared session layout."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from metadata import codex_identity


class ProfileError(Exception):
    """A safe, user-facing message. Never include the contents of a login file."""


class Busy(ProfileError):
    """Reconfiguring a busy T3 provider can interrupt its running turns."""


Key = tuple[str, str]


@dataclass(frozen=True)
class Profile:
    home: Path
    email: str
    account_id: str
    active: bool

    @property
    def key(self) -> Key:
        return self.email.casefold(), self.account_id


def t3_dir() -> Path:
    return Path(os.environ.get("T3CODE_HOME") or Path.home() / ".t3").expanduser().absolute()


@dataclass
class Settings:
    path: Path
    raw: bytes
    document: dict
    shared: Path
    selected: Path
    directory: Path

    @property
    def config(self):
        return self.document["providerInstances"]["codex"]["config"]

    @classmethod
    def load(cls) -> Settings:
        root = t3_dir()
        path = (root / "userdata/settings.json").resolve()
        try:
            raw = path.read_bytes()
            doc = json.loads(raw)
            provider = doc["providerInstances"]["codex"]
            config = provider["config"]
            if (provider["driver"] != "codex" or config.get("setupMode") == "managed"
                    or not provider.get("enabled", True) or not config.get("enabled", True)):
                raise ProfileError("В T3 нужен включённый провайдер Codex с входом через CLI")
            shared = Path(config.get("homePath") or Path.home() / ".codex").expanduser()
            selected = Path(config.get("shadowHomePath") or shared).expanduser()
        except (KeyError, TypeError, ValueError, OSError, AttributeError) as exc:
            raise ProfileError("Не удалось прочитать настройки Codex в T3") from exc
        directory = root / "limits/codex"
        if (not shared.is_absolute() or not selected.is_absolute()
                or directory.resolve().is_relative_to(shared.resolve())
                or shared.resolve().is_relative_to(directory.resolve())):
            raise ProfileError("Нужны отдельные абсолютные пути профилей Codex в T3")
        return cls(path, raw, doc, shared, selected, directory)

    def profiles(self) -> list[Profile]:
        homes = [self.shared, *sorted(self.directory.glob("profile-*"))]
        if self.selected not in homes:
            raise ProfileError("В T3 выбран внешний профиль Codex. Его настройки оставлены без изменений")
        found = []
        for home in homes:
            if home != self.shared and (home.is_symlink() or (home / "auth.json").is_symlink()):
                continue
            info = codex_identity(home, require_login=True)
            if info:
                found.append(Profile(home, info["email"], info["account_id"], home == self.selected))
        return found

    def require_idle(self) -> None:
        # T3 retires the previous provider on a settings change. Consult only
        # the indexed run states, without reading any messages or thread data.
        db = t3_dir() / "userdata/statev2.sqlite"
        try:
            with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                count = conn.execute(
                    "SELECT count(*) FROM orchestration_v2_projection_runs "
                    "WHERE coalesce(provider_instance_id, provider)='codex' AND status IN "
                    "('preparing', 'queued', 'starting', 'running', 'waiting')"
                ).fetchone()[0]
        except sqlite3.Error as exc:
            raise ProfileError("Не удалось проверить занятые диалоги Codex в T3") from exc
        if count:
            raise Busy(f"Codex выполняет запросы ({count})")

    def check_home(self, home: Path) -> None:
        if home == self.shared:
            return
        # T3 links shared entries when activating a shadow home. It cannot
        # replace a real history file left by a standalone CLI in that home.
        private = {"auth.json", "auth.lock", "log", "memories", "tmp", ".DS_Store", ".sqlite-maintenance.lock"}
        shared = {"sessions", "archived_sessions", "sqlite", "shell_snapshots", "worktrees",
                  "skills", "plugins", "cache", "logs", "mcp-oauth-locks", "thread-writer-locks"}
        shared.update(path.name for path in self.shared.iterdir())
        for name in shared - private:
            if name.startswith("models_cache.") and name.endswith(".json"):
                continue
            entry = home / name
            if not entry.is_symlink() and entry.exists():
                raise ProfileError(f"В профиле есть отдельный файл или папка {name}. T3 не переключён")


def profiles() -> list[Profile]:
    """Read-only screens still work when T3 is not installed or configured."""
    try:
        return Settings.load().profiles()
    except (OSError, ProfileError):
        return []


@contextmanager
def locked_settings():
    settings = Settings.load()
    settings.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (settings.directory / ".switch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ProfileError("Другой экземпляр limits уже меняет профиль") from exc
        yield Settings.load()


def add(cancel: Event | None = None) -> Profile:
    """Let the CLI create a new login. No existing login is used or replaced."""
    settings = Settings.load()
    settings.profiles()  # reject unsupported setups before opening a browser
    settings.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    binary = settings.config.get("binaryPath") or shutil.which("codex")
    if not binary:
        raise ProfileError("Не найден Codex CLI")
    # CLI startup can create unrelated files which would clash with the
    # history links that T3 creates in an account-specific home.
    with tempfile.TemporaryDirectory(dir=settings.directory, prefix=".login-") as tmp:
        home = Path(tmp)
        env = dict(os.environ, CODEX_HOME=tmp)
        for name in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "CODEX_AUTH_JSON"):
            env.pop(name, None)
        with subprocess.Popen(
            [os.path.expanduser(binary), "-c", 'cli_auth_credentials_store="file"',
             "-c", 'forced_login_method="chatgpt"', "login"],
            cwd=tmp, env=env, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as process:
            try:
                deadline = time.monotonic() + 300
                while True:
                    try:
                        process.wait(timeout=0.2 if cancel else 300)
                        break
                    except subprocess.TimeoutExpired:
                        if cancel and cancel.is_set():
                            raise ProfileError("Вход в Codex отменён") from None
                        if time.monotonic() >= deadline:
                            raise ProfileError("Истекло время входа в Codex. Нажми + для новой попытки") from None
            finally:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                        try:
                            process.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            os.killpg(process.pid, signal.SIGKILL)
        if cancel and cancel.is_set():
            raise ProfileError("Вход в Codex отменён")
        auth = home / "auth.json"
        info = None if process.returncode or auth.is_symlink() else codex_identity(home, require_login=True)
        if not info:
            raise ProfileError("Вход в Codex не завершён. Нажми + для новой попытки")
        key = info["email"].casefold(), info["account_id"]
        auth.chmod(0o600)
        with locked_settings() as current:
            if any(p.key == key for p in current.profiles()):
                raise ProfileError(f"{info['email']} уже есть. Выбери другой аккаунт в браузере")
            dest = Path(tempfile.mkdtemp(dir=settings.directory, prefix="profile-"))
            os.replace(auth, dest / "auth.json")
        return Profile(dest, info["email"], info["account_id"], False)


def switch(key: Key, expected: Key | None) -> Profile:
    """Commit only the shadow-home setting, after rechecking identity and active runs."""
    with locked_settings() as settings:
        known = settings.profiles()
        targets = [p for p in known if p.key == key]
        if len(targets) != 1:
            raise ProfileError("Профиль Codex изменился. Обнови список и выбери его снова")
        target = targets[0]
        if target.active:
            return target
        if next((p.key for p in known if p.active), None) != expected:
            raise ProfileError("Вход T3 изменился. Обнови список и выбери аккаунт снова")
        settings.require_idle()
        settings.check_home(target.home)
        if target.home == settings.shared:
            settings.config.pop("shadowHomePath", None)
        else:
            settings.config["shadowHomePath"] = str(target.home)
        updated = json.dumps(settings.document, ensure_ascii=False, indent=2) + "\n"
        with tempfile.NamedTemporaryFile("w", dir=settings.path.parent, delete=False) as out:
            staged = Path(out.name)
            try:
                out.write(updated)
                out.flush()
                os.fsync(out.fileno())
                settings.require_idle()
                if settings.path.read_bytes() != settings.raw:
                    raise ProfileError("Настройки T3 изменились. Повтори переключение")
                os.replace(staged, settings.path)
            finally:
                staged.unlink(missing_ok=True)
        return target
