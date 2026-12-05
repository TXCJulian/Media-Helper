"""Collect installed Python package license metadata and texts for the image."""

from __future__ import annotations

import csv
import platform
import re
import shutil
import sys
import sysconfig
from email.parser import Parser
from pathlib import Path


# LICENSE, LICENCE, COPYING, NOTICE, optionally followed by a suffix such as
# ".txt", "-MIT", "_BSD" (LICENSE-APACHE, LICENCE.md, COPYING.LESSER, ...).
LICENSE_NAME = re.compile(r"(?i)^(licen[cs]e|copying|notice)([._-]|$)")
# Source modules such as license.py or notice_utils.py are code, not notices.
CODE_SUFFIXES = {".py", ".pyc", ".pyi", ".pyd", ".so", ".dll", ".dylib", ".c", ".h"}
# Longer License header values (often a full license text) are written to a file.
MAX_INLINE_LICENSE = 120


def safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._") or "package"


def is_license_file(path: Path) -> bool:
    return bool(LICENSE_NAME.match(path.name)) and path.suffix.lower() not in CODE_SUFFIXES


def copy_python_runtime_license(destination: Path) -> str:
    """Copy CPython's own license; the interpreter is not a dpkg or pip package."""
    version = platform.python_version()
    source = Path(sysconfig.get_path("stdlib")) / "LICENSE.txt"
    if not source.is_file():
        raise SystemExit(f"CPython license not found at {source}")
    runtime_dir = destination / f"CPython-{safe_name(version)}"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, runtime_dir / "LICENSE.txt")
    return f"- **CPython {version}** (interpreter) — PSF-2.0; license text copied to `{runtime_dir.name}/`."


def main(destination: Path) -> None:
    roots = [Path(path) for path in sys.path if path and Path(path).is_dir()]
    distributions: dict[tuple[str, str], tuple[str, list[Path]]] = {}

    for root in roots:
        for metadata_file in root.glob("*.dist-info/METADATA"):
            metadata = Parser().parsestr(metadata_file.read_text(encoding="utf-8", errors="replace"))
            name = metadata.get("Name", metadata_file.parent.name)
            version = metadata.get("Version", "unknown")
            license_text = metadata.get("License-Expression") or metadata.get("License") or "not declared"
            candidates: list[Path] = []

            record = metadata_file.parent / "RECORD"
            if record.is_file():
                try:
                    with record.open(newline="", encoding="utf-8", errors="replace") as stream:
                        for row in csv.reader(stream):
                            if not row:
                                continue
                            relative = Path(row[0])
                            if is_license_file(relative):
                                candidate = (root / relative).resolve()
                                if candidate.is_file() and candidate.is_relative_to(root.resolve()):
                                    candidates.append(candidate)
                except (OSError, csv.Error):
                    pass

            for candidate in (metadata_file.parent / "licenses").glob("**/*"):
                if candidate.is_file():
                    candidates.append(candidate)

            distributions[(name, version)] = (license_text, sorted(set(candidates)))

    destination.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Installed Python packages",
        "",
        "Generated from installed package metadata during image build.",
        "",
        copy_python_runtime_license(destination),
    ]
    for (name, version), (license_text, files) in sorted(distributions.items(), key=lambda item: item[0][0].lower()):
        package_dir = destination / f"{safe_name(name)}-{safe_name(version)}"
        declared = " ".join(license_text.split())
        if "\n" in license_text.strip() or len(declared) > MAX_INLINE_LICENSE:
            # A full license text in the License header would break the Markdown list.
            package_dir.mkdir(parents=True, exist_ok=True)
            (package_dir / "METADATA-License.txt").write_text(license_text.strip() + "\n", encoding="utf-8")
            declared = f"see `{package_dir.name}/METADATA-License.txt` (from the METADATA License field)"
        if files:
            package_dir.mkdir(parents=True, exist_ok=True)
            for index, source in enumerate(files, start=1):
                filename = safe_name(source.name)
                if (package_dir / filename).exists():
                    filename = f"{index}-{filename}"
                shutil.copyfile(source, package_dir / filename)
            file_note = "; license text copied to `" + package_dir.name + "/`"
        else:
            file_note = "; no license text file found in the installed distribution"
        lines.append(f"- **{name} {version}** — {declared}{file_note}.")

    (destination / "PACKAGE-LICENSES.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: collect_licenses.py DESTINATION")
    main(Path(sys.argv[1]))
