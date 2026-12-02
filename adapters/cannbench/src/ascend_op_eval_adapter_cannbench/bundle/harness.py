"""External full-harness bridge for a task-scoped, fixed CANNBench archive.

The service does not import this module. It runs in an admitted method process.
Actual NPU execution requires the declared isolated runtime and is not CPU-qualified.
"""

import hashlib
import io
import json
import math
import os
import site
import stat
import subprocess
import sys
import tarfile
import venv
from pathlib import Path, PurePosixPath

REVISION = "53ea611a1b88da922b82812f2721dd0b2fa33476"
MAX_EXPANDED = 64 * 1024 * 1024


def extract_archive(data, target):
    """Extract only bounded regular files/dirs, with no links or host paths."""
    target = Path(target)
    target.mkdir(parents=True, exist_ok=False)
    total, count = 0, 0
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            count += 1
            path = PurePosixPath(member.name.rstrip("/"))
            if member.isdir() and member.name in {".", "./"} and member.size == 0 and count <= 4096:
                continue
            if (
                not path.parts
                or path.is_absolute()
                or ".." in path.parts
                or "\\" in member.name
                or "\0" in member.name
                or count > 4096
                or (not member.isfile() and not member.isdir())
            ):
                raise ValueError("unsupported archive entry")
            total += member.size
            if member.size < 0 or total > MAX_EXPANDED:
                raise ValueError("archive exceeds expanded size limit")
            destination = target.joinpath(*path.parts)
            if destination.exists():
                if member.isdir() and destination.is_dir():
                    continue
                raise ValueError("duplicate archive entry")
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("archive file has no data")
            with source, destination.open("xb") as stream:
                remaining = member.size
                while remaining:
                    chunk = source.read(min(65536, remaining))
                    if not chunk:
                        raise ValueError("truncated archive entry")
                    stream.write(chunk)
                    remaining -= len(chunk)
            destination.chmod(0o700 if member.mode & 0o111 else 0o600)


