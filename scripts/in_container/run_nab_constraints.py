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
from packaging.dependency_groups import resolve_dependency_groups
from packaging.markers import Marker
from packaging.pylock import Pylock
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import Tag
from packaging.version import Version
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


MODES = ("constraints-no-providers", "constraints-source-providers", "constraints")
PLATFORMS = ("linux_x86_64", "linux_aarch64")


def read_project(directory: Path) -> dict:
    with (directory / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)


def supported_patches() -> dict[str, str]:
    """Map each supported Python minor to the patch used in its Debian 12 image."""
    images = AIRFLOW_ROOT_PATH / "dev/breeze/src/airflow_breeze/files/hardened_python_image_digests.json"
    patches = sorted(
        Version(tag.split("-", 1)[0])
        for tag in json.loads(images.read_text())
        if tag.endswith("-debian12-dev")
    )
    return {f"{v.major}.{v.minor}": str(v) for v in patches}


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
    project = output / ".inputs" / "devel-common"
    project.mkdir(parents=True, exist_ok=True)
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


def ci_requirements(members: dict, versions: list[str]) -> list[str]:
    """Select the workspace packages and the groups installed in the CI image."""
    selections: dict[str, set[str]] = {}
    for path, doc in members.items():
        project = doc["project"]
        group = "ci-image" if path == "." else "dev"
        groups = doc.get("dependency-groups", {})
        roots = [project["name"]]
        if group in groups:
            roots.extend(resolve_dependency_groups(groups, group))
        supported = SpecifierSet(project.get("requires-python", ""))
        eligible = {version for version in versions if version in supported}
        if eligible:
            for root in roots:
                selections.setdefault(root, set()).update(eligible)

    requirements = []
    for root, eligible in sorted(selections.items()):
        req = Requirement(root)
        if eligible != set(versions):
            marker = " or ".join(f'python_version == "{v}"' for v in sorted(eligible))
            req.marker = Marker(f"({req.marker}) and ({marker})" if req.marker else marker)
        requirements.append(str(req))
    return requirements


def prepare_plans(output: Path, baseline: Path, versions: list[str]) -> Path:
    root = read_project(AIRFLOW_ROOT_PATH)
    uv = root["tool"]["uv"]
    members = {path: read_project(AIRFLOW_ROOT_PATH / path) for path in uv["workspace"]["members"]}
    providers = json.loads(GENERATED_PROVIDER_DEPENDENCIES_FILE.read_text())
    paths = {path: AIRFLOW_ROOT_PATH / path for path in members}
    paths["devel-common"], wheel_index = prepare_docs_source(output.resolve(), members["devel-common"])

    # Compare every Python against the same provider releases, including any
    # release candidates still pinned in that Python's published constraints.
    find_version = partial(find_newest_version_in_pypi, get_releases=cache(get_provider_releases))

    groups = {"ci": ci_requirements(members, versions), "core": ["apache-airflow-core"]}
    plans = {}
    for python in versions:
        eligible = {
            path: doc
            for path, doc in members.items()
            if python in SpecifierSet(doc["project"].get("requires-python", ""))
        }
        for mode in MODES:
            name = f"{mode}-{python.replace('.', '')}"
            settings = cooldown_settings(uv["pip"] if mode == "constraints" else uv)
            sources = list(eligible)
            group = name
            if mode == "constraints":
                previous = baseline / f"constraints-{python}.txt"
                provider_pins = build_pinned_provider_requirements(
                    python,
                    False,
                    kept_pre_releases=find_pre_release_provider_pins(previous),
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
                group = "ci"
                # The CI image links both extensions to its system libxml2.
                for package in ("xmlsec", "lxml"):
                    settings["packages"].setdefault(package, {}).update(
                        {"dist-policy": "sdist-only", "metadata-policy": "prefer-wheel"}
                    )
            else:
                group = "core"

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
                        "platforms": [{"id": platform, "runs-on-libc": "2.36"} for platform in PLATFORMS],
                    },
                }
            )
            plans[name] = {
                "groups": [group],
                "settings": settings,
                "format": "pylock",
                "output": f"../pylock.{name}.toml",
            }

    settings = dict(plans[f"constraints-source-providers-{versions[0].replace('.', '')}"]["settings"])
    settings["workspace"] = {"members": [str(path) for path in paths.values()]}
    settings["matrix"] = {**settings["matrix"], "python": f">={versions[0]},<={versions[-1]}"}
    plans["ci"] = {"groups": ["ci"], "settings": settings, "format": "uv", "output": "../uv.lock"}

    with (AIRFLOW_ROOT_PATH / "scripts/ci/constraints/nab-package-rules.toml").open("rb") as file:
        policy = tomllib.load(file)

    data = {
        "project": {
            "name": "airflow-constraints-trial",
            "version": "0",
            "requires-python": root["project"]["requires-python"],
        },
        "dependency-groups": groups,
        "tool": {"nab": {**policy, "plans": plans}, "uv": {"workspace": {"members": []}}},
    }
    output.mkdir(parents=True, exist_ok=True)
    for platform in PLATFORMS:
        (output / platform).mkdir(exist_ok=True)
    work = output / ".inputs"
    work.mkdir(exist_ok=True)
    # uv discovers its lock beside the virtual project it will install.
    consumer = {
        "project": {**data["project"], "dependencies": groups["ci"]},
        "tool": {"uv": data["tool"]["uv"]},
    }
    (output / "pyproject.toml").write_text(tomlkit.dumps(consumer), encoding="utf-8")

    path = work / "pyproject.toml"
    path.write_text(tomlkit.dumps(data), encoding="utf-8")
    return path


def export_constraints(output: Path, patches: dict[str, str]) -> None:
    # Only the trial environment installs nab. Airflow's scripts tests can
    # exercise manifest and provider selection without installing the resolver.
    from nab_provider.tags import PlatformSpec
    from nab_provider.target import ResolveTarget

    # The image freezes a concrete interpreter. Select that same patch release
    # from the lock, which also covers the other patch ranges for this minor.
    for python, patch in patches.items():
        omitted_bootstrap = {"pip"}
        if tuple(map(int, python.split("."))) < (3, 12):
            omitted_bootstrap.update(("setuptools", "distribute", "wheel"))
        for mode in MODES:
            lockfile = output / f"pylock.{mode}-{python.replace('.', '')}.toml"
            with lockfile.open("rb") as file:
                lock = Pylock.from_dict(tomllib.load(file))
            for platform in PLATFORMS:
                target = ResolveTarget.for_declared(
                    python_version=python,
                    python_full_version=patch,
                    spec=PlatformSpec(platform, runs_on_libc=(2, 36)),
                )
                # A declared CPython target supplies every PEP 508 environment field.
                environment = cast("Environment", dict(target.marker_env))
                # Installed nab wheels carry their own copy of packaging's Tag class.
                tags = [Tag(t.interpreter, t.abi, t.platform) for t in target.tags.ordered]
                selected = lock.select(environment=environment, tags=tags)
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
                header = f"# Generated file for CPython {patch} on {platform} from {lockfile.name}\n"
                (output / platform / f"{mode}-{python}.txt").write_text(
                    header + "".join(sorted(pins)), encoding="utf-8"
                )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    args = parser.parse_args()
    patches = supported_patches()
    project = prepare_plans(args.output, args.baseline, list(patches))
    subprocess.run(
        [
            sys.executable,
            "-m",
            "nab",
            "lock",
            str(project.relative_to(args.output)),
            "--all-plans",
            "--upgrade",
            "--no-emit-workspace",
        ],
        cwd=args.output,
        check=True,
    )
    export_constraints(args.output, patches)
