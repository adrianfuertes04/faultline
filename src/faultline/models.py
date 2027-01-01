"""Pluggable model registry for local Qwen checkpoints and OpenAI-compatible endpoints."""
from dataclasses import dataclass
import gc
import importlib.util
import os
from pathlib import Path
import re
import time

import requests

from faultline.paths import REPO_ROOT

ROOT = REPO_ROOT
CACHE = ROOT / ".cache"


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    repo: str
    revision: str
    params_b: float
    cache_dir: str
    files: tuple[str, ...]
    # Reference serverless USD / 1M tokens (for cost-per-verified-repair comparison; local GPU API cost is $0).
    ref_usd_per_1m_in: float
    ref_usd_per_1m_out: float


LOCAL_MODELS: dict[str, ModelSpec] = {
    "qwen-0.5b": ModelSpec(
        id="qwen-0.5b",
        label="Qwen2.5-Coder 0.5B",
        repo="Qwen/Qwen2.5-Coder-0.5B-Instruct",
        revision="ea3f2471cf1b1f0db85067f1ef93848e38e88c25",
        params_b=0.49,
        cache_dir="models/qwen-0.5b",
        files=("config.json", "generation_config.json", "merges.txt", "model.safetensors",
               "tokenizer.json", "tokenizer_config.json", "vocab.json"),
        ref_usd_per_1m_in=0.05,
        ref_usd_per_1m_out=0.10,
    ),
    "qwen-1.5b": ModelSpec(
        id="qwen-1.5b",
        label="Qwen2.5-Coder 1.5B",
        repo="Qwen/Qwen2.5-Coder-1.5B-Instruct",
        revision="2e1fd397ee46e1388853d2af2c993145b0f1098a",
        params_b=1.54,
        cache_dir="model",
        files=("config.json", "generation_config.json", "merges.txt", "model.safetensors",
               "tokenizer.json", "tokenizer_config.json", "vocab.json"),
        ref_usd_per_1m_in=0.10,
        ref_usd_per_1m_out=0.20,
    ),
    "qwen-3b": ModelSpec(
        id="qwen-3b",
        label="Qwen2.5-Coder 3B",
        repo="Qwen/Qwen2.5-Coder-3B-Instruct",
        revision="488639f1ff808d1d3d0ba301aef8c11461451ec5",
        params_b=3.09,
        cache_dir="models/qwen-3b",
        files=("config.json", "generation_config.json", "merges.txt",
               "model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors",
               "model.safetensors.index.json", "tokenizer.json", "tokenizer_config.json", "vocab.json"),
        ref_usd_per_1m_in=0.18,
        ref_usd_per_1m_out=0.36,
    ),
    "qwen-7b": ModelSpec(
        id="qwen-7b",
        label="Qwen2.5-Coder 7B",
        repo="Qwen/Qwen2.5-Coder-7B-Instruct",
        revision="c03e6d358207e414f1eca0bb1891e29f1db0e242",
        params_b=7.62,
        cache_dir="models/qwen-7b",
        files=("config.json", "generation_config.json", "merges.txt",
               "model-00001-of-00004.safetensors", "model-00002-of-00004.safetensors",
               "model-00003-of-00004.safetensors", "model-00004-of-00004.safetensors",
               "model.safetensors.index.json", "tokenizer.json", "tokenizer_config.json", "vocab.json"),
        ref_usd_per_1m_in=0.30,
        ref_usd_per_1m_out=0.60,
    ),
}


def model_path(model_key: str) -> Path:
    if model_key not in LOCAL_MODELS:
        raise ValueError(f"Unknown local model key: {model_key}")
    return CACHE / LOCAL_MODELS[model_key].cache_dir


def is_model_cached(model_key: str) -> bool:
    if model_key not in LOCAL_MODELS:
        return False
    spec = LOCAL_MODELS[model_key]
    folder = CACHE / spec.cache_dir
    return all((folder / name).is_file() for name in spec.files)


def available_local_models() -> list[dict]:
    return [
        {
            "id": spec.id,
            "label": spec.label,
            "repo": spec.repo,
            "params_b": spec.params_b,
            "cached": is_model_cached(spec.id),
        }
        for spec in LOCAL_MODELS.values()
    ]


def estimate_reference_usd(model_key: str, prompt_tokens: int, completion_tokens: int) -> float:
    spec = LOCAL_MODELS.get(model_key)
    in_rate = spec.ref_usd_per_1m_in if spec else 0.15
    out_rate = spec.ref_usd_per_1m_out if spec else 0.60
    usd = (prompt_tokens * in_rate + completion_tokens * out_rate) / 1_000_000.0
    return round(usd, 6)


