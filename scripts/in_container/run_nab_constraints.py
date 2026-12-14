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
# /// script
# requires-python = ">=3.11,<3.12"
# dependencies = [
#   "nab==0.0.34",
#   "packaging>=26.4",
#   "pyyaml>=6.0.4",
#   "requests",
#   "rich>=13.6.0",
#   "rich-click",
#   "tomli-w",
# ]
# [tool.uv.exclude-newer-package]
# # The seven distributions ship together and require the same exact version.
# nab = "2026-12-14T04:00:00Z"
# nab-candidates = "2026-12-14T04:00:00Z"
# nab-index = "2026-12-14T04:00:00Z"
# nab-markersets = "2026-12-14T04:00:00Z"
# nab-project = "2026-12-14T04:00:00Z"
# nab-provider = "2026-12-14T04:00:00Z"
# nab-resolver = "2026-12-14T04:00:00Z"
# ///
"""Generate Airflow constraints for Linux x86-64 and ARM64 without building a CI image."""

from __future__ import annotations

import argparse
import difflib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

import run_generate_constraints as constraints
from packaging.dependency_groups import resolve_dependency_groups
from packaging.utils import canonicalize_name
from run_generate_constraints import AIRFLOW_ROOT_PATH


def get_cutoff(value: str | bool) -> str | bool:
    if isinstance(value, str) and (days := re.fullmatch(r"(\d+) days?", value)):
        return f"P{days[1]}D"

    return value


def get_ci_requirements(members: dict[str, dict]) -> list[str]:
    """Match uv sync --all-packages --group ci-image, including member dev groups."""
    requirements = set()
    for path, member in members.items():
        requirements.add(member["project"]["name"])
        groups = member.get("dependency-groups", {})
        group = "ci-image" if path == "." else "dev"
        if group in groups:
            requirements.update(resolve_dependency_groups(groups, group))

    # pip freeze skips the theme's direct wheel URL. Its sole dependency, sphinx>=7,
    # is already in the same extra.
    requirements.remove("apache-airflow-devel-common[docs]")
    docs = members["devel-common"]["project"]["optional-dependencies"]["docs"]
    requirements.update(req for req in docs if not req.startswith("sphinx-airflow-theme@"))
    return sorted(requirements)


def get_plan_settings(uv: dict, paths: list[str], *, pip: bool = False) -> dict:
    policy = uv["pip"] if pip else {}
    overrides = uv["exclude-newer-package"] | policy.get("exclude-newer-package", {})

    return {
        "workspace": {"members": [str(AIRFLOW_ROOT_PATH / path) for path in paths]},
        "uploaded-prior-to": get_cutoff(policy.get("exclude-newer", uv["exclude-newer"])),
        "packages": {name: {"uploaded-prior-to": get_cutoff(value)} for name, value in overrides.items()},
    }


def get_image_patches() -> dict[str, str]:
    images = AIRFLOW_ROOT_PATH / "dev/breeze/src/airflow_breeze/files/hardened_python_image_digests.json"
    return {
        tag.rsplit(".", 1)[0]: tag.split("-")[0]
        for tag in json.loads(images.read_text())
        if tag.endswith("-debian12-dev")
    }


