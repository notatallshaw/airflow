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
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from functools import cache, partial
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import requests
import tomlkit
from compare_nab_constraints import (
    MODES,
    PLATFORMS,
    get_baseline_file,
    read_project,
    supported_patches,
    supported_versions,
)
from packaging.pylock import Pylock
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from run_generate_constraints import (
    AIRFLOW_ROOT_PATH,
    GENERATED_PROVIDER_DEPENDENCIES_FILE,
    build_pinned_provider_requirements,
    find_newest_version_in_pypi,
    find_pre_release_provider_pins,
    get_provider_releases,
    get_pypi_provider_requirements,
)

if TYPE_CHECKING:
    from packaging.markers import Environment


def cooldown_settings(config: dict) -> dict:
    def cutoff(value: str | bool) -> str | bool:
        # uv uses English durations, while nab uses ISO 8601 day intervals.
        if isinstance(value, str) and (days := re.fullmatch(r"(\d+) days?", value)):
            return f"P{days[1]}D"

        return value

    return {
        "uploaded-prior-to": cutoff(config["exclude-newer"]),
        "packages": {
            name: {"uploaded-prior-to": cutoff(value)}
            for name, value in config["exclude-newer-package"].items()
        },
    }


def prepare_docs_source(output: Path, manifest: dict) -> tuple[Path, str]:
    """Route the docs extra to the wheel and SHA-256 recorded in the Airflow lock."""
    with (AIRFLOW_ROOT_PATH / "uv.lock").open("rb") as file:
        lock = tomllib.load(file)
    theme = next(package for package in lock["package"] if package["name"] == "sphinx-airflow-theme")
    (wheel,) = theme["wheels"]
    docs = manifest["project"]["optional-dependencies"]["docs"]
    position = next(i for i, item in enumerate(docs) if Requirement(item).name == theme["name"])
    if Requirement(docs[position]).url != wheel["url"]:
        raise ValueError("Refresh uv.lock for the documentation theme URL")

    response = requests.get(wheel["url"], timeout=60)
    response.raise_for_status()
    if "sha256:" + hashlib.sha256(response.content).hexdigest() != wheel["hash"]:
        raise ValueError("Documentation theme wheel does not match uv.lock")

    wheelhouse = output / "docs-wheels"
    wheelhouse.mkdir(parents=True, exist_ok=True)
    filename = Path(urlsplit(wheel["url"]).path).name
    (wheelhouse / filename).write_bytes(response.content)
    page = wheelhouse / theme["name"]
    page.mkdir(exist_ok=True)
    digest = wheel["hash"].removeprefix("sha256:")
    (page / "index.html").write_text(
        f'<a href="../{escape(filename)}#sha256={digest}">{escape(filename)}</a>\n', encoding="utf-8"
    )

    # Nab accepts a wheelhouse as a package source. Only this trial copy needs
    # a named requirement in place of the direct URL in Airflow's docs extra.
    declared = Requirement(docs[position])
    pin = Requirement(f"{declared.name}=={theme['version']}")
    pin.extras = declared.extras
    pin.marker = declared.marker
    docs[position] = str(pin)
    project = output / "devel-common"
    project.mkdir(exist_ok=True)
    (project / "pyproject.toml").write_text(tomlkit.dumps(manifest), encoding="utf-8")
    return project, wheelhouse.resolve().as_uri()


def select_released_providers(
    eligible: dict, provider_pins: list[str], providers: dict
) -> tuple[list[str], list[str]]:
    pins = {Requirement(pin).name: pin for pin in provider_pins}
    for provider, metadata in providers.items():
        dist = f"apache-airflow-providers-{provider.replace('.', '-')}"
        if dist in pins and "linux/arm64" in metadata["excluded-platforms"]:
            pins[dist] += "; platform_machine != 'aarch64'"
    roots = [
        "apache-airflow[all]",
        "apache-airflow-core[all]",
        "apache-airflow-task-sdk",
        "apache-airflow-ctl",
        *pins.values(),
    ]
    sources = [".", "airflow-core", "task-sdk", "airflow-ctl"]
    # Unpublished providers come from checkout wheels in the image-based generator.
    sources.extend(
        path
        for path, doc in eligible.items()
        if path.startswith("providers/") and doc["project"]["name"] not in pins
    )
    return roots, sources


