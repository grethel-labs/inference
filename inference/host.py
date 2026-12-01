"""What changes on the machine: downloads (checked), files, the user, systemd."""

from __future__ import annotations

import hashlib
import os
import pwd
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

from inference.config import Config, File
from inference.render import USER, Paths

PACKAGES = {
    "vulkan": ["libvulkan1", "mesa-vulkan-drivers"],
    "rocm": [],
    "cuda": [],
    "cpu": [],
}
COMMON_PACKAGES = ["ca-certificates", "libgomp1", "nftables", "openssl"]


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(8 * 1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def fetch(file: File, target: Path) -> None:
    """Download to `target`, resuming a partial one, and keep it only if its checksum
    matches. A file already there is checked once (then remembered by name and size).
    """
    marker = target.with_name(target.name + ".verified")
    if target.exists() and target.stat().st_size == file.size:
        if marker.exists() or sha256(target) == file.sha256:
            marker.touch()
            return
        say(f"{target.name} does not match its checksum; downloading again")
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    if have > file.size:
        part.unlink()
        have = 0
    if have < file.size:
        say(f"downloading {file.url} ({(file.size - have) / 1e9:.1f} GB)")
        request = urllib.request.Request(file.url, headers={"user-agent": "inference-service"})
        if have:
            request.add_header("range", f"bytes={have}-")
        with urllib.request.urlopen(request, timeout=60) as source:  # noqa: S310 - https checked
            mode = "ab" if have and source.status == 206 else "wb"
            with part.open(mode) as out:
                shutil.copyfileobj(source, out, 8 * 1024 * 1024)
    if part.stat().st_size != file.size or sha256(part) != file.sha256:
        part.unlink()
        raise RuntimeError(f"{file.url} does not match the configured size and checksum")
    part.replace(target)
    marker.touch()


def engine_folder(config: Config, paths: Paths) -> Path:
    e = config.engine
    return paths.engines / f"{e.build}-{e.backend}-{e.arch}-{e.sha256[:12]}"


def install_engine(config: Config, paths: Paths) -> Path:
    folder = engine_folder(config, paths)
    if (folder / "llama-server").exists():
        return folder
    paths.engines.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=paths.engines) as tmp:
        archive = Path(tmp) / "engine.tar.gz"
        say(f"downloading {config.engine.url}")
        with urllib.request.urlopen(config.engine.url, timeout=60) as source:  # noqa: S310
            with archive.open("wb") as out:
                shutil.copyfileobj(source, out, 1024 * 1024)
        if sha256(archive) != config.engine.sha256:
            raise RuntimeError("the engine does not match its configured checksum")
        unpacked = Path(tmp) / "unpacked"
        with tarfile.open(archive) as tar:
            tar.extractall(unpacked, filter="data")  # refuses links and paths leading out
        found = next(unpacked.rglob("llama-server"), None)
        if found is None:
            raise RuntimeError("the engine archive has no llama-server")
        os.rename(found.parent, folder)
    folder.chmod(0o755)
    return folder


def link(target: Path, name: Path) -> bool:
    if name.is_symlink() and os.readlink(name) == str(target):
        return False
    part = name.with_name(f".{name.name}.new")
    part.unlink(missing_ok=True)
    part.symlink_to(target)
    os.replace(part, name)
    return True


def write(path: Path, text: str, mode: int = 0o644) -> bool:
    """Write if different; returns whether it changed."""
    if path.exists() and path.read_text(encoding="utf-8") == text:
        path.chmod(mode)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f".{path.name}.part")
    part.write_text(text, encoding="utf-8")
    part.chmod(mode)
    part.replace(path)
    return True


def run(*argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, check=check, capture_output=True, text=True)


def packages(config: Config) -> None:
    wanted = COMMON_PACKAGES + PACKAGES[config.engine.backend]
    missing = [p for p in wanted if run("dpkg", "-s", p, check=False).returncode != 0]
    if missing:
        say(f"installing {', '.join(missing)}")
        env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
        subprocess.run(["apt-get", "update", "-q"], check=True, env=env, stdout=sys.stderr)
        subprocess.run(
            ["apt-get", "install", "-y", "-q", "--no-install-recommends", *missing],
            check=True,
            env=env,
            stdout=sys.stderr,
        )


def user() -> int:
    try:
        return pwd.getpwnam(USER).pw_uid
    except KeyError:
        run("useradd", "--system", "--home-dir", "/var/lib/inference", "--shell", "/usr/sbin/nologin", USER)
        return pwd.getpwnam(USER).pw_uid


def gpu_groups(devices: tuple[str, ...] = ("/dev/kfd", "/dev/dri")) -> list[str]:
    """The groups that own the GPU's device files. In a container they are often not
    called `render`: whatever the host passed through decides.
    """
    import grp

    found: list[str] = []
    for top in map(Path, devices):
        files = sorted(top.glob("renderD*")) if top.is_dir() else [top]
        for file in files:
            try:
                name = grp.getgrgid(file.stat().st_gid).gr_name
            except (OSError, KeyError):
                continue
            if name != "root" and name not in found:
                found.append(name)
    return found or ["render", "video"]


def certificate(config: Config, paths: Paths) -> bool:
    """A self-signed certificate for the configured names (and this machine itself);
    kept as long as the names stay the same.
    """
    import ipaddress

    entries = []
    own = [] if config.host in ("0.0.0.0", "::") else [config.host]
    for name in [*config.names, *own, "localhost", "127.0.0.1"]:
        try:
            entries.append(f"IP:{ipaddress.ip_address(name)}")
        except ValueError:
            entries.append(f"DNS:{name}")
    wanted = ",".join(dict.fromkeys(entries))
    stamp = paths.etc / "tls.names"
    if paths.cert.exists() and paths.key.exists() and stamp.exists() and stamp.read_text() == wanted:
        return False
    paths.etc.mkdir(parents=True, exist_ok=True)
    old = os.umask(0o077)
    try:
        run(
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-days", "825", "-subj", "/CN=inference",
            "-addext", f"subjectAltName={wanted}",
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "extendedKeyUsage=serverAuth",
            "-keyout", str(paths.key), "-out", str(paths.cert),
        )  # fmt: skip
    finally:
        os.umask(old)
    paths.cert.chmod(0o644)
    stamp.write_text(wanted)
    return True


def systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run("systemctl", *args, check=check)
