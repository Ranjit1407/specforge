import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def _models() -> list[str]:
    primary = os.environ.get("PRIMARY_MODEL", "google/gemma-4-31b-it:free")
    fallbacks = os.environ.get("FALLBACK_MODEL", "google/gemma-4-26b-a4b-it:free").split(",")
    return list(dict.fromkeys(m.strip() for m in [primary, *fallbacks] if m.strip()))


def _ollama_models() -> list[str]:
    return list(dict.fromkeys(m.strip() for m in os.environ.get("OLLAMA_MODEL", "").split(",") if m.strip()))


LLM_MODES = {
    "normal": "OpenRouter models first, then the local Ollama model if they fail",
    "ollama": "local Ollama model only, no OpenRouter calls",
}


@dataclass
class Settings:
    # "normal": OpenRouter models with the Ollama fallback. "ollama": Ollama models only.
    llm_mode: str = "normal"
    api_key: str = field(default_factory=lambda: os.environ.get("OPENROUTER_API_KEY", ""))
    models: list[str] = field(default_factory=_models)
    base_url: str = "https://openrouter.ai/api/v1"
    request_timeout: float = 300.0
    # Local Ollama models, used when every OpenRouter model has failed or its quota is used up.
    ollama_models: list[str] = field(default_factory=_ollama_models)
    ollama_url: str = field(default_factory=lambda: os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/"))
    ollama_num_ctx: int = field(default_factory=lambda: int(os.environ.get("OLLAMA_NUM_CTX", "32768")))
    ollama_max_tokens: int = 8192
    ollama_timeout: float = 1800.0
    max_attempts: int = 8
    # Model requests sent at the same time; free-tier rate limits make more than 3-4 counterproductive.
    parallel_calls: int = field(default_factory=lambda: int(os.environ.get("PARALLEL_CALLS", "3")))
    cache_dir: Path = Path(__file__).resolve().parent.parent / ".cache"
    use_cache: bool = True
    use_dense: bool = True
    dedup: str = "content"
    chunk_words: int = 220
    chunk_overlap: int = 40
    top_k: int = 6
    max_context_chunks: int = 16
    # Documents up to this size are read in full by the Scope Analyst (~80K tokens); larger sets are digested in parts.
    full_context_words: int = 60000
    sweep_batch_words: int = 8000
    # FRD.docx is condensed until its estimated length fits; 0 means no limit. FRD_full.docx keeps everything.
    max_pages: int = 100
