"""Run or verify the stage-1 document Q&A application."""

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run(args):
    subprocess.run(args, cwd=ROOT, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "verify"))
    args = parser.parse_args()
    python = ROOT / ".venv/bin/python"
    if Path(sys.prefix).resolve() != ROOT / ".venv":
        if not python.is_file():
            parser.error("请先在项目根目录执行 uv sync --locked。")
        os.execv(python, [str(python), __file__, *sys.argv[1:]])
    os.chdir(ROOT)
    try:
        if args.command == "serve":
            if not (ROOT / "apps/web/dist/index.html").is_file():
                parser.error("请先执行 npm ci --prefix apps/web 和 npm run build --prefix apps/web。")
            os.execv(sys.executable, [sys.executable, "-m", "apps.api.stage1"])
        print("验证 Python 文档、索引、接口和任务行为。", flush=True)
        run([sys.executable, "-m", "pytest", "-q", "tests"])
        print("验证 Pi 适配器和固定文档问答。", flush=True)
        run(["npm", "--prefix", "apps/agent-runner", "test"])
        run(["npm", "--prefix", "apps/agent-runner", "run", "typecheck"])
        print("检查并构建网页。", flush=True)
        run(["npm", "--prefix", "apps/web", "run", "build"])
        print("离线检查通过。真实检索、模型与浏览器验收另行记录。", flush=True)
    except subprocess.CalledProcessError as error:
        return error.returncode
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
