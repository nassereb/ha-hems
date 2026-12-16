"""Build the integration-only Marketplace ZIP in the GitHub release workflow.

Validates metadata, Python/JSON files and brand assets before packaging runtime
files. Local package tests exercise the builder with temporary archives only.
"""

import argparse
import json
import os
from pathlib import Path
import re
import struct
import zipfile

ROOT_MODULES = (
    "__init__.py", "button.py", "config_flow.py", "const.py", "coordinator.py",
    "diagnostics.py", "number.py", "sensor.py", "settings.py", "switch.py",
)
PACKAGES = ("control", "models", "planning", "telemetry", "translations", "brand")


def build(root: Path, destination: Path, tag: str | None = None) -> str:
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    metadata = json.loads((root / "hacs.json").read_text(encoding="utf-8"))
    version = manifest["version"]
    if not isinstance(version, str) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Manifest version must use X.Y.Z format")
    if tag is not None and tag != version:
        raise ValueError(f"Tag {tag!r} must match manifest version {version!r}")
    if manifest["domain"] != "hems":
        raise ValueError("The integration domain must remain hems")
    if metadata.get("filename") != "hems.zip" or metadata.get("zip_release") is not True:
        raise ValueError("Marketplace metadata must install the hems.zip release asset")
    if metadata.get("content_in_root") is not True:
        raise ValueError("Marketplace metadata must match the root integration layout")

    files = [root / name for name in (*ROOT_MODULES, "manifest.json", "strings.json")]
    for package in PACKAGES:
        directory = root / package
        if not directory.is_dir():
            raise ValueError(f"Missing integration directory: {package}")
        if package not in {"translations", "brand"} and not (directory / "__init__.py").is_file():
            raise ValueError(f"Missing package initializer: {package}")
        files.extend(
            path for path in directory.rglob("*")
            if path.is_file() and path.suffix in {".py", ".json", ".png"}
            and not any(part.startswith(".") or part == "__pycache__"
                        for part in path.relative_to(root).parts)
        )
    for path in files:
        if not path.is_file():
            raise ValueError(f"Missing integration file: {path.relative_to(root)}")
        if path.suffix == ".py":
            compile(path.read_text(encoding="utf-8"), str(path), "exec")
        elif path.suffix == ".json":
            json.loads(path.read_text(encoding="utf-8"))
    for name, size in (("icon.png", 256), ("icon@2x.png", 512)):
        path = root / "brand" / name
        if not path.is_file():
            raise ValueError(f"Missing required brand image: {name}")
        header = path.read_bytes()[:33]
        if (
            len(header) != 33
            or header[:8] != b"\x89PNG\r\n\x1a\n"
            or header[12:16] != b"IHDR"
            or struct.unpack(">II", header[16:24]) != (size, size)
        ):
            raise ValueError(f"Brand image {name} must be a {size}x{size} PNG")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.write(path, path.relative_to(root).as_posix())
    return version


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Require this tag to match manifest.json exactly")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    version = build(root, root / "dist" / "hems.zip", args.tag)
    print(f"Built dist/hems.zip for HEMS {version}")
    if output := os.environ.get("GITHUB_OUTPUT"):
        with Path(output).open("a", encoding="utf-8") as handle:
            handle.write(f"version={version}\n")


if __name__ == "__main__":
    main()
