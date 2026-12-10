"""
AnonDoc Benchmark v2 CLI Runner & Comparator.

Produces self-contained, reproducible evaluation reports comparing multiple engines
(`deterministic`, `gliner`, `hybrid_gliner`, and future Phase 3 engines like `ollama`)
across Benchmark v2 and/or historical datasets without modifying any historical artifact.

Usage:
    PYTHONPATH=. python tests/benchmark/v2/run_benchmark_v2.py run \\
        --engines deterministic,gliner,hybrid_gliner \\
        --datasets v2 \\
        --label phase2b_check \\
        --out /tmp/bench_v2_run.json

    PYTHONPATH=. python tests/benchmark/v2/run_benchmark_v2.py compare RUN_A.json RUN_B.json
"""
import argparse
import json
import os
import platform
import subprocess  # nosec B404
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from tests.benchmark.v2.engines import EngineRegistry, default_registry
from tests.benchmark.v2.evaluator import aggregate_global_metrics, evaluate_dataset_v2
from tests.benchmark.v2.schema import load_dataset

V2_DIR = Path(__file__).resolve().parent
BENCH_DIR = V2_DIR.parent
REPO_ROOT = BENCH_DIR.parent.parent

DEFAULT_DATASETS: Dict[str, Path] = {
    "v2": V2_DIR / "dataset_v2.jsonl",
    "phase0": BENCH_DIR / "dataset.jsonl",
    "phase1_holdout": BENCH_DIR / "dataset_eval_holdout.jsonl",
    "fp_tuning": BENCH_DIR / "dataset_fp_tuning.jsonl",
    "fp_holdout": BENCH_DIR / "dataset_fp_holdout.jsonl",
    "person_fp": BENCH_DIR / "dataset_person_fp.jsonl",
}

REPORT_SCHEMA_VERSION = "2.0"


