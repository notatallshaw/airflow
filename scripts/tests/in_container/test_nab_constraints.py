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
import run_nab_constraints as trial
from compare_nab_constraints import MODES, PLATFORMS, compare, get_baseline_file
from run_nab_constraints import cooldown_settings, select_released_providers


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


def test_new_python_requires_an_existing_published_series(tmp_path):
    (tmp_path / "constraints-no-providers-3.12.txt").touch()
    with pytest.raises(FileNotFoundError):
        get_baseline_file(tmp_path, "constraints", "3.14", published=True)

    (tmp_path / "constraints-3.12.txt").touch()
    assert get_baseline_file(tmp_path, "constraints", "3.14", published=True) is None
    with pytest.raises(FileNotFoundError):
        get_baseline_file(tmp_path, "constraints", "3.14", published=False)


def test_compare_normalizes_pins_and_reports_released_provider_downgrade(tmp_path):
    baseline = tmp_path / "published"
    baseline.mkdir()
    trial = tmp_path / "trial"
    output = tmp_path / "report"
    for platform in PLATFORMS:
        (trial / platform).mkdir(parents=True)
    for mode in MODES:
        filename = f"{mode}-3.12.txt"
        (baseline / filename).write_text("Some_Name==1.0\napache-airflow-providers-example==2\n")
        for platform in PLATFORMS:
            (trial / platform / filename).write_text(
                "some-name==1.0.0\napache-airflow-providers-example==1\nnew-package==3\n"
            )

    with pytest.raises(ValueError, match="apache-airflow-providers-example 2 -> 1"):
        compare(trial, baseline, output, ["3.12"])

    rows = (output / "linux_x86_64-constraints-3.12.txt.tsv").read_text().splitlines()
    assert rows == ["Package\tBaseline\tTrial", "apache-airflow-providers-example\t2\t1", "new-package\t\t3"]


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
    monkeypatch.setattr(trial, "AIRFLOW_ROOT_PATH", tmp_path)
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
            trial.prepare_docs_source(output, manifest)
        assert not output.exists()
        return

    project, _index = trial.prepare_docs_source(output, manifest)
    with (project / "pyproject.toml").open("rb") as file:
        docs = tomllib.load(file)["project"]["optional-dependencies"]["docs"]
    assert docs == ['sphinx-airflow-theme[dev]==1; python_version >= "3.11"']
    assert (output / "docs-wheels/sphinx_airflow_theme-1-py3-none-any.whl").read_bytes() == content
