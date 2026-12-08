"""Create a source-only Docker/evaluation bundle with an explicit file allowlist."""

from __future__ import annotations

import argparse
import re
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TOP_FILES = ("Dockerfile", "compose.yaml", ".dockerignore", "README.md")
BACKEND_FILES = ("backend/requirements.txt", "backend/pyproject.toml")
SCRIPT_FILES = ("scripts/package_for_docker.py", "scripts/start.ps1")
DESKTOP_FILES = (
    "desktop/package.json", "desktop/package-lock.json", "desktop/index.html",
    "desktop/vite.config.ts", "desktop/tsconfig.json", "desktop/tsconfig.electron.json",
)
GUIDE = """# KoreAgent Docker 与评测

解压后进入本目录，在有 Docker 的机器上运行：

```sh
docker compose build
docker compose up -d
```

服务默认只监听本机 127.0.0.1:8765。首次启动前，通过环境变量设置
`KORENEXT_PROVIDER`、`KORENEXT_MODEL`、`KORENEXT_API_KEY` 和
`KORENEXT_BASE_URL`。不要把真实密钥写回本压缩包。

长期记忆默认用本地 FTS5 召回；如需向量召回，可另行设置
`KORENEXT_MEMORY_EMBEDDING_MODEL`、`KORENEXT_MEMORY_EMBEDDING_BASE_URL`、
`KORENEXT_MEMORY_EMBEDDING_API_KEY`。启用时，记忆正文会发送至该服务；
有个人信息请使用你信任的本地嵌入服务。记忆 Markdown 存于 Docker 数据卷。

评测需要主机上的 Python 3.12、Docker、`datasets`，以及两个基准各自的官方评分器。
从本目录执行：

```sh
python -m pip install datasets
docker build -t koreagent:benchmark .
PYTHONPATH=backend python -m kore_next.benchmark swebench --limit 1 --output runs/swe-smoke.jsonl
PYTHONPATH=backend python -m kore_next.benchmark featurebench --limit 1 --output runs/feature-smoke.jsonl
```


"""


def selected_files() -> list[Path]:
    names = [*TOP_FILES, *BACKEND_FILES, *SCRIPT_FILES, *DESKTOP_FILES]
    names += [p.relative_to(ROOT).as_posix() for p in (ROOT / "backend/kore_next").glob("*.py")]
    for folder in ("desktop/src", "desktop/electron"):
        names += [p.relative_to(ROOT).as_posix() for p in (ROOT / folder).rglob("*") if p.is_file()]
    files = [ROOT / name for name in sorted(set(names))]
    for path in files:
        if not path.is_file() or path.is_symlink():
            raise ValueError(f"Expected regular source file: {path}")
    return files


def scan(files: list[Path]) -> None:
    patterns = {
        "private key": re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        "credential": re.compile(rb"(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16})"),
        "local user path": re.compile(rb"(?:[A-Za-z]:\\Users\\|/home/|/Users/)[A-Za-z0-9_.-]+"),
    }
    findings = []
    for path in files:
        data = path.read_bytes()
        for label, pattern in patterns.items():
            if pattern.search(data):
                findings.append(f"{path.relative_to(ROOT).as_posix()}: {label}")
    if findings:
        raise ValueError("Potential private data found; package not created:\n" + "\n".join(findings))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    files = selected_files()
    scan(files)
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in files:
            archive.write(path, f"KoreAgent/{path.relative_to(ROOT).as_posix()}")
        archive.writestr("KoreAgent/RUN_ON_DOCKER.md", GUIDE)
    with zipfile.ZipFile(output) as archive:
        bad = archive.testzip()
        if bad:
            raise ValueError(f"Corrupted zip entry: {bad}")
    print(f"Created {output} ({len(files) + 1} files, {output.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