def _git_metadata() -> Dict[str, Any]:
    def _run_git(args: List[str]) -> Optional[str]:
        try:
            proc = subprocess.run(  # nosec B603 B607
                ["git", *args],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else None
        except Exception:  # noqa: BLE001
            return None

    commit = _run_git(["rev-parse", "HEAD"]) or "unknown"
    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"]) or "unknown"
    status = _run_git(["status", "--short"])
    return {
        "commit": commit,
        "branch": branch,
        "dirty": bool(status),
    }


def _new_run_id(now_utc: datetime) -> str:
    return f"{now_utc.strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"


def _close_detector_safely(detector: Any) -> None:
    if detector is None:
        return
    if hasattr(detector, "close") and callable(detector.close):
        try:
            detector.close()
        except Exception:  # noqa: BLE001
            pass
    sem = getattr(detector, "semantic_detector", None)
    if sem is not None and hasattr(sem, "close") and callable(sem.close):
        try:
            sem.close()
        except Exception:  # noqa: BLE001
            pass


def run_benchmark_v2(
    *,
    engine_names: List[str],
    dataset_paths: Dict[str, Path],
    label: str = "benchmark_v2",
    engine_options: Optional[Dict[str, Any]] = None,
    registry: Optional[EngineRegistry] = None,
) -> Dict[str, Any]:
    """Executes Benchmark v2 across the requested engines and datasets, returning a reproducible report."""
    reg = registry or default_registry
    now_utc = datetime.now(timezone.utc)
    run_id = _new_run_id(now_utc)

    # Pre-validate all datasets and capture manifest (versions + SHA-256)
    datasets_manifest: Dict[str, Dict[str, Any]] = {}
    for ds_name, ds_path in dataset_paths.items():
        _, meta = load_dataset(ds_path, allow_legacy=True)
        datasets_manifest[ds_name] = meta

    engines_output: Dict[str, Any] = {}
    comparison_matrix: List[Dict[str, Any]] = []

    for eng_name in engine_names:
        resolution = reg.resolve(eng_name, engine_options)
        if not resolution.available or resolution.detector is None:
            engines_output[eng_name] = {
                "engine": eng_name,
                "status": resolution.status,
                "available": False,
                "reason": resolution.reason,
                "config": resolution.config,
                "warnings": list(resolution.warnings),
                "errors": [resolution.reason] if resolution.status == "error" and resolution.reason else [],
                "datasets": {},
                "global_summary": None,
            }
            comparison_matrix.append({
                "engine": eng_name,
                "stage": resolution.config.get("stage"),
                "status": resolution.status,
                "reason": resolution.reason,
                "exact_precision": None,
                "exact_recall": None,
                "exact_f1": None,
                "partial_precision": None,
                "partial_recall": None,
                "partial_f1": None,
                "preservation_violations": None,
                "total_span_errors": None,
                "uncertain_decisions": None,
                "disambiguation_errors": None,
                "elapsed_total_ms": None,
                "mem_rss_mb": None,
            })
            continue

        detector = resolution.detector
        eng_warnings = list(resolution.warnings)
        eng_errors: List[str] = []
        ds_results: Dict[str, Dict[str, Any]] = {}
        try:
            for ds_name, ds_path in dataset_paths.items():
                ds_results[ds_name] = evaluate_dataset_v2(detector, ds_path, allow_legacy=True)
            global_summary = aggregate_global_metrics(ds_results)
            status = "evaluated"
        except Exception as exc:  # noqa: BLE001 - isolate engine runtime errors without PII
            status = "error"
            global_summary = None
            eng_errors.append(f"Error durante evaluación de '{eng_name}': {type(exc).__name__}")
        finally:
            _close_detector_safely(detector)

        engines_output[eng_name] = {
            "engine": eng_name,
            "status": status,
            "available": True,
            "reason": None,
            "config": resolution.config,
            "warnings": eng_warnings,
            "errors": eng_errors,
            "datasets": ds_results,
            "global_summary": global_summary,
        }

        if global_summary is not None:
            disamb_sum = global_summary.get("disambiguation_summary") or {}
            has_disamb = global_summary.get("disambiguation_summary") is not None
            comparison_matrix.append({
                "engine": eng_name,
                "stage": resolution.config.get("stage"),
                "status": status,
                "reason": None,
                "exact_precision": global_summary["exact"]["precision"],
                "exact_recall": global_summary["exact"]["recall"],
                "exact_f1": global_summary["exact"]["f1_score"],
                "partial_precision": global_summary["partial"]["precision"],
                "partial_recall": global_summary["partial"]["recall"],
                "partial_f1": global_summary["partial"]["f1_score"],
                "preservation_violations": global_summary["preservation_violations_count"],
                "total_span_errors": global_summary["offset_errors"]["total_span_errors"],
                "uncertain_decisions": disamb_sum.get("uncertain", 0) if has_disamb else None,
                "disambiguation_errors": disamb_sum.get("errors", 0) if has_disamb else None,
                "elapsed_total_ms": global_summary["elapsed_total_ms"],
                "mem_rss_mb": global_summary.get("mem_rss_mb"),
            })
        else:
            comparison_matrix.append({
                "engine": eng_name,
                "stage": resolution.config.get("stage"),
                "status": status,
                "reason": "; ".join(eng_errors) if eng_errors else "error",
                "exact_precision": None,
                "exact_recall": None,
                "exact_f1": None,
                "partial_precision": None,
                "partial_recall": None,
                "partial_f1": None,
                "preservation_violations": None,
                "total_span_errors": None,
                "uncertain_decisions": None,
                "disambiguation_errors": None,
                "elapsed_total_ms": None,
                "mem_rss_mb": None,
            })

    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "run_id": run_id,
        "label": label,
        "timestamp_utc": now_utc.isoformat(),
        "git": _git_metadata(),
        "environment": {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": os.cpu_count() or 1,
            "hf_hub_offline": os.environ.get("HF_HUB_OFFLINE", "1"),
        },
        "config": {
            "requested_engines": list(engine_names),
            "requested_datasets": list(dataset_paths.keys()),
            "engine_options": {
                k: v for k, v in (engine_options or {}).items()
                if isinstance(v, (str, int, float, bool, list, dict)) or v is None
            },
            "datasets_manifest": datasets_manifest,
        },
        "comparison_matrix": comparison_matrix,
        "engines": engines_output,
    }