def private_python(directory):
    """Upstream pip installs into a fresh private venv; runtime deps remain read-only."""
    venv.EnvBuilder(with_pip=True, system_site_packages=True).create(directory)
    python = Path(directory) / "bin/python"
    library = Path(
        subprocess.check_output(
            [str(python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
            text=True,
        ).strip()
    )
    # Preserve access to the explicitly selected worker runtime, even when its
    # Torch lives in a parent venv rather than the operating-system site-packages.
    paths = [str(Path(path).resolve()) for path in site.getsitepackages() if Path(path).is_dir()]
    (library / "parent-runtime.pth").write_text("\n".join(paths) + "\n")
    return python


def run_logged(command: list[str], cwd: Path, env: dict[str, str]) -> int:
    """Keep the tail of upstream diagnostics within the service log budget."""
    with subprocess.Popen(
        command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    ) as child:
        tail = b""
        for chunk in iter(lambda: child.stdout.read(8192), b""):
            tail = (tail + chunk)[-8192:]
        sys.stderr.buffer.write(tail)
        return child.wait()


def build_command(python, upstream, candidate, report_dir, task_path, parameters):
    command = [
        str(python),
        "-m",
        "kernel_eval.staged_eval",
        "--bench-name",
        "cann",
        "--source-dir",
        str(candidate),
        "--task-dir",
        str(upstream / task_path),
        "--operator",
        parameters["operator"],
        "--eval-code",
        "cann",
        "--reports-dir",
        str(report_dir),
        "--device",
        "npu",
        "--device-id",
        "0",
        "--warmup",
        str(parameters["warmup"]),
        "--repeat",
        str(parameters["repeat"]),
        "--profiler-level",
        parameters["profiler_level"],
        "--eval-seed",
        str(parameters["eval_seed"]),
        "--input-dist",
        parameters["input_dist"],
        "--build-timeout",
        str(parameters["build_timeout_seconds"]),
        "--timeout-per-operator",
        str(parameters["operator_timeout_seconds"]),
        "--perf-metric-strategy",
        parameters["perf_metric_strategy"],
        "--perf-restore-inputs"
        if parameters["perf_restore_inputs"]
        else "--no-perf-restore-inputs",
        "--perf-batch-cases" if parameters["batch_cases"] else "--no-perf-batch-cases",
    ]
    if parameters["case_id"] is not None:
        command.extend(["--case-id", str(parameters["case_id"])])
    return command


def final_verdict(payload: dict, case_id: int | None, exit_code: int) -> str:
    """Accept scored softmax evidence only for the requested public cases."""
    if (
        payload["result_stage"] != "final"
        or payload["contains_performance"] is not True
        or payload["framework_version"] != "1.0.0"
        or payload["tasks_version"] != "2.1.0"
        or payload["device"] != "npu:0"
        or payload["perf_metric"] != "eq3"
        or payload["score_weight_profile"] != "2"
        or payload["total_operators"] != 1
    ):
        raise ValueError("official final report has unexpected identity or scoring mode")
    (operator,) = payload["operators"]
    rel_path = "level2/softmax"
    if (
        operator["rel_path"] != rel_path
        or operator["operator"] != "Softmax"
        or operator["score_error_code"]
        or operator["subprocess_failure_reason"]
        or operator["compilation_error"]
        or payload["summary"]["score_valid"] is not True
        or type(operator["score"]) not in {float, int}
        or not math.isfinite(operator["score"])
    ):
        raise ValueError("official report lacks a valid softmax score")
    requested = range(1, 21) if case_id is None else [case_id]
    cases = operator["cases"]
    if len(cases) != len(requested) or {case["case_id"] for case in cases} != {
        f"{rel_path}_{number}" for number in requested
    }:
        raise ValueError("official report has incomplete or unexpected case coverage")
    failed = 0
    for case in cases:
        if case["rel_path"] != rel_path or case["operator"] != "Softmax":
            raise ValueError("unexpected case identity")
        if (
            case["status"] == "failed"
            and case["failure_type"] in {"precision_mismatch", "precision"}
            and case["accuracy"]["passed"] is False
        ):
            failed += 1
        elif (
            case["status"] != "success"
            or case["accuracy"]["passed"] is not True
            or case["perf_collection_failed"]
            or case["performance_error_msg"]
            or type(case["elapsed_us"]) not in {float, int}
            or not math.isfinite(case["elapsed_us"])
            or case["elapsed_us"] <= 0
            or type(case["perf_score"]) not in {float, int}
            or not math.isfinite(case["perf_score"])
        ):
            raise ValueError("case lacks a valid accuracy or performance result")
    for record in (payload, operator):
        if (record["total_cases"], record["passed_cases"], record["failed_cases"]) != (
            len(requested),
            len(requested) - failed,
            failed,
        ):
            raise ValueError("inconsistent official case counts")
    if exit_code != failed:
        raise ValueError("upstream exit status differs from scored accuracy failures")
    return "wrong_answer" if failed else "passed"


def run_official(upstream, candidate, report_dir, manifest, parameters) -> int:
    python = private_python(upstream.parent / "python-env")
    # An operator's ambient pip configuration must not redirect an upstream
    # --force-reinstall outside this invocation's private interpreter.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("PIP_", "CANN_BENCH_"))
    }
    env["PIP_CONFIG_FILE"] = os.devnull
    env["PIP_NO_INDEX"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(upstream / "src"), env.get("PYTHONPATH")))
    )
    observed = subprocess.check_output(
        [
            str(python),
            "-c",
            "from kernel_eval.utils.case_eligibility import detect_execution_hardware;"
            " print(detect_execution_hardware('npu', 0))",
        ],
        cwd=upstream,
        env=env,
        text=True,
    ).splitlines()
    if not observed or observed[-1] != "910c":
        raise RuntimeError("assigned NPU does not match the pinned 910c task")
    # This pinned upstream explicitly supports a private .run install target.
    # Do not change ASCEND_OPP_PATH, which still provides runtime headers/ops.
    env["MC2_OPP_INSTALL_ROOT"] = str(upstream.parent / "private-opp")
    env["NPU_ARCH"] = manifest["npu_arch"]
    env["CANN_BENCH_BUILD_TIMEOUT_SEC"] = str(parameters["build_timeout_seconds"])
    support = upstream / "src/cann_bench_utils"
    if not (support / "setup.py").is_file():
        raise ValueError("frozen archive lacks the upstream native warmup/cache helper")
    install_status = run_logged(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-deps",
            "--no-build-isolation",
            "--force-reinstall",
            str(support),
        ],
        cwd=upstream,
        env=env,
    )
    if install_status:
        raise RuntimeError(f"native warmup helper installation exited with status {install_status}")
    report_dir.mkdir()
    command = build_command(
        python, upstream, candidate, report_dir, manifest["task_path"], parameters
    )
    return run_logged(command, cwd=upstream, env=env)


