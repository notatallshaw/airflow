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
"""Print the pin differences for each trial constraints file."""

from __future__ import annotations

import difflib
import re
import sys
from pathlib import Path


def read_pins(path: Path) -> list[str]:
    # pip freeze preserves distribution name casing and underscores.
    result = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            name, version = line.split("==")
            name = re.sub(r"[-_.]+", "-", name).lower()
            result.append(f"{name}=={version}\n")
    return sorted(result)


def compare(baseline: Path, trial: Path) -> None:
    files = sorted(trial.glob("linux_*/*.txt"))
    if not files or not any(baseline.glob("constraints-*.txt")):
        raise ValueError("Both directories must contain constraints files")

    for actual in files:
        previous = baseline / actual.name
        lines = read_pins(previous) if previous.is_file() else []
        sys.stdout.writelines(
            difflib.unified_diff(lines, read_pins(actual), fromfile=str(previous), tofile=str(actual), n=0)
        )


if __name__ == "__main__":
    compare(Path(sys.argv[1]), Path(sys.argv[2]))