def prepare_plans(
    output: Path, baseline: Path, versions: list[str], platforms: list[str], modes: list[str]
) -> Path:
    root = read_project(AIRFLOW_ROOT_PATH)
    uv = root["tool"]["uv"]
    members = {path: read_project(AIRFLOW_ROOT_PATH / path) for path in uv["workspace"]["members"]}
    providers = json.loads(GENERATED_PROVIDER_DEPENDENCIES_FILE.read_text()) if "constraints" in modes else {}
    paths = {path: AIRFLOW_ROOT_PATH / path for path in members}
    wheel_index = None
    if "constraints-source-providers" in modes:
        paths["devel-common"], wheel_index = prepare_docs_source(output.resolve(), members["devel-common"])

    # Compare every Python against the same provider releases, including any
    # release candidates still pinned in that Python's published constraints.
    find_version = partial(find_newest_version_in_pypi, get_releases=cache(get_provider_releases))

    groups = {}
    plans = {}
    inputs = {}
    for python in versions:
        eligible = {
            path: doc
            for path, doc in members.items()
            if python in SpecifierSet(doc["project"].get("requires-python", ""))
        }
        for mode in modes:
            name = f"{mode}-{python.replace('.', '')}"
            settings = cooldown_settings(uv["pip"] if mode == "constraints" else uv)
            sources = list(eligible)
            plan_inputs = {}
            if mode == "constraints":
                previous = get_baseline_file(baseline, mode, python, published=True)
                provider_pins = build_pinned_provider_requirements(
                    python,
                    False,
                    kept_pre_releases=find_pre_release_provider_pins(previous) if previous else {},
                    find_version=find_version,
                )
                groups[name], sources = select_released_providers(eligible, provider_pins, providers)
                # These floors constrain provider dependencies. In particular, TinkerPop
                # is excluded from 3.14, where gremlinpython itself cannot be installed.
                settings["constraints"] = get_pypi_provider_requirements()
            elif mode == "constraints-source-providers":
                settings["indexes"] = [
                    {"name": "pypi", "url": "https://pypi.org/simple/"},
                    {"name": "docs", "url": wheel_index},
                ]
                settings["packages"]["sphinx-airflow-theme"] = {"index": "docs"}
                groups[name] = [doc["project"]["name"] for doc in eligible.values()]
                for path, doc in eligible.items():
                    group = "ci-image" if path == "." else "dev"
                    if group in doc.get("dependency-groups", {}):
                        source = doc["project"]["name"]
                        inputs[source] = {"path": str(paths[path])}
                        plan_inputs[source] = {"groups": [group]}
                # The CI image links both extensions to its system libxml2.
                for package in ("xmlsec", "lxml"):
                    settings["packages"].setdefault(package, {}).update(
                        {"dist-policy": "sdist-only", "metadata-policy": "prefer-wheel"}
                    )
            else:
                groups[name] = ["apache-airflow-core"]

            for path in sources:
                doc = members[path]
                if "version" in doc["project"].get("dynamic", []):
                    # These Hatch versions come from the same Python source on every target.
                    settings["packages"].setdefault(doc["project"]["name"], {}).update(
                        {"build-policy": "build-local", "assume-universal-deps": True}
                    )
            settings.update(
                {
                    "workspace": {"members": [str(paths[path]) for path in sources]},
                    "matrix": {
                        "python": f"=={python}",
                        "platforms": [{"id": platform, "runs-on-libc": "2.36"} for platform in platforms],
                    },
                }
            )
            plans[name] = {
                "groups": [name],
                "inputs": plan_inputs,
                "settings": settings,
                "format": "pylock",
                "output": f"pylock.{name}.toml",
            }

    with (AIRFLOW_ROOT_PATH / "scripts/ci/constraints/nab-package-rules.toml").open("rb") as file:
        policy = tomllib.load(file)

    data = {
        "project": {
            "name": "airflow-constraints-trial",
            "version": "0",
            "requires-python": root["project"]["requires-python"],
        },
        "dependency-groups": groups,
        "tool": {"nab": {**policy, "input-sources": inputs, "plans": plans}},
    }
    output.mkdir(parents=True, exist_ok=True)
    for platform in platforms:
        (output / platform).mkdir(exist_ok=True)
    path = output / "pyproject.toml"
    path.write_text(tomlkit.dumps(data), encoding="utf-8")
    return path


def export_constraints(output: Path, versions: list[str], platforms: list[str], modes: list[str]) -> None:
    # Only the trial environment installs nab. Airflow's scripts tests can
    # exercise manifest and provider selection without installing the resolver.
    from nab_provider.tags import PlatformSpec
    from nab_provider.target import ResolveTarget

    # The image freezes a concrete interpreter. Select that same patch release
    # from the lock, which also covers the other patch ranges for this minor.
    patches = supported_patches()
    for python in versions:
        omitted_bootstrap = {"pip"}
        if tuple(map(int, python.split("."))) < (3, 12):
            omitted_bootstrap.update(("setuptools", "distribute", "wheel"))
        patch = patches[python]
        for mode in modes:
            with (output / f"pylock.{mode}-{python.replace('.', '')}.toml").open("rb") as file:
                lock = Pylock.from_dict(tomllib.load(file))
            for platform in platforms:
                target = ResolveTarget.for_declared(
                    python_version=python,
                    python_full_version=patch,
                    spec=PlatformSpec(platform, runs_on_libc=(2, 36)),
                )
                # A declared CPython target supplies every PEP 508 environment field.
                environment = cast("Environment", dict(target.marker_env))
                selected = lock.select(environment=environment, tags=target.tags.ordered)
                pins = []
                for package, _artifact in selected:
                    # pip freeze omits direct URLs, including the Airflow documentation theme.
                    if package.name in omitted_bootstrap or (
                        mode == "constraints-source-providers" and package.name == "sphinx-airflow-theme"
                    ):
                        continue
                    if package.version is None:
                        raise ValueError(f"No index version for {package.name} on {platform} Python {patch}")

                    pins.append(f"{package.name}=={package.version}\n")
                (output / platform / f"{mode}-{python}.txt").write_text(
                    "".join(sorted(pins)), encoding="utf-8"
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument(
        "--python",
        nargs="+",
        default=supported_versions(read_project(AIRFLOW_ROOT_PATH)["project"]["classifiers"]),
    )
    parser.add_argument("--platform", nargs="+", choices=PLATFORMS, default=PLATFORMS)
    parser.add_argument("--mode", nargs="+", choices=MODES, default=MODES)
    args = parser.parse_args()
    project = prepare_plans(args.output, args.baseline, args.python, args.platform, args.mode)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "nab",
            "lock",
            str(project),
            "--all-plans",
            "--upgrade",
            "--no-emit-workspace",
        ],
        check=True,
    )
    export_constraints(args.output, args.python, args.platform, args.mode)