def _extract_sql(raw: str) -> str:
    match = re.search(r"```(?:sql)?\s*(.*?)```", raw, re.I | re.S)
    return (match.group(1) if match else raw).strip().rstrip(";")


def _check_qlora(qlora):
    if qlora and importlib.util.find_spec("bitsandbytes") is None:
        raise RuntimeError("Install bitsandbytes>=0.45.0,<1 to enable --qlora")


def _load_checkpoint(model_key, *, qlora=False, training=False):
    """Share local-only placement and quantization across inference and training."""
    os.environ.setdefault("USE_TF", "0")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    _check_qlora(qlora)
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    folder = model_path(model_key)
    if not is_model_cached(model_key):
        raise RuntimeError(f"Model '{model_key}' is not cached in {folder}. Run: python -m faultline.evaluation.taxi_lab.fetch --models {model_key}")

    device = "cuda" if torch.cuda.is_available() else "cpu"
    dtype = torch.float16 if device == "cuda" else torch.float32
    options = dict(local_files_only=True, use_safetensors=True, low_cpu_mem_usage=True)
    if training or qlora:
        dtype = torch.bfloat16 if device == "cuda" and torch.cuda.is_bf16_supported() else torch.float16
        options["device_map"] = {"": 0 if device == "cuda" else "cpu"}
    if qlora:
        from transformers import BitsAndBytesConfig
        options["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True, bnb_4bit_quant_type="nf4", bnb_4bit_compute_dtype=dtype,
            bnb_4bit_use_double_quant=True,
        )
    tokenizer = AutoTokenizer.from_pretrained(folder, local_files_only=True)
    model = AutoModelForCausalLM.from_pretrained(folder, dtype=dtype, **options)
    if "device_map" not in options:
        model = model.to(device)
    return model, tokenizer, device


def load_local_model(model_key: str = "qwen-1.5b", *, qlora: bool = False):
    """Load a pinned local HuggingFace checkpoint and return (generate, meta, cleanup)."""
    os.environ.setdefault("USE_TF", "0")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    model, tokenizer, device = _load_checkpoint(model_key, qlora=qlora)
    import torch

    spec = LOCAL_MODELS[model_key]
    model.eval()

    @torch.inference_mode()
    def generate(messages, max_new_tokens: int = 220, temperature=None, top_p=None):
        prompt = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = tokenizer(prompt, return_tensors="pt").to(device)
        start = time.perf_counter()
        output = model.generate(
            **inputs,
            max_new_tokens=max_new_tokens,
            do_sample=False,
            pad_token_id=tokenizer.eos_token_id,
        )
        tokens = output[0, inputs.input_ids.shape[1]:]
        raw = tokenizer.decode(tokens, skip_special_tokens=True).strip()
        return {
            "sql": _extract_sql(raw),
            "raw": raw,
            "prompt_tokens": int(inputs.input_ids.shape[1]),
            "tokens": int(len(tokens)),
            "ms": round(1000 * (time.perf_counter() - start)),
        }

    meta = {
        "model_key": spec.id,
        "label": spec.label,
        "params_b": spec.params_b,
        "model": spec.repo,
        "revision": spec.revision,
        "device": torch.cuda.get_device_name() if device == "cuda" else "CPU",
        "torch": str(torch.__version__),
        "qlora": qlora,
    }

    def cleanup():
        nonlocal model, tokenizer
        del model
        del tokenizer
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()

    return generate, meta, cleanup


def load_openai_compatible(model_name: str, base_url: str | None = None, api_key: str | None = None):
    """Pluggable OpenAI-compatible Chat Completions adapter (OpenAI, vLLM, Ollama, LiteLLM)."""
    endpoint = (base_url or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    token = api_key or os.environ.get("OPENAI_API_KEY") or ""
    if not token and "localhost" not in endpoint and "127.0.0.1" not in endpoint:
        raise RuntimeError("Set OPENAI_API_KEY before calling a remote OpenAI-compatible endpoint.")

    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def generate(messages, max_new_tokens: int = 220):
        start = time.perf_counter()
        res = requests.post(
            f"{endpoint}/chat/completions",
            headers=headers,
            json={
                "model": model_name,
                "messages": messages,
                "temperature": 0,
                "max_tokens": max_new_tokens,
            },
            timeout=120,
        )
        res.raise_for_status()
        body = res.json()
        raw = (body["choices"][0]["message"]["content"] or "").strip()
        usage = body.get("usage") or {}
        return {
            "sql": _extract_sql(raw),
            "raw": raw,
            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
            "tokens": int(usage.get("completion_tokens", 0)),
            "ms": round(1000 * (time.perf_counter() - start)),
        }

    meta = {
        "model_key": model_name,
        "label": model_name,
        "model": model_name,
        "provider": "openai_compatible",
        "endpoint": endpoint,
    }
    return generate, meta, lambda: None
