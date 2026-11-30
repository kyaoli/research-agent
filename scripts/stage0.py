"""Prepare synthetic data, run offline checks, or run the live Stage 0 demo."""

import argparse
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener


ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = ROOT / "artifacts" / "stage0"
RUNNER = ROOT / "apps" / "agent-runner"
QUESTION = "请查找合成资料里设备 A 和设备 B 的电池续航分别是多少小时。请用中文回答，并分别引用实际查到的证据。"


def prepare(env: dict[str, str]) -> None:
    print("[准备] 用 Docling 解析三份合成样本，验证本地 BGE 检索。", flush=True)
    run([sys.executable, "scripts/probe_documents.py"], env=env)
    print(f"[文件] {ARTIFACTS / 'documents.json'}", flush=True)


def verify() -> None:
    print("[检查] Python 文档检索、HTTP 鉴权和 JSON Schema。", flush=True)
    run([sys.executable, "-m", "pytest", "-q", "tests"])
    print("[检查] Pi 流式事件、失败与预算控制。", flush=True)
    run(["npm", "--prefix", str(RUNNER), "test"])
    run(["npm", "--prefix", str(RUNNER), "run", "typecheck"])


def run(command: list[str], *, env: dict[str, str] | None = None) -> None:
    try:
        result = subprocess.run(command, cwd=ROOT, env=env, check=False)
    except OSError:
        raise RuntimeError(f"无法启动 {Path(command[0]).name}。") from None
    if result.returncode:
        raise RuntimeError(f"上一步退出码为 {result.returncode}。")


