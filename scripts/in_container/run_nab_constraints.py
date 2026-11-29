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

import hashlib
import json
import subprocess
import sys
import tomllib
from html import escape
from pathlib import Path
from platform import machine, python_version
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import requests
import tomlkit
from compile_nab_requirements import cooldown_settings, read_project
from packaging.dependency_groups import resolve_dependency_groups
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from run_generate_constraints import (
    AIRFLOW_ROOT_PATH,
    GENERATED_PROVIDER_DEPENDENCIES_FILE,
    build_pinned_provider_requirements,
    find_pre_release_provider_pins,
    get_locally_build_distribution_specs,
    get_pypi_provider_requirements,
)

if TYPE_CHECKING:
    from run_generate_constraints import ConfigParams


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

    # Nab accepts a wheelhouse as a package source. Only the temporary manifest needs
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


def ci_requirements(members: dict) -> list[str]:
    """Collect the workspace roots and development groups used in this image."""
    requirements: set[str] = set()
    for path, document in members.items():
        requirements.add(document["project"]["name"])
        groups = document.get("dependency-groups", {})
        group = "ci-image" if path == "." else "dev"
        if group in groups:
            requirements.update(resolve_dependency_groups(groups, group))
    return sorted(requirements)


def prepare_plan(output: Path, config: ConfigParams) -> Path:
    python = config.python
    mode = config.airflow_constraints_mode
    root = read_project(AIRFLOW_ROOT_PATH)
    uv = root["tool"]["uv"]
    members = {path: read_project(AIRFLOW_ROOT_PATH / path) for path in uv["workspace"]["members"]}
    eligible = {
        path: doc
        for path, doc in members.items()
        if python in SpecifierSet(doc["project"].get("requires-python", ""))
    }
    sources = {path: AIRFLOW_ROOT_PATH / path for path in eligible}
    settings = cooldown_settings(uv["pip"] if mode == "constraints" else uv)

    if mode == "constraints":
        pins = build_pinned_provider_requirements(
            python,
            config.allow_pre_releases,
            kept_pre_releases=find_pre_release_provider_pins(config.latest_constraints_file),
            fail_on_pending_candidates=config.fail_on_pending_provider_candidates,
        )
        providers = json.loads(GENERATED_PROVIDER_DEPENDENCIES_FILE.read_text())
        requirements, selected = select_released_providers(eligible, pins, providers)
        staged = {Requirement(spec).name for spec in get_locally_build_distribution_specs()}
        # For an unpublished provider only a wheel staged by Breeze can supply its version.
        sources = {
            path: sources[path]
            for path in selected
            if not path.startswith("providers/") or eligible[path]["project"]["name"] in staged
        }
        settings["constraints"] = get_pypi_provider_requirements()
        group = f"constraints-{python.replace('.', '')}"
    elif mode == "constraints-source-providers":
        sources["devel-common"], wheel_index = prepare_docs_source(output, eligible["devel-common"])
        requirements = ci_requirements(eligible)
        settings["indexes"] = [
            {"name": "pypi", "url": "https://pypi.org/simple/"},
            {"name": "docs", "url": wheel_index},
        ]
        settings["packages"]["sphinx-airflow-theme"] = {"index": "docs"}
        # The CI image links both extensions to system libxml2.
        for name in ("xmlsec", "lxml"):
            settings["packages"].setdefault(name, {}).update(
                {"dist-policy": "sdist-only", "metadata-policy": "prefer-wheel"}
            )
        group = "ci"
    else:
        requirements = ["apache-airflow-core"]
        group = "core"

    for path in sources:
        project = eligible[path]["project"]
        if "version" in project.get("dynamic", []):
            settings["packages"].setdefault(project["name"], {}).update(
                {"build-policy": "build-local", "assume-universal-deps": True}
            )
    settings["workspace"] = {"members": [str(path) for path in sources.values()]}
    settings["matrix"] = {
        "python": f"=={python}",
        "python-patches": {python: python_version()},
        "platforms": [{"id": f"linux_{machine()}", "runs-on-libc": "2.36"}],
    }
    with (AIRFLOW_ROOT_PATH / "scripts/ci/constraints/nab-package-rules.toml").open("rb") as file:
        policy = tomllib.load(file)
    plan = {
        "groups": [group],
        "settings": settings,
        "format": "requirements-without-hashes",
        "output": "requirements.txt",
    }
    manifest = {
        "project": {
            "name": "airflow-constraints",
            "version": "0",
            "requires-python": root["project"]["requires-python"],
        },
        "dependency-groups": {group: requirements},
        "tool": {"nab": {**policy, "plans": {mode: plan}}},
    }
    output.mkdir(parents=True, exist_ok=True)
    project_file = output / "pyproject.toml"
    project_file.write_text(tomlkit.dumps(manifest), encoding="utf-8")
    return project_file


def freeze_omissions(python: str, mode: str) -> set[str]:
    omitted = {"pip"}
    if tuple(map(int, python.split("."))) < (3, 12):
        omitted.update(("setuptools", "distribute", "wheel"))
    if mode == "constraints-source-providers":
        # pip freeze omits the documentation theme installed from a direct URL.
        omitted.add("sphinx-airflow-theme")
    return omitted


def resolve_breeze_constraints(config: ConfigParams) -> None:
    """Write the selected image's pins into Breeze's ordinary constraints artifact."""
    python = config.python
    mode = config.airflow_constraints_mode
    omitted = freeze_omissions(python, mode)
    with TemporaryDirectory() as temp:
        output = Path(temp)
        project = prepare_plan(output, config)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "nab",
                "lock",
                project.name,
                "--plan",
                mode,
                "--upgrade",
                "--no-emit-workspace",
            ],
            cwd=output,
            check=True,
        )
        pins = [
            line
            for line in (output / "requirements.txt").read_text(encoding="utf-8").splitlines(keepends=True)
            if line.partition("==")[0] not in omitted
        ]

    config.current_constraints_file.write_text(config.constraints_header + "".join(pins), encoding="utf-8")
