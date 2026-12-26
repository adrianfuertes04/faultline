"""Fetch public inputs. Does not require a token or a hosted inference endpoint."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import argparse
import requests

CACHE = Path(__file__).resolve().parent / ".cache"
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", action="store_true", help="Also download the 3.1 GB model")
    args = parser.parse_args()
    items = [(f"https://d37ci6vzurychx.cloudfront.net/trip-data/yellow_tripdata_2024-0{m}.parquet",
              CACHE / f"{m}.parquet") for m in (1, 2)]
    if args.model:
        files = ["model.safetensors", "config.json", "tokenizer_config.json", "tokenizer.json",
                 "generation_config.json", "vocab.json", "merges.txt"]
        items += [(f"https://huggingface.co/{NAME}/resolve/{REVISION}/{f}", CACHE / "model" / f)
                  for f in files]
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(fetch, items))
