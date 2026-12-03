"""Install one pinned build executable inside a Sadoc recipe sandbox."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

_SHA256 = re.compile(r"[0-9a-f]{64}")
_IMAGE_REPOSITORY = r"[a-z0-9][a-z0-9.-]*(?::[0-9]+)?/[a-z0-9_./-]+"
_IMAGE = re.compile(rf"{_IMAGE_REPOSITORY}@sha256:{_SHA256.pattern}")
_TAGGED_IMAGE = re.compile(rf"({_IMAGE_REPOSITORY}):[a-zA-Z0-9_][a-zA-Z0-9_.-]{{0,127}}")
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.+-]*")
_MAX_TOOL_BYTES = 256 * 1024**2


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _download(url, destination):
    subprocess.run(
        [
            "curl",
            "--disable",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--fail",
            "--silent",
            "--show-error",
            "--location",
            "--max-time",
            "300",
            "--max-filesize",
            str(1024**3),
            "--output",
            str(destination),
            "--",
            url,
        ],
        stdout=sys.stderr,
        check=True,
    )


def _copy_image(image, destination):
    subprocess.run(
        [
            "skopeo",
            "copy",
            "--src-no-creds",
            "--src-tls-verify=true",
            "--dest-decompress",
            f"docker://{image}",
            f"dir:{destination}",
        ],
        stdout=sys.stderr,
        check=True,
        timeout=600,
    )


def resolve_image(reference):
    match = _TAGGED_IMAGE.fullmatch(reference)
    if not match:
        raise ValueError("expected a fully qualified OCI image with an explicit tag")
    digest = subprocess.check_output(
        [
            "skopeo",
            "inspect",
            "--no-creds",
            "--tls-verify=true",
            "--no-tags",
            "--format",
            "{{.Digest}}",
            f"docker://{reference}",
        ],
        text=True,
        timeout=120,
    ).strip()
    resolved = f"{match[1]}@{digest}"
    if not _IMAGE.fullmatch(resolved):
        raise ValueError("registry did not return a SHA-256 image digest")
    return resolved


def _copy_member(stream, destination, size):
    if not 0 < size <= _MAX_TOOL_BYTES:
        raise ValueError(f"executable must be between 1 and {_MAX_TOOL_BYTES} bytes")
    with stream, destination.open("wb") as target:
        shutil.copyfileobj(stream, target)


def _tar_member(blob, member, destination, *, image_layer=False):
    """Return whether this tar provides the member. Stop at an OCI deletion."""
    with tarfile.open(blob) as archive:
        # Match POSIX paths without extracting the archive or following any links.
        entries = {PurePosixPath(entry.name): entry for entry in archive}
        if image_layer:
            for parent in member.parents:
                entry = entries.get(parent)
                if entry is not None and not entry.isdir():
                    raise ValueError(f"image member {member} has a non-directory parent")
        if entry := entries.get(member):
            if not entry.isreg():
                raise ValueError(f"member {member} must be a regular file")
            _copy_member(archive.extractfile(entry), destination, entry.size)
            return True
        if image_layer:
            for path in (member, *member.parents):
                if (
                    path.parent / f".wh.{path.name}" in entries
                    or path.parent / ".wh..wh..opq" in entries
                ):
                    raise ValueError(f"image member {member} was removed by an upper layer")
    return False


def _extract_image(directory, member, destination):
    manifest = json.loads((directory / "manifest.json").read_bytes())
    for descriptor in reversed(manifest["layers"]):
        algorithm, _, checksum = descriptor["digest"].partition(":")
        if algorithm != "sha256" or not _SHA256.fullmatch(checksum):
            raise ValueError("OCI layer must use a SHA-256 digest")
        blob = directory / checksum
        if _tar_member(blob, member, destination, image_layer=True):
            return
    raise ValueError(f"image member {member} is missing")


def _extract_release(archive, member, destination):
    if member is None:
        _copy_member(archive.open("rb"), destination, archive.stat().st_size)
        return
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as release:
            entry = release.getinfo(str(member))
            kind = stat.S_IFMT(entry.external_attr >> 16)
            if entry.is_dir() or kind not in (0, stat.S_IFREG):
                raise ValueError(f"member {member} must be a regular file")
            _copy_member(release.open(entry), destination, entry.file_size)
    elif not _tar_member(archive, member, destination):
        raise ValueError(f"archive member {member} is missing")


def install(args, cache):
    if not _NAME.fullmatch(args.name):
        raise ValueError("expected an executable name without directories")
    for checksum in (args.sha256, args.source_sha256):
        if checksum is not None and not _SHA256.fullmatch(checksum):
            raise ValueError("expected a lowercase hexadecimal SHA-256")
    url = urlsplit(args.source)
    image = bool(_IMAGE.fullmatch(args.source))
    if image:
        if not args.member or not args.member.startswith("/") or args.source_sha256 is not None:
            raise ValueError("an OCI source requires an absolute --member and uses its own digest")
    elif url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError(
            "expected a public HTTPS release URL or an OCI image with a SHA-256 digest"
        )
    elif args.source_sha256 is None:
        raise ValueError("a release URL requires --source-sha256")

    member = None
    if args.member is not None:
        member = PurePosixPath(args.member.lstrip("/") if image else args.member)
        if member.is_absolute() or ".." in member.parts or not member.parts:
            raise ValueError("expected a member path within the source")

    root = cache.resolve() / "tool-artifacts"
    root.mkdir(parents=True, exist_ok=True)
    checksum = args.sha256
    if checksum:
        cached = root / checksum / args.name
        if (
            not cached.is_symlink()
            and cached.is_file()
            and os.access(cached, os.X_OK)
            and _digest(cached) == checksum
        ):
            return cached

    with TemporaryDirectory(prefix=".install-", dir=root) as temp:
        staging = Path(temp)
        executable = staging / "executable"
        if image:
            image_directory = staging / "image"
            image_directory.mkdir()
            _copy_image(args.source, image_directory)
            _extract_image(image_directory, member, executable)
        else:
            archive = staging / "release"
            _download(args.source, archive)
            if _digest(archive) != args.source_sha256:
                raise ValueError("release SHA-256 does not match --source-sha256")
            _extract_release(archive, member, executable)

        actual = _digest(executable)
        if checksum and checksum != actual:
            raise ValueError("executable SHA-256 does not match --sha256")
        target = root / actual / args.name
        target.parent.mkdir(exist_ok=True)
        executable.chmod(0o755)
        executable.replace(target)
        return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", help="Name of the installed executable")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", help="HTTPS release URL or digest-pinned OCI image")
    mode.add_argument(
        "--resolve-image", help="Resolve a public OCI image tag to a digest-pinned reference"
    )
    parser.add_argument("--member", help="Path to one regular file in the release archive or image")
    parser.add_argument("--source-sha256", help="Required checksum for an HTTPS release")
    parser.add_argument("--sha256", help="Executable checksum, required for cache reuse")
    args = parser.parse_args()
    if args.source is not None and not args.name:
        parser.error("--source requires --name")
    try:
        result = (
            resolve_image(args.resolve_image)
            if args.resolve_image is not None
            else install(args, Path(os.environ["SADOC_TOOL_CACHE"]))
        )
    except (
        OSError,
        ValueError,
        KeyError,
        tarfile.TarError,
        zipfile.BadZipFile,
        subprocess.SubprocessError,
    ) as exc:
        parser.exit(1, f"tool installer: {exc}\n")
    print(result)


if __name__ == "__main__":
    main()
