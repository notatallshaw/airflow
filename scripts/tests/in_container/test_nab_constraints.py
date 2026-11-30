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
import tomllib
from unittest.mock import Mock

import pytest
import requests
import run_nab_constraints
from packaging.requirements import Requirement
from run_generate_constraints import ConfigParams
from run_nab_constraints import ci_requirements, cooldown_settings, select_released_providers


def test_ci_roots_select_the_root_ci_group_and_keep_member_dependency_markers():
    members = {
        ".": {"project": {"name": "root"}, "dependency-groups": {"ci-image": ["test-runner"]}},
        "provider": {
            "project": {"name": "provider"},
            "dependency-groups": {"dev": ['helper; sys_platform == "linux"']},
        },
    }
    roots = {req.name: req for req in map(Requirement, ci_requirements(members))}

    assert set(roots) == {"root", "test-runner", "provider", "helper"}
    assert roots["helper"].marker.evaluate({"sys_platform": "linux"})
    assert not roots["helper"].marker.evaluate({"sys_platform": "win32"})


def test_breeze_resolves_only_the_requested_image(tmp_path, monkeypatch):
    monkeypatch.setattr(run_nab_constraints, "machine", lambda: "aarch64")
    monkeypatch.setattr(run_nab_constraints, "python_version", lambda: "3.11.18")
    config = ConfigParams(
        airflow_constraints_mode="constraints-no-providers",
        allow_pre_releases=False,
        constraints_github_repository="apache/airflow",
        default_constraints_branch="constraints-main",
        fail_on_pending_provider_candidates=False,
        github_actions=False,
        python="3.11",
    )

    project = run_nab_constraints.prepare_plan(tmp_path / "output", config)
    with project.open("rb") as file:
        plans = tomllib.load(file)["tool"]["nab"]["plans"]

    assert list(plans) == ["constraints-no-providers"]
    plan = plans["constraints-no-providers"]
    assert plan["format"] == "requirements-without-hashes"
    assert plan["groups"] == ["core"]
    assert plan["settings"]["matrix"] == {
        "python": "==3.11",
        "python-patches": {"3.11": "3.11.18"},
        "platforms": [{"id": "linux_aarch64", "runs-on-libc": "2.36"}],
    }


def test_cooldown_keeps_package_exceptions():
    settings = cooldown_settings(
        {
            "exclude-newer": "4 days",
            "exclude-newer-package": {"pip": False, "example": "7 days", "reviewed": "2026-10-29T00:00:00Z"},
        }
    )

    assert settings == {
        "uploaded-prior-to": "P4D",
        "packages": {
            "pip": {"uploaded-prior-to": False},
            "example": {"uploaded-prior-to": "P7D"},
            "reviewed": {"uploaded-prior-to": "2026-10-29T00:00:00Z"},
        },
    }


def test_published_provider_selection_keeps_unreleased_sources_and_platform_exclusions():
    name = "apache-airflow-providers-"
    members = {
        "providers/ibm/db2": {"project": {"name": name + "ibm-db2"}},
        "providers/new": {"project": {"name": name + "new"}},
    }
    roots, sources = select_released_providers(
        members, [name + "ibm-db2==2.0"], {"ibm.db2": {"excluded-platforms": ["linux/arm64"]}}
    )

    assert name + "ibm-db2==2.0; platform_machine != 'aarch64'" in roots
    assert "providers/ibm/db2" not in sources
    assert "providers/new" in sources


@pytest.mark.parametrize("valid_digest", [False, True])
def test_docs_wheel_requires_the_locked_digest(tmp_path, monkeypatch, valid_digest):
    url = "https://airflow.apache.org/theme/sphinx_airflow_theme-1-py3-none-any.whl"
    content = b"locked wheel bytes"
    digest = hashlib.sha256(content if valid_digest else b"other bytes").hexdigest()
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "sphinx-airflow-theme"\nversion = "1"\n'
        f'[[package.wheels]]\nurl = "{url}"\nhash = "sha256:{digest}"\n'
    )
    response = Mock(spec=requests.Response)
    response.content = content
    monkeypatch.setattr(run_nab_constraints, "AIRFLOW_ROOT_PATH", tmp_path)
    monkeypatch.setattr(requests, "get", lambda url, timeout: response)
    manifest = {
        "project": {
            "optional-dependencies": {
                "docs": [f"sphinx-airflow-theme[dev] @ {url} ; python_version >= '3.11'"]
            }
        }
    }
    output = tmp_path / "output"

    if not valid_digest:
        with pytest.raises(ValueError, match="does not match"):
            run_nab_constraints.prepare_docs_source(output, manifest)
        assert not output.exists()
        return

    project, _index = run_nab_constraints.prepare_docs_source(output, manifest)
    with (project / "pyproject.toml").open("rb") as file:
        docs = tomllib.load(file)["project"]["optional-dependencies"]["docs"]
    assert docs == ['sphinx-airflow-theme[dev]==1; python_version >= "3.11"']
    assert (output / "docs-wheels/sphinx_airflow_theme-1-py3-none-any.whl").read_bytes() == content