def save_report_immutable(report: Dict[str, Any], out_path: Path) -> Path:
    """Writes a Benchmark v2 report refusing to overwrite any existing file."""
    if out_path.exists():
        raise FileExistsError(f"{out_path} ya existe: los resultados de benchmark son inmutables.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return out_path


def compare_reports(
    report_a: Dict[str, Any],
    report_b: Dict[str, Any],
    *,
    engine_a: str = "deterministic",
    engine_b: str = "deterministic",
) -> Dict[str, Any]:
    """Computes structured metric deltas between two Benchmark v2 reports/engines."""
    eng_a = report_a["engines"].get(engine_a)
    eng_b = report_b["engines"].get(engine_b)
    if eng_a is None or eng_b is None:
        raise KeyError(f"Motor no encontrado en reportes: A={engine_a!r}, B={engine_b!r}")
    if eng_a["status"] != "evaluated" or eng_b["status"] != "evaluated":
        return {
            "comparable": False,
            "engine_a": {"name": engine_a, "status": eng_a["status"], "reason": eng_a.get("reason")},
            "engine_b": {"name": engine_b, "status": eng_b["status"], "reason": eng_b.get("reason")},
            "deltas": {},
        }

    ga = eng_a["global_summary"]
    gb = eng_b["global_summary"]

    def _policy_delta(pa: Dict[str, Any], pb: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "precision_delta": round(pb["precision"] - pa["precision"], 4),
            "recall_delta": round(pb["recall"] - pa["recall"], 4),
            "f1_delta": round(pb["f1_score"] - pa["f1_score"], 4),
            "tp_delta": pb["total_tp"] - pa["total_tp"],
            "fp_delta": pb["total_fp"] - pa["total_fp"],
            "fn_delta": pb["total_fn"] - pa["total_fn"],
        }

    return {
        "comparable": True,
        "run_a": {"run_id": report_a["run_id"], "label": report_a["label"], "engine": engine_a},
        "run_b": {"run_id": report_b["run_id"], "label": report_b["label"], "engine": engine_b},
        "global_deltas": {
            "exact": _policy_delta(ga["exact"], gb["exact"]),
            "partial": _policy_delta(ga["partial"], gb["partial"]),
            "preservation_violations_delta": gb["preservation_violations_count"] - ga["preservation_violations_count"],
            "total_span_errors_delta": (
                gb["offset_errors"]["total_span_errors"] - ga["offset_errors"]["total_span_errors"]
            ),
            "elapsed_total_ms_delta": round(gb["elapsed_total_ms"] - ga["elapsed_total_ms"], 3),
        },
    }


def _print_summary(report: Dict[str, Any]) -> None:
    print("=" * 116)
    print(f" ANONDOC BENCHMARK v2 | run_id={report['run_id']} | label={report['label']} | commit={report['git']['commit'][:7]}")
    print("=" * 116)
    print(
        f"{'Motor':<20} | {'Estado':<13} | {'Exact P/R/F1':<23} | {'Partial P/R/F1':<23} | "
        f"{'PresV':<5} | {'SpanE':<5} | {'Unc/Err':<7} | {'ms':<9}"
    )
    print("-" * 116)
    for row in report["comparison_matrix"]:
        if row["status"] != "evaluated":
            print(
                f"{row['engine']:<20} | {row['status']:<13} | {'N/A':<23} | {'N/A':<23} | "
                f"{'-':<5} | {'-':<5} | {'-':<7} | {'-':<9}"
            )
            if row["reason"]:
                print(f"  -> {row['reason']}")
            continue
        ex = f"{row['exact_precision']:.4f}/{row['exact_recall']:.4f}/{row['exact_f1']:.4f}"
        pa = f"{row['partial_precision']:.4f}/{row['partial_recall']:.4f}/{row['partial_f1']:.4f}"
        unc_err = (
            f"{row['uncertain_decisions']}/{row['disambiguation_errors']}"
            if row.get("uncertain_decisions") is not None
            else "-"
        )
        print(
            f"{row['engine']:<20} | {row['status']:<13} | {ex:<23} | {pa:<23} | "
            f"{row['preservation_violations']:<5} | {row['total_span_errors']:<5} | "
            f"{unc_err:<7} | {row['elapsed_total_ms']:<9.2f}"
        )
    print("=" * 116)


def _resolve_datasets_arg(raw: str) -> Dict[str, Path]:
    if raw.strip().lower() == "all":
        return dict(DEFAULT_DATASETS)
    selected: Dict[str, Path] = {}
    for item in [s.strip() for s in raw.split(",") if s.strip()]:
        if item in DEFAULT_DATASETS:
            selected[item] = DEFAULT_DATASETS[item]
        else:
            p = Path(item)
            if not p.exists():
                raise SystemExit(f"Dataset desconocido o inexistente: {item}")
            selected[p.stem] = p
    if not selected:
        raise SystemExit("Debe indicar al menos un dataset.")
    return selected


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(description="AnonDoc Benchmark v2 reproducible runner & comparator.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="Ejecuta Benchmark v2 sobre uno o más motores y datasets.")
    p_run.add_argument("--engines", default="deterministic,gliner,hybrid_gliner,ollama_disambiguate,hybrid_ollama")
    p_run.add_argument("--datasets", default="v2", help="Nombres separados por coma (v2,phase0,phase1_holdout,fp_tuning,fp_holdout,person_fp) o 'all'.")
    p_run.add_argument("--label", default="benchmark_v2")
    p_run.add_argument("--out", help="Ruta JSON de salida (no sobrescribe archivos existentes).")
    p_run.add_argument("--ollama-url", help="URL local de Ollama (por defecto AppConfig.OLLAMA_BASE_URL).")
    p_run.add_argument("--ollama-model", help="Modelo Ollama ya instalado localmente para desambiguación.")
    p_run.add_argument("--ollama-timeout", type=float, help="Timeout por candidato en segundos.")
    p_run.add_argument("--ollama-doc-timeout", type=float, help="Presupuesto total por documento en segundos.")
    p_run.add_argument(
        "--ollama-policy",
        choices=["filter", "deselect", "advisory"],
        default="filter",
        help="Política de aplicación de decisiones NON_PERSONAL autorizadas (por defecto: filter).",
    )

    p_cmp = sub.add_parser("compare", help="Compara dos reportes Benchmark v2.")
    p_cmp.add_argument("run_a")
    p_cmp.add_argument("run_b")
    p_cmp.add_argument("--engine-a", default="deterministic")
    p_cmp.add_argument("--engine-b", default="deterministic")

    args = parser.parse_args(argv)
    if args.cmd == "run":
        engines = [e.strip() for e in args.engines.split(",") if e.strip()]
        datasets = _resolve_datasets_arg(args.datasets)
        engine_opts: Dict[str, Any] = {"ollama_policy": args.ollama_policy}
        if args.ollama_url:
            engine_opts["ollama_base_url"] = args.ollama_url
        if args.ollama_model:
            engine_opts["ollama_model"] = args.ollama_model
        if args.ollama_timeout is not None:
            engine_opts["ollama_timeout"] = args.ollama_timeout
        if args.ollama_doc_timeout is not None:
            engine_opts["ollama_doc_timeout"] = args.ollama_doc_timeout
        report = run_benchmark_v2(
            engine_names=engines,
            dataset_paths=datasets,
            label=args.label,
            engine_options=engine_opts,
        )
        _print_summary(report)
        if args.out:
            saved = save_report_immutable(report, Path(args.out))
            print(f"Reporte guardado en: {saved}")
        return 0

    if args.cmd == "compare":
        ra = json.loads(Path(args.run_a).read_text(encoding="utf-8"))
        rb = json.loads(Path(args.run_b).read_text(encoding="utf-8"))
        diff = compare_reports(ra, rb, engine_a=args.engine_a, engine_b=args.engine_b)
        print(json.dumps(diff, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