def read_final_report(report_dir: Path) -> bytes:
    directory = os.open(report_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            "cann_final.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("official final report must be a regular file")
            raw = stream.read(1024 * 1024 + 1)
    finally:
        os.close(directory)
    if len(raw) > 1024 * 1024:
        raise ValueError("official final report exceeds artifact limit")
    return raw


def run(request):
    manifest = json.loads(Path(__file__).with_name("upstream.json").read_text())
    if (
        manifest["revision"],
        manifest["framework_version"],
        manifest["tasks_version"],
        manifest["task_path"],
        manifest["hardware"],
        manifest["npu_arch"],
    ) != (REVISION, "1.0.0", "2.1.0", "tasks/level2/softmax", "910c", "ascend910_93"):
        raise ValueError("this method is tied to a different upstream revision")
    chunks = []
    for item in manifest["chunks"]:
        data = Path(request["dependencies"][item["name"]]["path"]).read_bytes()
        if hashlib.sha256(data).hexdigest() != item["sha256"]:
            raise ValueError("upstream dependency chunk differs from frozen manifest")
        chunks.append(data)
    archive = b"".join(chunks)
    if hashlib.sha256(archive).hexdigest() != manifest["archive_sha256"]:
        raise ValueError("upstream archive identity mismatch")
    work = Path.cwd()
    upstream, candidate = work / "upstream", work / "candidate"
    candidate_bytes = Path(request["inputs"]["candidate"]["path"]).read_bytes()
    candidate_sha256 = hashlib.sha256(candidate_bytes).hexdigest()
    if candidate_sha256 != request["inputs"]["candidate"]["sha256"]:
        raise ValueError("candidate archive identity mismatch")
    output = Path(request["output_dir"])
    report = {
        "method_ref": request["method_ref"],
        "upstream_revision": REVISION,
        "upstream_archive_sha256": manifest["archive_sha256"],
        "task_files_sha256": manifest["task_files_sha256"],
        "task_path": manifest["task_path"],
        "framework_version": manifest["framework_version"],
        "tasks_version": manifest["tasks_version"],
        "hardware": manifest["hardware"],
        "npu_arch": manifest["npu_arch"],
        "candidate_sha256": candidate_sha256,
        "effective_parameters": request["parameters"],
    }
    try:
        extract_archive(archive, upstream)
        extract_archive(candidate_bytes, candidate)
        if not (candidate / "build.sh").is_file():
            raise ValueError("candidate archive requires build.sh")
        report_dir = work / "reports"
        exit_code = run_official(upstream, candidate, report_dir, manifest, request["parameters"])
        report["exit_code"] = exit_code
        try:
            raw = read_final_report(report_dir)
        except FileNotFoundError as error:
            raise ValueError(
                f"official evaluator exited {exit_code} without cann_final.json"
            ) from error
        with (output / "final.json").open("xb") as stream:
            stream.write(raw)
        report["final_sha256"] = hashlib.sha256(raw).hexdigest()
        report["verdict"] = final_verdict(
            json.loads(raw), request["parameters"]["case_id"], exit_code
        )
    finally:
        with (output / "harness.json").open("x") as stream:
            json.dump(report, stream, allow_nan=False)
    return report
