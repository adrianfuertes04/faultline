"""Fetch public inputs. Does not require a token or a hosted inference endpoint."""
from concurrent.futures import ThreadPoolExecutor
import argparse
import requests

from faultline.paths import REPO_ROOT

CACHE = REPO_ROOT / ".cache"
NAME = "Qwen/Qwen2.5-Coder-1.5B-Instruct"
REVISION = "2e1fd397ee46e1388853d2af2c993145b0f1098a"


def fetch(item):
    url, dest = item
    if dest.exists():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    with requests.get(url, timeout=90, stream=True) as response:
        response.raise_for_status()
        with part.open("wb") as target:
            for chunk in response.iter_content(1024 * 512):
                target.write(chunk)
        if response.headers.get("Content-Length") and not response.headers.get("Content-Encoding"):
            assert part.stat().st_size == int(response.headers["Content-Length"])
    part.replace(dest)
    print(dest.name, dest.stat().st_size, flush=True)


if __name__ == "__main__":
    from faultline.models import LOCAL_MODELS

    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="store_true", help="Also download the default 1.5B model")
    parser.add_argument("--models", nargs="+", choices=sorted(LOCAL_MODELS),
                        help="Download specific pinned Qwen checkpoints (e.g. qwen-0.5b qwen-3b)")
    parser.add_argument("--skip-taxi", action="store_true", help="Skip NYC taxi parquet files")
    args = parser.parse_args()
    items = []
    if not args.skip_taxi:
        items += [(f"https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_2024-0{m}.parquet",
                   CACHE / f"{m}.parquet") for m in (1, 2)]
    requested = list(args.models or [])
    if args.model and "qwen-1.5b" not in requested:
        requested.append("qwen-1.5b")
    for key in requested:
        spec = LOCAL_MODELS[key]
        items += [(f"https://huggingface.co/{spec.repo}/resolve/{spec.revision}/{f}",
                   CACHE / spec.cache_dir / f) for f in spec.files]
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(fetch, items))
