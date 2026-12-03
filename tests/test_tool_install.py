import hashlib
import io
import json
import tarfile
from argparse import Namespace
from unittest.mock import patch

import pytest

from extensions.tool_install import install


def sha(data):
    return hashlib.sha256(data).hexdigest()


def layer(path, entries):
    with tarfile.open(path, "w:gz") as archive:
        for name, payload in entries.items():
            entry = tarfile.TarInfo(name)
            if payload is None:
                entry.type = tarfile.SYMTYPE
                entry.linkname = "/bin/false"
                archive.addfile(entry)
            else:
                entry.size = len(payload)
                archive.addfile(entry, io.BytesIO(payload))


def args(**values):
    return Namespace(
        **{
            "name": "builder",
            "source": "https://example.test/builder.tar.gz",
            "member": "release/bin/builder",
            "source_sha256": None,
            "sha256": None,
            **values,
        }
    )


def test_archive_install_verifies_hash_and_repairs_cache(tmp_path):
    archive = tmp_path / "release"
    layer(archive, {"release/bin/builder": b"verified"})
    options = args(source_sha256=sha(archive.read_bytes()), sha256=sha(b"verified"))

    def fetch(url, destination):
        destination.write_bytes(archive.read_bytes())

    cache = tmp_path / "cache"
    with patch("extensions.tool_install._download", side_effect=fetch) as download:
        executable = install(options, cache)
        assert executable.read_bytes() == b"verified"
        assert executable.stat().st_mode & 0o111
        assert install(options, cache) == executable
        assert download.call_count == 1
        executable.write_bytes(b"corrupt")
        assert install(options, cache).read_bytes() == b"verified"
        assert download.call_count == 2


def test_bad_archive_checksum_leaves_no_executable(tmp_path):
    options = args(source_sha256="0" * 64)
    with (
        patch("extensions.tool_install._download", side_effect=lambda _, p: p.write_bytes(b"bad")),
        pytest.raises(ValueError, match="SHA-256"),
    ):
        install(options, tmp_path)
    assert not list(tmp_path.rglob("builder"))


@pytest.mark.parametrize(
    ("upper", "expected"),
    [
        ({"usr/bin/builder": b"new"}, b"new"),
        ({"usr/bin/.wh.builder": b""}, None),
        ({"usr/.wh.bin": b""}, None),
        ({"usr/bin/.wh..wh..opq": b""}, None),
        ({"usr/bin": None}, None),
    ],
)
def test_oci_extracts_one_file_from_effective_layers(tmp_path, upper, expected):
    def copy_image(image, destination):
        assert image == options.source
        digests = []
        for entries in ({"usr/bin/builder": b"old"}, upper):
            blob = destination / "layer"
            layer(blob, entries)
            digest = sha(blob.read_bytes())
            blob.rename(destination / digest)
            digests.append({"digest": f"sha256:{digest}"})
        (destination / "manifest.json").write_text(json.dumps({"layers": digests}))

    options = args(
        source=f"registry.example.test/project/tool@sha256:{'a' * 64}", member="/usr/bin/builder"
    )
    with patch("extensions.tool_install._copy_image", side_effect=copy_image):
        if expected is None:
            with pytest.raises(ValueError, match="image member"):
                install(options, tmp_path)
        else:
            assert install(options, tmp_path).read_bytes() == expected


def test_refuses_mutable_sources_and_traversal(tmp_path):
    with pytest.raises(ValueError, match="digest"):
        install(args(source="registry.example.test/project/tool:latest"), tmp_path)
    with pytest.raises(ValueError, match="member"):
        install(args(member="../builder", source_sha256="a" * 64), tmp_path)


def test_resolve_image_returns_a_pinned_reference():
    from extensions.tool_install import resolve_image

    image = "registry.example.test:5000/project/tool:v1"
    digest = "a" * 64
    with patch(
        "extensions.tool_install.subprocess.check_output", return_value=f"sha256:{digest}\n"
    ) as inspect:
        assert resolve_image(image) == f"registry.example.test:5000/project/tool@sha256:{digest}"
        argv = inspect.call_args.args[0]
        assert argv[:2] == ["skopeo", "inspect"]
        assert "--no-creds" in argv and "--tls-verify=true" in argv
        assert argv[-1] == f"docker://{image}"
    with pytest.raises(ValueError, match="tag"):
        resolve_image("example.test/project/tool")
