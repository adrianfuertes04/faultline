"""Stage a portable Faultline PEFT adapter. Only --push contacts Hugging Face."""
import argparse
from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

from faultline.paths import REPO_ROOT


ROOT = REPO_ROOT
DEFAULT_ADAPTER = ROOT / ".cache/adapters/faultline-coder-3b-qlora-grpo"
DEFAULT_REPO = "adrianfuertes04/faultline-coder-3b-qlora-grpo"
BASE_MODEL = "Qwen/Qwen2.5-Coder-3B-Instruct"
WEIGHTS = "adapter_model.safetensors"
CONFIG = "adapter_config.json"
SUMMARY = "rlvr-v2-summary.json"
REQUIRED = {CONFIG, WEIGHTS, "README.md"}
LOCAL_PATH = re.compile(r"[a-z]:[/\\]+users\b|[/\\](?:users|home)[/\\]+|\.t3\b|adria[/\\]", re.I)


def scan_for_path_leaks(directory: Path) -> list[tuple[str, str]]:
    """Return relative filenames and matched markers, never entire offending lines."""
    leaks = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.suffix.lower() in {".bin", ".safetensors"}:
            continue
        text = path.read_text(encoding="utf-8-sig")
        match = LOCAL_PATH.search(text)
        if not match and path.suffix.lower() == ".json":
            # Decode escaped separators and Unicode escapes before checking JSON.
            text = json.dumps(json.loads(text), ensure_ascii=False)
            match = LOCAL_PATH.search(text)
        if match:
            leaks.append((path.relative_to(directory).as_posix(), match.group()))
    return leaks


def _validate_bundle(directory: Path) -> dict:
    files = {path.name for path in directory.iterdir()}
    if not REQUIRED <= files or files - REQUIRED - {SUMMARY}:
        raise ValueError("Bundle must contain only adapter weights, config, README and optional summary")
    sizes = {}
    for name in sorted(files):
        path = directory / name
        if path.is_symlink() or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Expected a non-empty regular file: {name}")
        sizes[name] = path.stat().st_size
    leaks = scan_for_path_leaks(directory)
    if leaks:
        raise ValueError("Local path leak in " + ", ".join(name for name, _ in leaks))
    for name in files & {CONFIG, SUMMARY}:
        if not isinstance(json.loads((directory / name).read_text(encoding="utf-8-sig")), dict):
            raise ValueError(f"Expected a JSON object in {name}")
    return {"files": sizes, "total_bytes": sum(sizes.values())}


def stage_adapter_bundle(
    adapter_dir: Path, stage_dir: Path, *, model_card: Path, summary_json: Path | None = None,
) -> dict:
    """Copy an explicit allowlist into a new or empty directory. Leave training files alone."""
    sources = {CONFIG: adapter_dir / CONFIG, WEIGHTS: adapter_dir / WEIGHTS, "README.md": model_card}
    if summary_json is not None:
        sources[SUMMARY] = summary_json
    for name, source in sources.items():
        if not source.is_file():
            raise FileNotFoundError(f"Missing required file: {name}")
    stage_dir.mkdir(parents=True, exist_ok=True)
    if any(stage_dir.iterdir()):
        raise ValueError("Use an empty staging directory")

    config = json.loads(sources[CONFIG].read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict):
        raise ValueError("Expected a PEFT configuration object")
    # PEFT records the absolute checkpoint path when training from the local cache.
    base = config.get("base_model_name_or_path")
    if isinstance(base, str) and base.replace("\\", "/").rstrip("/").endswith("/.cache/models/qwen-3b"):
        config["base_model_name_or_path"] = BASE_MODEL
    (stage_dir / CONFIG).write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    for name, source in sources.items():
        if name != CONFIG:
            shutil.copyfile(source, stage_dir / name)
    return _validate_bundle(stage_dir)


def publish_to_hub(
    repo_id: str, stage_dir: Path, *, token: str | None = None, private: bool = False,
) -> dict:
    """Recheck the exact upload set before creating a model repository or committing files."""
    token = (token or os.getenv("HF_TOKEN") or "").strip()
    if not token:
        raise ValueError("Publishing requires HF_TOKEN or --token")
    manifest = _validate_bundle(stage_dir)
    try:
        from huggingface_hub import HfApi
    except ImportError as exc:
        raise RuntimeError("Install huggingface_hub to use --push") from exc
    api = HfApi(token=token)
    api.create_repo(repo_id=repo_id, repo_type="model", private=private, exist_ok=True)
    commit = api.upload_folder(repo_id=repo_id, repo_type="model", folder_path=str(stage_dir),
                               allow_patterns=list(manifest["files"]))
    return {"repo_id": repo_id, "commit_url": str(commit.commit_url)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--repo-id", default=DEFAULT_REPO)
    parser.add_argument("--adapter", type=Path, default=DEFAULT_ADAPTER)
    parser.add_argument("--stage-dir", type=Path, help="Keep the bundle in this empty directory")
    parser.add_argument("--token", help="Hub write token (prefer HF_TOKEN)")
    parser.add_argument("--private", action="store_true", help="Create a new repository as private")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Only validate and stage (default)")
    mode.add_argument("--push", action="store_true", help="Publish the verified files")
    args = parser.parse_args()
    context = nullcontext(args.stage_dir) if args.stage_dir else TemporaryDirectory()
    with context as directory:
        stage = Path(directory)
        try:
            manifest = stage_adapter_bundle(
                args.adapter, stage, model_card=ROOT / "huggingface/README.md",
                summary_json=ROOT / "examples/rlvr-v2-summary.json",
            )
            manifest.update(repo_id=args.repo_id, dry_run=not args.push)
            if args.push:
                manifest.update(publish_to_hub(args.repo_id, stage, token=args.token, private=args.private))
        except (ValueError, OSError, RuntimeError) as exc:
            parser.error(str(exc))
        print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
