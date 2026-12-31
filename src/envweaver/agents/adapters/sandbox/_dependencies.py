"""Dependency installer executed by the Agent's supervised sandbox Python process."""

import hashlib
import http.client
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

NODE_MAJOR = 22


# Published PyPI wheels, newest supported interpreter floor first. Keep these pins
# independent of the controller's Python and of the sandbox package resolver.
PIP_WHEELS = (
    (
        (3, 10),
        "https://files.pythonhosted.org/packages/81/58/267b69da183283de67d6f1567dca30b7725f556a5a96451a096e426097e4/pip-26.3.1-py3-none-any.whl",
        "5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb",
    ),
    (
        (3, 9),
        "https://files.pythonhosted.org/packages/de/f0/c81e05b613866b76d2d1066490adf1a3dbc4ee9d9c839961c3fc8a6997af/pip-26.0.1-py3-none-any.whl",
        "bdb1b08f4274833d62c1aa29e20907365a2ceb950410df15fc9521bad440122b",
    ),
    (
        (3, 8),
        "https://files.pythonhosted.org/packages/c9/bc/b7db44f5f39f9d0494071bddae6880eb645970366d0a200022a1a93d57f5/pip-25.0.1-py3-none-any.whl",
        "c46efd13b6aa8279f33f2864459c8ce587ea6a1a59ee20de055868d8f7688f7f",
    ),
)


def verify_download(path, checksum):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if "sha256:" + digest.hexdigest() != checksum:
        raise ValueError(f"Download checksum mismatch for {path.name}")


def download(url, target, checksum=None):
    if checksum is not None and os.environ.get("ENVWEAVER_DOWNLOAD_REQUESTS"):
        from _download_client import download as cached_download

        if cached_download(url, checksum, target):
            verify_download(target, checksum)
            return
    # The controller already retries cached downloads. Only retry native transfers here.
    for attempt in range(3):
        print(f"Downloading {url} (attempt {attempt + 1}/3)", flush=True)
        try:
            with urllib.request.urlopen(url, timeout=60) as response, target.open("wb") as stream:
                shutil.copyfileobj(response, stream)
            if checksum is not None:
                verify_download(target, checksum)
            return
        except InterruptedError:
            raise
        except (OSError, http.client.HTTPException, ValueError) as error:
            if attempt == 2 or (
                isinstance(error, urllib.error.HTTPError)
                and error.code < 500 and error.code not in {408, 429}
            ):
                raise
            time.sleep(0.5 * 2**attempt)


def node_ready():
    try:
        result = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=30)
        version = tuple(int(part) for part in result.stdout.strip().lstrip("v").split("."))
        npm = subprocess.run(["npm", "--version"], capture_output=True, timeout=30)
        supported = (
            version >= (22, 19, 0)
            if NODE_MAJOR == 22
            else (24, 16, 0) <= version < (25,) or version >= (26, 1, 0)
        )
        return result.returncode == npm.returncode == 0 and supported
    except (OSError, ValueError):
        return False


def extract_node(bundle, root):
    """Extract members in order, checking links against the current filesystem."""
    destination = root.resolve()
    for member in bundle:
        target = (destination / member.name).resolve()
        if (
            Path(member.name).is_absolute()
            or not target.is_relative_to(destination)
            or not (member.isfile() or member.isdir() or member.issym() or member.islnk())
        ):
            raise RuntimeError("Invalid Node archive path")
        if member.issym() or member.islnk():
            base = target.parent if member.issym() else destination
            link = Path(member.linkname)
            if link.is_absolute() or not (base / link).resolve().is_relative_to(destination):
                raise RuntimeError("Invalid Node archive link")
        member.mode &= 0o755
        # Some sandbox Python builds resolve relative symlinks from the archive
        # root in data_filter. Use the checks above consistently on all versions.
        options = {"filter": "fully_trusted"} if hasattr(tarfile, "data_filter") else {}
        bundle.extract(member, path=root, **options)


def install_node(root):
    if node_ready():
        return
    if list(Path("/lib").glob("ld-musl-*.so*")):
        if not shutil.which("apk"):
            raise RuntimeError("Automatic Node installation on musl requires apk")
        privilege = [] if os.geteuid() == 0 else ["sudo", "-n"]
        subprocess.run(privilege + ["apk", "add", "--no-cache", "nodejs", "npm"], check=True)
    else:
        architecture = {"x86_64": "x64", "aarch64": "arm64"}.get(platform.machine())
        if architecture is None:
            raise RuntimeError(f"Automatic Node installation does not support {platform.machine()}")
        base = f"https://nodejs.org/dist/latest-v{NODE_MAJOR}.x/"
        checksums = root / "SHASUMS256.txt"
        download(base + checksums.name, checksums)
        suffix = f"-linux-{architecture}.tar.gz"
        matches = [
            line.split() for line in checksums.read_text().splitlines() if line.endswith(suffix)
        ]
        if len(matches) != 1:
            raise RuntimeError(f"Cannot identify a Node {NODE_MAJOR} Linux distribution")
        checksum, filename = matches[0]
        if Path(filename).name != filename:
            raise RuntimeError("Invalid Node distribution filename")
        archive = root / filename
        download(base + filename, archive, "sha256:" + checksum)
        with tarfile.open(archive) as bundle:
            extract_node(bundle, root)
        (root / filename.removesuffix(".tar.gz")).rename(root / "node")
        archive.unlink()
    if not node_ready():
        raise RuntimeError(
            f"Automatic installation did not provide a supported Node.js {NODE_MAJOR} and npm"
        )


def pip_wheel(python):
    for minimum, url, digest in PIP_WHEELS:
        if python >= minimum:
            return url, "sha256:" + digest
    raise RuntimeError("Automatic pip installation requires sandbox Python >= 3.8")


def install_pip(root):
    check = [sys.executable, "-m", "pip", "--version"]
    if subprocess.run(check, capture_output=True).returncode == 0:
        return
    url, checksum = pip_wheel(sys.version_info[:2])
    # These pure-Python wheels already have the layout expected on the Agent's
    # private PYTHONPATH. No system installation or second resolver is needed.
    with tempfile.TemporaryDirectory(dir=root) as folder:
        wheel = Path(folder) / url.rsplit("/", 1)[1]
        download(url, wheel, checksum)
        staging = Path(folder) / "pip"
        with zipfile.ZipFile(wheel) as bundle:
            bundle.extractall(staging)
        staging.rename(root / "pip")
    subprocess.run(check, check=True)


if __name__ == "__main__":
    if len(sys.argv) > 3:
        NODE_MAJOR = int(sys.argv[3])
    root = Path(sys.argv[2])
    root.mkdir(parents=True, exist_ok=True)
    {"node": install_node, "pip": install_pip}[sys.argv[1]](root)
