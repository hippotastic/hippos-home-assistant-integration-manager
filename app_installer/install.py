"""Install one approved local app. No network listener, command execution or Git credentials."""

import base64
import ctypes
import hashlib
import hmac
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import sys
import tempfile
from zipfile import ZipFile

_MARKER = ".hippos-integration-manager.json"
_LIMIT = 128 * 1024 * 1024


def install(root: Path, expected_digest: str, stream) -> None:
    """The Supervisor supplies the digest separately from the untrusted input channel."""
    if not re.fullmatch("[0-9a-f]{64}", expected_digest):
        raise ValueError
    wire = bytearray()
    while True:
        line = stream.readline(1024 * 1024 + 2)
        if line == b".\n":
            break
        if not line.endswith(b"\n") or len(wire) > 40 * 1024 * 1024:
            raise ValueError
        wire.extend(base64.b64decode(line[:-1], validate=True))
    if not hmac.compare_digest(hashlib.sha256(wire).hexdigest(), expected_digest):
        raise ValueError

    header, data = wire.split(b"\n", 1)
    job = json.loads(header)
    slug, repo, sha = job["slug"], job["repository"], job["sha"]
    if (not re.fullmatch("[a-z][a-z0-9_-]*", slug) or type(repo) is not int or repo < 1
            or not re.fullmatch("[0-9a-f]{40}", sha)):
        raise ValueError
    target = root / slug
    if target.is_symlink():
        raise ValueError
    if job["previous"] is not None:
        marker = target / _MARKER
        if marker.is_symlink() or not marker.is_file() or not target.is_dir():
            raise ValueError
        if json.loads(marker.read_bytes()) != {"repository": repo, "sha": job["previous"]}:
            raise ValueError
    elif target.exists():
        raise ValueError

    # Supervisor ignores dot directories. Publish the entire tree in a single rename.
    with tempfile.TemporaryDirectory(dir=root, prefix=".hippos-") as tmp:
        staged = Path(tmp) / "app"
        staged.mkdir()
        with ZipFile(BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 5000 or sum(f.file_size for f in members) > _LIMIT:
                raise ValueError
            for member in members:
                name = member.orig_filename
                parts = name.split("/")
                if (any(p in {"", ".", "..", _MARKER, ".git"} for p in parts)
                        or any(c in name for c in "\\:\0")
                        or stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG)
                        or (parts[-1].casefold() in {"config.json", "config.yaml", "config.yml"}
                            and name != "config.json")):
                    raise ValueError
                path = staged.joinpath(*parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, path.open("xb") as dest:
                    shutil.copyfileobj(source, dest)
        manifest = json.loads((staged / "config.json").read_bytes())
        if manifest["slug"] != slug or manifest["version"] != job["version"]:
            raise ValueError
        (staged / _MARKER).write_text(json.dumps({"repository": repo, "sha": sha}))
        # Linux renameat2 with NOREPLACE on first install, EXCHANGE on update.
        # Neither path removes an existing tree before the replacement is ready.
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        if rename(-100, os.fsencode(staged), -100, os.fsencode(target),
                  1 if job["previous"] is None else 2) != 0:
            raise OSError(ctypes.get_errno(), "Cannot publish local app")


if __name__ == "__main__":
    signal.alarm(180)
    try:
        options = json.loads(Path("/data/options.json").read_bytes())
        install(Path("/local_apps"), options["digest"], sys.stdin.buffer)
    except Exception:
        sys.exit("Rejected or incomplete installation. Check the selected app and ownership.")
    print("Package installed.")
