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

import json
import tarfile
from unittest.mock import patch

import pytest
import run_generate_constraints
import run_nab_constraints as trial


def test_reject_host_without_tar_data_filter(monkeypatch):
    monkeypatch.delattr(tarfile, "data_filter", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        trial.parse_args(["3.14"], {"3.14": "3.14.10"})

    assert exc_info.value.code == 2


@patch("run_generate_constraints.find_newest_version_in_pypi", autospec=True)
def test_provider_sources(lookup, tmp_path, monkeypatch):
    providers = tmp_path / "providers.json"
    provider = "apache-airflow-providers-ibm-db2"
    info = {"state": "ready", "excluded-python-versions": [], "excluded-platforms": ["linux/arm64"]}
    providers.write_text(json.dumps({"ibm.db2": info}))
    monkeypatch.setattr(run_generate_constraints, "GENERATED_PROVIDER_DEPENDENCIES_FILE", providers)
    lookup.return_value = "0.2rc1"
    (tmp_path / "constraints-3.11.txt").write_text(f"# baseline\n{provider}==0.2rc1\n")

    image = tmp_path / "image.txt"
    image.write_text("example==1; python_version < '3.12'\n")

    project = trial.build_project("3.11", "3.11.18", tmp_path, tmp_path / "nab", image)

    lookup.assert_called_once_with(provider, "3.11", False, "0.2rc1")
    groups = project["dependency-groups"]
    assert groups["constraints-no-providers"] == ["apache-airflow-core", "uv"]
    assert "apache-airflow-devel-common[no-doc]" in groups["constraints-source-providers"]
    assert f"{provider}==0.2rc1; platform_machine != 'aarch64'" in groups["constraints"]

    plans = project["tool"]["nab"]["plans"]
    for mode in ("constraints-no-providers", "constraints-source-providers"):
        assert plans[mode]["settings"]["constraints"] == ["example==1; python_version < '3.12'"]
    assert "constraints" not in plans["constraints"]["settings"]

    db2 = str(trial.AIRFLOW_ROOT_PATH / "providers/ibm/db2")
    assert db2 in plans["constraints-source-providers"]["settings"]["workspace"]["members"]
    assert db2 not in plans["constraints"]["settings"]["workspace"]["members"]


def test_standalone_core_needs_no_image_tools(tmp_path, monkeypatch):
    providers = tmp_path / "providers.json"
    providers.write_text("{}")
    monkeypatch.setattr(run_generate_constraints, "GENERATED_PROVIDER_DEPENDENCIES_FILE", providers)

    project = trial.build_project("3.12", "3.12.16", None, tmp_path)

    assert project["dependency-groups"]["constraints-no-providers"] == ["apache-airflow-core"]
    assert "constraints" not in project["tool"]["nab"]["plans"]["constraints-no-providers"]["settings"]


@pytest.mark.parametrize(("python", "bootstrap"), [("3.11", ""), ("3.12", "wheel==0.48.0\n")])
def test_write_constraints(python, bootstrap, tmp_path, capsys):
    source = tmp_path / "requirements.txt"
    source.write_text("example-package==1\npip==26.0\nwheel==0.48.0\n")
    output = tmp_path / "linux_x86_64" / f"constraints-{python}.txt"

    trial.write_constraints(source, output, python)

    assert output.read_text() == "example-package==1\n" + bootstrap
    assert capsys.readouterr().out == ""


def test_compare_constraints(tmp_path, capsys):
    previous = tmp_path / "previous.txt"
    previous.write_text("# baseline\nExample_Package==1\nother==1\n")
    current = tmp_path / "current.txt"
    current.write_text("example-package==1\nother==2\n")

    trial.compare_constraints(previous, current)

    diff = capsys.readouterr().out
    assert "example-package==" not in diff
    assert "-other==1\n+other==2\n" in diff


def test_cooldown_exceptions():
    settings = trial.get_plan_settings(
        {
            "exclude-newer": "4 days",
            "pip": {"exclude-newer": "2 days", "exclude-newer-package": {"other": "1 day"}},
            "exclude-newer-package": {"pip": False, "example": "2026-12-01T00:00:00Z", "other": "5 days"},
        },
        [],
        pip=True,
    )

    assert settings["uploaded-prior-to"] == "P2D"
    assert settings["packages"] == {
        "pip": {"uploaded-prior-to": False},
        "example": {"uploaded-prior-to": "2026-12-01T00:00:00Z"},
        "other": {"uploaded-prior-to": "P1D"},
    }