def wait_for_api(api: subprocess.Popen, url: str) -> None:
    deadline = time.monotonic() + 45
    opener = build_opener(ProxyHandler({}))
    while time.monotonic() < deadline:
        if api.poll() is not None:
            raise RuntimeError("临时 API 启动失败，请检查模型缓存、端口和服务凭证配置。")
        try:
            with opener.open(f"{url}/health", timeout=1) as response:
                if json.load(response) == {"status": "ok"} and api.poll() is None:
                    return
        except (URLError, TimeoutError, ValueError):
            time.sleep(0.2)
    raise RuntimeError("等待临时 API 就绪超时。")


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def collect_runner_events(url: str, env: dict[str, str]) -> tuple[int, list[dict]]:
    command = [
        "node", "--disable-warning=ExperimentalWarning", "src/cli.ts",
        "--api-url", url, "--query", QUESTION, "--json", "--deadline-ms", "120000", "--max-attempts", "3",
    ]
    runner = subprocess.Popen(
        command, cwd=RUNNER, env=env, text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        stdout, _ = runner.communicate(timeout=130)
    except subprocess.TimeoutExpired:
        raise RuntimeError("等待 Pi 退出超时。") from None
    finally:
        stop_process(runner)

    # Never transfer known credentials from an unexpected model output to disk or to stdout.
    for name in ("CPA_API_KEY", "OPENAI_API_KEY", "DEEPSEEK_API_KEY", "RESEARCH_SERVICE_TOKEN"):
        if value := env.get(name):
            stdout = stdout.replace(value, "[redacted]")
    try:
        return runner.returncode, [json.loads(line) for line in stdout.splitlines() if line]
    except ValueError:
        raise RuntimeError("Pi 输出无法解析为 JSON 事件。") from None


def validate_events(events: list[dict]) -> None:
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource

    schemas = [json.loads(path.read_text(encoding="utf-8")) for path in (ROOT / "packages" / "contracts").glob("*.schema.json")]
    registry = Registry().with_resources((schema["$id"], Resource.from_contents(schema)) for schema in schemas)
    event_schema = next(schema for schema in schemas if schema["title"] == "RunEvent")
    validator = Draft202012Validator(event_schema, registry=registry)
    for index, event in enumerate(events, start=1):
        if (
            not validator.is_valid(event)
            or event["seq"] != index
            or event["run_id"] != events[0]["run_id"]
        ):
            raise RuntimeError("Pi 事件不符合阶段 0 契约。")


def checked_answer(events: list[dict], corpus: dict) -> tuple[str, list[dict]]:
    if not events or events[-1]["type"] != "run.completed":
        raise RuntimeError("Pi 没有完成问答。")
    payload = events[-1]["data"]
    retrieved = {
        item
        for event in events if event["type"] == "tool.completed" and event["data"]["status"] == "ok"
        for item in event["data"]["evidence_ids"]
    }
    answer = payload["answer"]
    cited = list(dict.fromkeys(re.findall(r"\[(ev:[a-f0-9]+)\]", answer)))
    if not cited or not set(cited).issubset(retrieved & corpus.keys() & set(payload["evidence_ids"])):
        raise RuntimeError("答案缺少有效引用，或引用了本次工具未返回的证据。")

    citations = [corpus[item].model_dump(mode="json", exclude_none=True) for item in cited]
    claims = re.sub(r"[*_`]", "", answer)
    devices = list(re.finditer(r"设备\s*([AB])(?![A-Za-z0-9])", claims, re.IGNORECASE))
    for device, hours, document_id in (("A", 12, "battery-text-pdf"), ("B", 8, "battery-scan-pdf")):
        pattern = rf"设备\s*{device}(?![A-Za-z0-9])[^。；，;\n]{{0,45}}?(?<!\d){hours}\s*小时"
        sources = {
            citation["evidence_id"]
            for citation in citations
            if citation["document_id"] == document_id and re.search(pattern, citation["text"], re.IGNORECASE)
        }
        excerpts = [
            claims[match.start() : devices[index + 1].start() if index + 1 < len(devices) else len(claims)]
            for index, match in enumerate(devices)
            if match.group(1).upper() == device
        ]
        if not any(
            re.search(pattern, excerpt, re.IGNORECASE) and any(f"[{source}]" in excerpt for source in sources)
            for excerpt in excerpts
        ):
            raise RuntimeError(f"设备 {device} 的 {hours} 小时续航或对应原文引用未通过核对。")
    return answer, citations


def save_trace(report: dict) -> Path:
    path = ARTIFACTS / "pi-live.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=ARTIFACTS, delete=False) as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
        output.write("\n")
    Path(output.name).replace(path)
    return path


def demo(env: dict[str, str]) -> None:
    from apps.api.__main__ import DOCUMENT_ARTIFACT, api_port, load_evidence, tailscale_host

    provider = env.get("RESEARCH_MODEL_PROVIDER") or "cpa"
    if provider == "deepseek":
        if not env.get("DEEPSEEK_API_KEY"):
            raise RuntimeError("请在项目根目录 .env 配置 DEEPSEEK_API_KEY。")
    elif provider == "cpa":
        if not env.get("CPA_BASE_URL") or not env.get("CPA_API_KEY"):
            raise RuntimeError("请在项目根目录 .env 配置 CPA_BASE_URL 和 CPA_API_KEY。")
    else:
        raise RuntimeError("RESEARCH_MODEL_PROVIDER 必须为 deepseek 或 cpa。")
    if not DOCUMENT_ARTIFACT.is_file():
        prepare(env)
    corpus = {item.evidence_id: item for item in load_evidence()}
    host = tailscale_host()
    port = api_port(env.get("RESEARCH_API_PORT"))
    with socket.socket() as listener:
        try:
            listener.bind((host, port))
        except OSError:
            raise RuntimeError("临时 API 地址不可用，请检查 Tailscale 或设置 RESEARCH_API_PORT。") from None

    url = f"http://{host}:{port}"
    env = {**env, "RESEARCH_SERVICE_TOKEN": env.get("RESEARCH_SERVICE_TOKEN") or secrets.token_urlsafe(32)}
    print(f"[API] 启动临时检索服务 {url}", flush=True)
    api = subprocess.Popen(
        [sys.executable, "-m", "apps.api"], cwd=ROOT, env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        wait_for_api(api, url)
        print(f"[Pi] {QUESTION}", flush=True)
        exit_code, events = collect_runner_events(url, env)
        report = {"schema_version": "1", "question": QUESTION, "events": [], "status": "failed"}
        try:
            validate_events(events)
            report["events"] = events
            if exit_code:
                code = events[-1]["data"].get("code", "RUNNER_EXIT") if events else "RUNNER_EXIT"
                raise RuntimeError(f"Pi 退出，错误码 {code}。")
            answer, citations = checked_answer(events, corpus)
            report.update(
                status="passed", answer=answer, citations=citations,
                model_attempts=events[-1]["data"]["model_attempts"],
            )
        except RuntimeError as error:
            report["error"] = str(error)
            raise
        finally:
            print(f"[轨迹] {save_trace(report)}", flush=True)
    finally:
        stop_process(api)

    print(f"\n{answer}\n", flush=True)
    for item in citations:
        print(f"[{item['evidence_id']}] {item['title']} | {item['text']}", flush=True)
        print(json.dumps(item["locators"], ensure_ascii=False), flush=True)
    print(f"[通过] {report['model_attempts']} 次模型请求，{len(citations)} 条有效引用。", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("verify", "prepare", "demo"))
    args = parser.parse_args()

    venv = ROOT / ".venv"
    if Path(sys.prefix).resolve() != venv:
        python = venv / "bin" / "python"
        if not python.is_file():
            print("请在项目根目录运行 uv sync --locked 安装 Python 依赖。", file=sys.stderr)
            return 1
        os.execv(python, [str(python), __file__, *sys.argv[1:]])

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    if args.command in ("verify", "demo") and (
        not shutil.which("node") or not (RUNNER / "node_modules" / "@earendil-works" / "pi-agent-core").is_dir()
    ):
        print("请使用 Node.js 22.19+ 并运行 npm ci --prefix apps/agent-runner。", file=sys.stderr)
        return 1

    from dotenv import dotenv_values

    env = {key: value for key, value in dotenv_values(ROOT / ".env").items() if value is not None}
    env.update(os.environ)
    try:
        if args.command == "verify":
            verify()
        elif args.command == "prepare":
            prepare(env)
        else:
            demo(env)
    except (RuntimeError, OSError) as error:
        print(f"[失败] {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[停止] 已取消。", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
