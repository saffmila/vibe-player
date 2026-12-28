"""
birefnet_cli.py — Headless BiRefNet background removal for scripts and agents.

Wraps ``remove_background_from_file`` so a batch can run without the Vibe Player GUI.
Progress goes to stderr; ``--json`` writes a machine-readable summary to stdout.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any


def _ensure_app_on_path() -> None:
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)


def _configure_logging() -> None:
    # Keep Hugging Face / tqdm bars off stdout so --json stays parseable.
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("TQDM_DISABLE", "1")
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s %(message)s",
        stream=sys.stderr,
    )


def _eprint(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _clamp_int(value: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(value)))


def _parse_bg(value: str) -> tuple[str, str | None]:
    from birefnet_config import normalize_hex_color

    raw = (value or "transparent").strip()
    if not raw or raw.lower() in ("transparent", "none"):
        return "transparent", None
    hex_color = normalize_hex_color(raw)
    if not hex_color:
        raise argparse.ArgumentTypeError(
            f"Invalid --bg {value!r}. Use 'transparent' or a hex color like #FFFFFF."
        )
    return "color", hex_color


def _is_supported_image(path: Path) -> bool:
    from birefnet_config import supports_image

    return supports_image(str(path))


def _output_path_for(
    input_path: Path,
    *,
    output: str | None,
    out_dir: str | None,
    suffix: str,
) -> Path:
    if output:
        dest = Path(output)
        if dest.suffix.lower() != ".png":
            dest = dest.with_suffix(".png")
        return dest
    dest_dir = Path(out_dir) if out_dir else input_path.parent
    return dest_dir / f"{input_path.stem}{suffix}.png"


def _collect_inputs(
    raw_paths: list[str],
    *,
    recursive: bool,
    suffix: str,
    out_dir: str | None,
) -> tuple[list[Path], list[dict[str, Any]]]:
    files: list[Path] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    out_dir_resolved = Path(out_dir).resolve() if out_dir else None

    def _add_file(path: Path, *, from_dir: bool) -> None:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        key = str(resolved).lower()
        if key in seen:
            return
        if from_dir and suffix and path.stem.endswith(suffix):
            return
        if from_dir and out_dir_resolved is not None:
            try:
                resolved.relative_to(out_dir_resolved)
                return
            except ValueError:
                pass
        if not path.is_file():
            errors.append(
                {
                    "input": str(path),
                    "output": None,
                    "ok": False,
                    "error": "missing",
                    "message": f"File not found: {path}",
                }
            )
            return
        if not _is_supported_image(path):
            errors.append(
                {
                    "input": str(path),
                    "output": None,
                    "ok": False,
                    "error": "unsupported",
                    "message": "BiRefNet supports common image formats only.",
                }
            )
            return
        seen.add(key)
        files.append(path)

    for raw in raw_paths:
        path = Path(raw)
        if path.is_file():
            _add_file(path, from_dir=False)
            continue
        if path.is_dir():
            iterator = path.rglob("*") if recursive else path.iterdir()
            found = False
            for child in sorted(iterator, key=lambda p: str(p).lower()):
                if not child.is_file():
                    continue
                if child.suffix.lower() and _is_supported_image(child):
                    found = True
                    _add_file(child, from_dir=True)
            if not found:
                errors.append(
                    {
                        "input": str(path),
                        "output": None,
                        "ok": False,
                        "error": "empty",
                        "message": f"No supported images in folder: {path}",
                    }
                )
            continue
        errors.append(
            {
                "input": str(path),
                "output": None,
                "ok": False,
                "error": "missing",
                "message": f"Path not found: {path}",
            }
        )
    return files, errors


def _status_payload() -> dict[str, Any]:
    from birefnet_config import (
        BIREFNET_MODEL_VARIANTS,
        runtime_status,
        weights_status,
    )

    runtime = runtime_status(deep=True)
    weights = {
        key: weights_status(model_variant=key) for key in BIREFNET_MODEL_VARIANTS
    }
    ready = bool(runtime.get("ready")) and all(
        bool(item.get("ready")) for item in weights.values()
    )
    return {
        "ok": ready,
        "runtime": runtime,
        "weights": weights,
    }


def _print_status(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    runtime = payload.get("runtime") or {}
    if runtime.get("ready"):
        device = runtime.get("device") or "CUDA"
        torch_ver = runtime.get("torch") or ""
        extra = f" ({torch_ver})" if torch_ver else ""
        _eprint(f"Runtime: ready — {device}{extra}")
    else:
        _eprint(f"Runtime: not ready — {runtime.get('message') or runtime.get('error')}")
    weights = payload.get("weights") or {}
    for key, item in weights.items():
        state = "ready" if item.get("ready") else "missing"
        _eprint(f"Weights {key}: {state}")
        if not item.get("ready") and item.get("message"):
            _eprint(str(item["message"]))


def _oom_hint(message: str | None) -> str | None:
    text = (message or "").lower()
    if "out of memory" in text or "cuda oom" in text:
        return (
            f"{message}\n\n"
            "CUDA ran out of memory. Close other GPU jobs "
            "(Vibe Player, ComfyUI, upscale) and retry."
        )
    return message


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="birefnet_cli.py",
        description=(
            "Remove image backgrounds with the local BiRefNet models used by Vibe Player."
        ),
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        help="Image files and/or folders.",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="Output PNG path. Only valid with a single input file.",
    )
    parser.add_argument(
        "--out-dir",
        help="Directory for batch outputs. Default: next to each input file.",
    )
    parser.add_argument(
        "--suffix",
        default="_nobg",
        help="Filename suffix when --output is not set (default: _nobg).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing output files.",
    )
    parser.add_argument(
        "--recursive",
        action="store_true",
        help="When an input is a folder, include images in subfolders.",
    )
    parser.add_argument(
        "--variant",
        default="general",
        choices=("general", "matting", "portrait"),
        help="BiRefNet variant (default: general).",
    )
    parser.add_argument(
        "--bg",
        default="transparent",
        help="Background: 'transparent' (default) or a hex color such as #FFFFFF.",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=0,
        help="Mask threshold 0-100 (default: 0 = off).",
    )
    parser.add_argument(
        "--feather",
        type=int,
        default=0,
        help="Mask feather radius 0-5 (default: 0).",
    )
    parser.add_argument(
        "--morph",
        type=int,
        default=0,
        choices=(-1, 0, 1),
        help="Mask morph: -1 erode, 0 none, 1 dilate.",
    )
    parser.add_argument(
        "--cuda",
        default="0",
        help="CUDA device index (default: 0).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Write a JSON summary to stdout. Progress stays on stderr.",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print CUDA / weights readiness and exit. Does not load the model.",
    )
    return parser


def _emit_summary(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for item in payload.get("results") or []:
        if item.get("ok") and item.get("output"):
            print(item["output"])
        else:
            _eprint(
                f"FAIL {item.get('input')}: {item.get('message') or item.get('error')}"
            )


def main(argv: list[str] | None = None) -> int:
    _ensure_app_on_path()
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging()

    try:
        bg_mode, bg_color = _parse_bg(args.bg)
    except argparse.ArgumentTypeError as exc:
        parser.error(str(exc))

    suffix = str(args.suffix or "_nobg").strip() or "_nobg"
    if any(sep in suffix for sep in ("/", "\\", ":")):
        parser.error("--suffix must be a filename suffix, not a path.")

    if args.status:
        payload = _status_payload()
        _print_status(payload, as_json=args.json)
        return 0 if payload.get("ok") else 1

    if not args.inputs:
        parser.error("Provide at least one image file or folder, or use --status.")
    if args.output and args.out_dir:
        parser.error("Use either --output or --out-dir, not both.")
    if args.output and len(args.inputs) != 1:
        parser.error("--output requires exactly one input path.")
    if args.output and Path(args.inputs[0]).is_dir():
        parser.error("--output cannot be used with a folder; use --out-dir.")

    files, results = _collect_inputs(
        list(args.inputs),
        recursive=bool(args.recursive),
        suffix=suffix,
        out_dir=args.out_dir,
    )

    threshold = _clamp_int(args.threshold, 0, 100)
    feather = _clamp_int(args.feather, 0, 5)
    morph = _clamp_int(args.morph, -1, 1)

    from birefnet_pipeline import remove_background_from_file, unload_model

    total = len(files)
    try:
        for index, input_path in enumerate(files, start=1):
            dest = _output_path_for(
                input_path,
                output=args.output,
                out_dir=args.out_dir,
                suffix=suffix,
            )
            try:
                same_as_input = dest.resolve() == input_path.resolve()
            except OSError:
                same_as_input = False
            if same_as_input:
                results.append(
                    {
                        "input": str(input_path),
                        "output": str(dest),
                        "ok": False,
                        "error": "invalid_output",
                        "message": "Output path must be different from the input file.",
                    }
                )
                continue
            if dest.exists() and not args.overwrite:
                results.append(
                    {
                        "input": str(input_path),
                        "output": str(dest),
                        "ok": False,
                        "error": "exists",
                        "message": (
                            f"Output already exists: {dest}. Use --overwrite to replace it."
                        ),
                    }
                )
                continue

            def _progress(frac: float, msg: str, *, _i=index, _n=total) -> None:
                pct = int(max(0.0, min(1.0, float(frac))) * 100)
                _eprint(f"[{_i}/{_n}] {pct:3d}% {msg}")

            _eprint(f"[{index}/{total}] {input_path}")
            result = remove_background_from_file(
                str(input_path),
                str(dest),
                bg_mode=bg_mode,
                bg_color=bg_color,
                cuda_device=args.cuda,
                model_variant=args.variant,
                mask_threshold=threshold,
                mask_feather=feather,
                mask_morph=morph,
                progress_cb=_progress,
            )
            ok = bool(result.get("ok"))
            results.append(
                {
                    "input": str(input_path),
                    "output": result.get("output_path") if ok else str(dest),
                    "ok": ok,
                    "error": None if ok else (result.get("error") or "runtime_error"),
                    "message": None if ok else _oom_hint(result.get("message")),
                }
            )
    except KeyboardInterrupt:
        _eprint("Cancelled.")
        return 130
    finally:
        try:
            unload_model()
        except Exception:
            pass

    ok_all = bool(results) and all(item.get("ok") for item in results)
    payload = {
        "ok": ok_all,
        "variant": args.variant,
        "bg": "transparent" if bg_mode == "transparent" else bg_color,
        "results": results,
    }
    _emit_summary(payload, as_json=args.json)
    if not results:
        return 1
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
