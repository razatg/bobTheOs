"""Give a package the Python libraries it declares, without changing Bob's own environment.

A plugin with a lock (`python: pyproject.toml` and its `uv.lock`) gets an environment of its own with exactly the
locked versions: what its author tested is what runs, and nothing of Bob's is mixed in. Otherwise, libraries Bob
already has are reused read-only and missing ones are installed into a per-package environment. Either way this
happens once, at test time, and the exact versions are recorded.
"""

from __future__ import annotations

import importlib.util
import re
import json
import shutil
import subprocess
import tempfile
import sys
import sysconfig
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kernel.catalog.draft import IMPORT_TO_PIP

PIP_TO_IMPORT = {pip: module for module, pip in IMPORT_TO_PIP.items()}
INSTALL_TIMEOUT_SECONDS = 600


class DependencyError(RuntimeError):
    """Declared libraries could not be installed."""


@dataclass(frozen=True)
class PackageEnvironment:
    python: str
    installed: dict[str, str]  # library -> exact version


Installer = Callable[[Path, list[str]], None]


def base_name(spec: str) -> str:
    """`psycopg[binary]>=3.2` -> `psycopg`: the library a requirement names."""
    return re.split(r"[\[<>=!~;\s]", spec.strip(), maxsplit=1)[0].lower()


def missing_libraries(declared: tuple[str, ...]) -> list[str]:
    return [name for name in declared
            if importlib.util.find_spec(PIP_TO_IMPORT.get(base_name(name), base_name(name)).replace("-", "_")) is None]


def unapproved_libraries(declared: tuple[str, ...], allowed: set[str]) -> list[str]:
    """Libraries a plugin needs that Bob does not ship and that are not on its approved list."""
    return sorted(name for name in missing_libraries(declared) if base_name(name) not in allowed)


def allowed_libraries(approved: set[str] = frozenset()) -> set[str]:
    """Libraries a plugin may install: Bob's list (libraries.yaml) and those the Admin approved."""
    import yaml

    listed = yaml.safe_load(Path(__file__).with_name("libraries.yaml").read_text()).get("allowed") or []
    return {str(name).lower() for name in listed} | {name.lower() for name in approved}


def ensure_environment(package_home: Path, declared: tuple[str, ...], installer: Installer | None = None,
                       allowed: set[str] | None = None, locked: Path | None = None) -> PackageEnvironment:
    """`allowed`: when given, a library Bob does not ship must be on it (so a near-miss name is never installed).
    `locked`: the plugin's folder, when its libraries come from its pyproject.toml; with a uv.lock there, the
    environment is exactly that lock."""
    missing = missing_libraries(declared)
    unknown = unapproved_libraries(declared, allowed) if allowed is not None else []
    if unknown:
        raise DependencyError(f"{', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not on Bob's approved "
                              "library list; ask your Admin to approve it, or use a library Bob already has")
    if locked is not None and (locked / "uv.lock").is_file():
        return _locked_environment(package_home, locked, declared, installer)
    if not missing:
        return PackageEnvironment(python=sys.executable, installed=_versions(sys.executable, list(declared)))
    venv = package_home / ".venv"
    python = venv / "bin" / "python"
    if not python.exists():
        pip_flag = ["--without-pip"] if shutil.which("uv") else []
        subprocess.run([sys.executable, "-m", "venv", *pip_flag, str(venv)], check=True, capture_output=True)
        site = Path(subprocess.check_output([str(python), "-c", "import sysconfig;print(sysconfig.get_paths()['purelib'])"],
                                            text=True).strip())
        (site / "bob-base.pth").write_text(sysconfig.get_paths()["purelib"] + "\n")
    # What it pins holds for the libraries put in its environment and what those bring with them: a pin of a
    # library Bob already has is not put in again, but stops another library pulling in a different version.
    pins = [name for name in declared if "==" in name]
    (installer or (lambda target, names: _uv_install(target, names, pins)))(python, missing)
    return PackageEnvironment(python=str(python), installed=_versions(str(python), list(declared)))


def _locked_environment(package_home: Path, project: Path, declared: tuple[str, ...],
                        installer: Installer | None) -> PackageEnvironment:
    """An environment of the plugin's own with exactly what its uv.lock holds: every library, including those its
    libraries bring in, at the locked version and hash. A lock that no longer matches pyproject.toml is refused."""
    uv = shutil.which("uv")
    if not uv:
        raise DependencyError("installing a plugin's locked libraries needs uv on this machine")
    venv = package_home / ".venv"
    if venv.exists():
        shutil.rmtree(venv)        # nothing left from an earlier install: the lock alone decides
    package_home.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
    python = venv / "bin" / "python"
    requirements = package_home / "locked-requirements.txt"
    try:
        subprocess.run([uv, "export", "--project", str(project), "--locked", "--no-dev", "--no-emit-project",
                        "--no-header", "--format", "requirements-txt", "--output-file", str(requirements)],
                       check=True, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_SECONDS)
    except subprocess.CalledProcessError as exc:
        raise DependencyError("its uv.lock does not match its pyproject.toml (run `uv lock` and release again): "
                              f"{(exc.stderr or '').strip()[-400:]}") from exc
    (installer or _uv_sync)(python, [str(requirements)])
    return PackageEnvironment(python=str(python), installed=_versions(str(python), list(declared)))


def _uv_sync(python: Path, arguments: list[str]) -> None:
    """Make the environment exactly the exported lock: pre-built wheels only, each checked against its hash."""
    command = [shutil.which("uv"), "pip", "sync", "--python", str(python), "--only-binary", ":all:",
               "--require-hashes", *arguments]
    try:
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_SECONDS)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        raise DependencyError(f"could not install its locked libraries: {detail.strip()[-500:]}") from exc


def _uv_install(python: Path, libraries: list[str], pins: list[str] = ()) -> None:
    uv = shutil.which("uv")
    # Pre-built wheels only: an install never runs a library's own setup code.
    command = [uv, "pip", "install", "--only-binary", ":all:", "--python", str(python), *libraries] if uv else \
        [str(python), "-m", "pip", "install", "--only-binary", ":all:", *libraries]
    with tempfile.NamedTemporaryFile("w", suffix=".txt") as constraints:
        if pins:
            constraints.write("\n".join(pins) + "\n")
            constraints.flush()
            command[-len(libraries):-len(libraries)] = ["--constraint", constraints.name]
        try:
            subprocess.run(command, check=True, capture_output=True, text=True, timeout=INSTALL_TIMEOUT_SECONDS)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            detail = getattr(exc, "stderr", "") or str(exc)
            raise DependencyError(f"could not install {', '.join(libraries)}: {detail.strip()[-500:]}") from exc


def _versions(python: str, libraries: list[str]) -> dict[str, str]:
    if not libraries:
        return {}
    script = ("import json,sys,importlib.metadata as m\n"
              "out={}\n"
              "for n in sys.argv[1:]:\n"
              "    try: out[n]=m.version(n)\n"
              "    except m.PackageNotFoundError: out[n]=''\n"
              "print(json.dumps(out))")
    output = subprocess.check_output([python, "-c", script, *sorted({base_name(n) for n in libraries})], text=True)
    return json.loads(output)
