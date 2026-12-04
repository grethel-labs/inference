"""What changes on a host: packages, the user, systemd. Downloads and files are in
`inference.files`, shared with the container.
"""

from __future__ import annotations

import os
import pwd
import shutil
import subprocess
import sys
from pathlib import Path

from inference import certs
from inference.config import Config
from inference.files import fetch as fetch
from inference.files import install_engine as _install_engine
from inference.files import link as link
from inference.files import run as run
from inference.files import say as say
from inference.files import sha256 as sha256
from inference.files import write as write
from inference.render import USER, Paths

PACKAGES = {
    "vulkan": ["libvulkan1", "mesa-vulkan-drivers"],
    "rocm": [],
    "cuda": [],
    "cpu": [],
}
COMMON_PACKAGES = ["ca-certificates", "libgomp1", "nftables", "openssl"]
# Only with "malware_scan": "on". The distribution's own; clamav-freshclam's service
# keeps the signatures in /var/lib/clamav current (inference/malware.py).
SCAN_PACKAGES = ["clamav", "clamav-freshclam"]
TOOL = Path(__file__).resolve().parents[1]


def engine_folder(config: Config, paths: Paths) -> Path:
    e = config.engine
    return paths.engines / f"{e.build}-{e.backend}-{e.arch}-{e.sha256[:12]}"


def install_engine(config: Config, paths: Paths) -> Path:
    return _install_engine(config.engine.url, config.engine.sha256, engine_folder(config, paths))


def packages(config: Config) -> None:
    wanted = COMMON_PACKAGES + PACKAGES[config.engine.backend] + (SCAN_PACKAGES if config.malware_scan else [])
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


def names(config: Config) -> list[str]:
    """The names the certificate is for: the configured ones and this machine itself."""
    own = [] if config.host in ("0.0.0.0", "::") else [config.host]
    return [*config.names, *own, "localhost", "127.0.0.1"]


def certificate(config: Config, paths: Paths, renew: bool = False) -> list[str]:
    """The authority and the server certificate; see `certs.ensure`."""
    return certs.ensure(paths.tls, names(config), renew=renew)


def install_tool(paths: Paths) -> bool:
    """A copy of this program where the renewal timer finds it, whatever happens to the
    folder it was started from. Returns whether it changed.
    """
    wanted = {
        p.relative_to(TOOL): p.read_bytes()
        for p in [TOOL / "bin/service", *sorted((TOOL / "inference").glob("*.py")),
                  *sorted((TOOL / "templates").glob("*.j*"))]  # the reviewed chat templates, with their index
    }
    have = {
        p.relative_to(paths.tool): p.read_bytes()
        for p in paths.tool.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    }
    if have == wanted:
        return False
    shutil.rmtree(paths.tool, ignore_errors=True)
    for name, content in wanted.items():
        target = paths.tool / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        target.chmod(0o755 if name.parts[0] == "bin" else 0o644)
    return True


def systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run("systemctl", *args, check=check)
