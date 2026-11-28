#!/usr/bin/env python3
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
"""Compare the trial's per-target pins with a published or image-generated constraints set."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from collections.abc import Iterable
from pathlib import Path
from platform import machine

from packaging.pylock import Pylock
from packaging.requirements import Requirement
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

AIRFLOW_ROOT_PATH = Path(__file__).resolve().parents[2]
MODES = ("constraints-no-providers", "constraints-source-providers", "constraints")
PLATFORMS = ("linux_x86_64", "linux_aarch64")


def supported_versions(classifiers: Iterable[str]) -> list[str]:
    return [
        match[1]
        for item in classifiers
        if (match := re.fullmatch(r"Programming Language :: Python :: (3\.\d+)", item))
    ]


def read_project(directory: Path) -> dict:
    with (directory / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)


def supported_patches() -> dict[str, str]:
    """Map each supported Python minor to the patch used in its Debian 12 image."""
    images = AIRFLOW_ROOT_PATH / "dev/breeze/src/airflow_breeze/files/hardened_python_image_digests.json"
    patches = [
        tag.split("-", 1)[0] for tag in json.loads(images.read_text()) if tag.endswith("-debian12-dev")
    ]
    result = {}
    for minor in supported_versions(read_project(AIRFLOW_ROOT_PATH)["project"]["classifiers"]):
        (patch,) = [version for version in patches if version.rsplit(".", 1)[0] == minor]
        result[minor] = patch
    return result


def read_pins(path: Path) -> dict[NormalizedName, Version]:
    pins = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        requirement = Requirement(line)
        specs = list(requirement.specifier)
        if (
            len(specs) != 1
            or specs[0].operator != "=="
            or requirement.extras
            or requirement.marker
            or requirement.url
        ):
            raise ValueError(f"Expected an unconditional pin in {path}: {line}")

        name = canonicalize_name(requirement.name)
        if name in pins:
            raise ValueError(f"Duplicate pin for {name} in {path}")

        pins[name] = Version(specs[0].version)
    if not pins:
        raise ValueError(f"No pins in {path}")

    return pins


def get_baseline_file(directory: Path, mode: str, python: str, *, published: bool) -> Path | None:
    path = directory / f"{mode}-{python}.txt"
    if path.is_file():
        return path
    # A newly supported Python has no published history. A same-run artifact,
    # or a baseline branch without any files of this mode, must be present.
    if published and any(directory.glob(f"{mode}-3.[0-9]*.txt")):
        return None

    raise FileNotFoundError(path)


def compare(
    trial: Path, baseline: Path, output: Path, versions: list[str], *, published: bool = False
) -> None:
    output.mkdir(parents=True, exist_ok=True)
    downgrades: list[str] = []
    summary = [
        "| Linux target | Python | Constraints | Same | Changed | Added | Removed |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: |",
    ]
    for python in versions:
        for mode in MODES:
            filename = f"{mode}-{python}.txt"
            reference = get_baseline_file(baseline, mode, python, published=published)
            expected = read_pins(reference) if reference else {}
            for platform in PLATFORMS:
                actual = read_pins(trial / platform / filename)
                shared = actual.keys() & expected.keys()
                changed = sum(actual[name] != expected[name] for name in shared)
                if mode == "constraints":
                    downgrades.extend(
                        f"{platform} Python {python}: {name} {expected[name]} -> {actual[name]}"
                        for name in sorted(shared)
                        if name.startswith("apache-airflow-providers-")
                        and not expected[name].is_prerelease
                        and actual[name] < expected[name]
                    )
                summary.append(
                    f"| {platform} | {python} | {mode} | {len(shared) - changed} | {changed} | "
                    f"{len(actual.keys() - expected.keys())} | {len(expected.keys() - actual.keys())} |"
                )
                changes = ["Package\tBaseline\tTrial\n"]
                for name in sorted(actual.keys() | expected.keys()):
                    if actual.get(name) != expected.get(name):
                        changes.append(f"{name}\t{expected.get(name, '')}\t{actual.get(name, '')}\n")
                (output / f"{platform}-{filename}.tsv").write_text("".join(changes), encoding="utf-8")

    if downgrades:
        summary.extend(["", "Released provider downgrades", "", *(f"- {item}" for item in downgrades)])

    (output / "summary.md").write_text("\n".join(summary) + "\n", encoding="utf-8")
    if downgrades:
        raise ValueError("Released providers would be downgraded:\n" + "\n".join(downgrades))


def check_native_selection(trial: Path) -> None:
    """Let packaging select installable artifacts with this runner's actual markers and wheel tags."""
    minor = f"{sys.version_info.major}.{sys.version_info.minor}"
    target = f"linux_{machine()}"
    for mode in MODES:
        with (trial / f"pylock.{mode}-{minor.replace('.', '')}.toml").open("rb") as file:
            lock = Pylock.from_dict(tomllib.load(file))
        selected = {package.name: package.version for package, _ in lock.select()}
        pins = read_pins(trial / target / f"{mode}-{minor}.txt")
        if any(selected.get(name) != version for name, version in pins.items()):
            raise ValueError(f"The {mode} pins differ from the native {target} Python {minor} selection")

        excluded = {"pip"}
        if sys.version_info < (3, 12):
            excluded.update(("wheel", "setuptools", "distribute"))
        if mode == "constraints-source-providers":
            excluded.add("sphinx-airflow-theme")
        missing = selected.keys() - pins.keys() - excluded
        if missing:
            raise ValueError(f"Missing {mode} pins on {target}: {sorted(missing)}")

        print(f"{target} Python {minor}: selected {len(selected)} artifacts for {mode}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trial", required=True, type=Path)
    parser.add_argument("--published", action="store_true")
    parser.add_argument("--check-native", action="store_true")
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--output", type=Path)
    options = parser.parse_args()
    if options.check_native:
        check_native_selection(options.trial)
    elif options.baseline and options.output:
        compare(
            options.trial,
            options.baseline,
            options.output,
            list(supported_patches()),
            published=options.published,
        )
    else:
        parser.error("choose --check-native or supply both --baseline and --output")