def build_project(
    python: str, patch: str, baseline: Path | None, output: Path, image_constraints: Path | None = None
) -> dict:
    uv = tomllib.loads((AIRFLOW_ROOT_PATH / "pyproject.toml").read_text())["tool"]["uv"]
    members = {
        path: tomllib.loads((AIRFLOW_ROOT_PATH / path / "pyproject.toml").read_text())
        for path in uv["workspace"]["members"]
    }

    pins = constraints.build_pinned_provider_requirements(
        python,
        allow_pre_releases=False,
        kept_pre_releases=constraints.find_pre_release_provider_pins(baseline / f"constraints-{python}.txt")
        if baseline
        else {},
    )
    published = {pin.partition("==")[0]: pin for pin in pins}
    providers = json.loads(constraints.GENERATED_PROVIDER_DEPENDENCIES_FILE.read_text())
    for name, info in providers.items():
        dist = f"apache-airflow-providers-{name.replace('.', '-')}"
        if dist in published and "linux/arm64" in info["excluded-platforms"]:
            published[dist] += "; platform_machine != 'aarch64'"

    # Breeze builds providers that do not yet have a PyPI release from this checkout.
    sources = [".", "airflow-core", "task-sdk", "airflow-ctl"]
    sources.extend(
        path
        for path, member in members.items()
        if path.startswith("providers/") and member["project"]["name"] not in published
    )
    groups = {
        "constraints-no-providers": ["apache-airflow-core"],
        "constraints-source-providers": get_ci_requirements(members),
        "constraints": [
            "apache-airflow[all]",
            "apache-airflow-core[all]",
            "apache-airflow-task-sdk",
            "apache-airflow-ctl",
            *constraints.get_pypi_constraints(),
            *published.values(),
        ],
    }

    settings = tomllib.loads(Path(__file__).with_name("nab-constraints.toml").read_text())
    settings["matrix"].update({"python": f"=={python}", "python-patches": {python: patch}})
    workspace = get_plan_settings(uv, list(members))

    # The regular push builds the CI image from uv.lock. PyPI providers always resolve afresh.
    if image_constraints is not None:
        workspace["constraints"] = image_constraints.read_text().splitlines()

        # The image also contains installer tools that core itself does not require.
        groups["constraints-no-providers"].append("uv")
        if python != "3.11":
            groups["constraints-no-providers"].extend(["setuptools", "wheel"])

    settings["plans"] = {
        mode: {
            "groups": [mode],
            "format": "requirements-without-hashes",
            "output": str(output / "{platform_id}" / f"{mode}-{{python_version}}.txt"),
            "settings": get_plan_settings(uv, sources, pip=True) if mode == "constraints" else workspace,
        }
        for mode in groups
    }

    return {
        "project": {"name": "airflow-constraints", "version": "0", "requires-python": f"=={python}.*"},
        "dependency-groups": groups,
        "tool": {"nab": settings},
    }


def read_pins(path: Path) -> list[str]:
    # pip freeze preserves the distribution's original case and separators.
    pins = []
    for line in path.read_text().splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            pins.append(f"{canonicalize_name(name)}=={version}\n")
    return sorted(pins)


def write_constraints(source: Path, destination: Path, python: str) -> None:
    # Match the bootstrap packages omitted by pip freeze.
    omitted = {"pip"}
    if python == "3.11":
        omitted.update({"distribute", "setuptools", "wheel"})

    pins = [line for line in read_pins(source) if line.partition("==")[0] not in omitted]
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text("".join(pins))


def compare_constraints(previous: Path, current: Path) -> None:
    before = read_pins(previous) if previous.exists() else []
    sys.stdout.writelines(difflib.unified_diff(before, read_pins(current), str(previous), str(current), n=0))


if __name__ == "__main__":
    # Only the standalone script environment includes the TOML writer.
    import tomli_w

    patches = get_image_patches()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("python", choices=patches, help="Python minor version used by the CI image")
    parser.add_argument(
        "--image-constraints", type=Path, help="Use the frozen CI export for core and source providers"
    )
    parser.add_argument(
        "--compare-with",
        type=Path,
        help="Compare with published constraints and retain their provider candidates",
    )
    args = parser.parse_args()

    if args.compare_with and not args.compare_with.is_dir():
        parser.error(f"Missing constraints directory: {args.compare_with}")

    # Run Breeze's provider metadata script with its required Python 3.11 interpreter.
    subprocess.run(
        [sys.executable, "scripts/ci/prek/update_providers_dependencies.py"],
        cwd=AIRFLOW_ROOT_PATH,
        check=True,
    )

    # Do not mix partial results from a failed plan with an earlier successful run.
    with TemporaryDirectory() as directory:
        work = Path(directory)
        project = build_project(
            args.python, patches[args.python], args.compare_with, work, args.image_constraints
        )
        platforms = [item["id"] for item in project["tool"]["nab"]["matrix"]["platforms"]]
        for platform in platforms:
            (work / platform).mkdir()

        path = work / "pyproject.toml"
        path.write_text(tomli_w.dumps(project))
        subprocess.run(
            [
                sys.executable,
                "-m",
                "nab",
                "lock",
                str(path),
                "--all-plans",
                "--no-emit-workspace",
                "--upgrade",
            ],
            check=True,
        )

        for platform in platforms:
            for mode in project["dependency-groups"]:
                filename = f"{mode}-{args.python}.txt"
                destination = AIRFLOW_ROOT_PATH / "files/nab" / platform / filename
                write_constraints(work / platform / filename, destination, args.python)
                print(f"Wrote {destination}")
                if args.compare_with:
                    compare_constraints(args.compare_with / filename, destination)
