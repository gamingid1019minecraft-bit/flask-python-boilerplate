"""Extra FREE AI providers for IlmCoreAI (checked Dec 2026).

Hooked into main.py with ONE line, placed right after get_client_for_provider():

    from extra_providers import install_extra_providers; install_extra_providers(globals())

Each provider is skipped automatically when its API key is missing, so nothing breaks
if you only add some of the keys. Add the keys to .env / Vercel environment variables:

    ZAI_API_KEY=...        # z.ai  (https://z.ai/manage-apikey/apikey-list)
    NVIDIA_API_KEY=nvapi-...   # NVIDIA NIM (https://build.nvidia.com/settings/api-keys)
    MISTRAL_API_KEY=...    # Mistral La Plateforme "Experiment" free plan

Already covered in main.py (nothing to add): Groq (gpt-oss-120b, gpt-oss-20b, qwen3.8-27b are the
only free chat models left, llama-3.x was retired 16 Aug 2026), Google Gemini, OpenRouter :free,
Together, Cloudflare. Not added: Cerebras (permanent free tier ended Jul 2026, now a 30-day trial).
"""
import os

from openai import OpenAI


def _key(*names):
    for n in names:
        v = os.getenv(n)
        if v:
            return v.strip()
    return None


ZAI_API_KEY = _key("ZAI_API_KEY", "ZHIPU_API_KEY", "GLM_API_KEY")
NVIDIA_API_KEY = _key("NVIDIA_API_KEY", "NVIDIA_NIM_API_KEY")
MISTRAL_API_KEY = _key("MISTRAL_API_KEY")

# (provider name, base url, api key)
_PROVIDERS = {
    "zai": ("https://api.z.ai/api/paas/v4/", ZAI_API_KEY),
    "nvidia": ("https://integrate.api.nvidia.com/v1", NVIDIA_API_KEY),
    "mistral": ("https://api.mistral.ai/v1", MISTRAL_API_KEY),
}

# Z.ai free models: GLM-4.7-Flash, GLM-4.5-Flash (text) and GLM-4.6V-Flash (vision) cost $0.
ZAI_TEXT = ["glm-4.7-flash", "glm-4.5-flash"]
ZAI_VISION = ["glm-4.6v-flash"]

# NVIDIA NIM "Free Endpoint" models (free for prototyping with a free developer key).
NVIDIA_TEXT = [
    "z-ai/glm-5.3-flash",
    "nvidia/nemotron-3-ultra-550b-a55b",
    "deepseek-ai/deepseek-v4.1-flash",
    "nvidia/nemotron-3-super-120b-a12b",
    "nvidia/nemotron-3.5-lightning-30b-a3b",
    "google/gemma-4-31b-it",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "poolside/laguna-xs-2.1",
    "minimaxai/minimax-m3.1-flash",
    "moonshotai/kimi-k3.1-pro",
    "stepfun-ai/step-5-preview",
    "nvidia/nemotron-3.5-super-vl-120b-a12b",
    "nvidia/nemotron-3.5-bolt-e4b",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
]
NVIDIA_VISION = ["google/gemma-4-31b-it", "z-ai/glm-5.3-flash", "nvidia/nemotron-3.5-super-vl-120b-a12b"]

# Mistral free "Experiment" plan (needs phone verification + opting in to data training).
MISTRAL_TEXT = ["mistral-large-latest", "mistral-medium-latest", "mistral-small-latest"]
MISTRAL_VISION = ["mistral-small-latest"]

# BEGIN AUTO MODELS (rewritten daily by scripts/sync_models.py, do not edit by hand)
AUTO_TEXT_MODELS = [
]
AUTO_IMAGE_MODELS = [
]
# END AUTO MODELS

MAX_TOKENS = {"zai": 8192, "nvidia": 8192, "mistral": 8192}


def _build_clients():
    clients = {}
    for name, (base_url, key) in _PROVIDERS.items():
        if key:
            clients[name] = OpenAI(api_key=key, base_url=base_url)
        else:
            print(f"⚠️ {name.upper()} API key not set — {name} models will be skipped.")
    return clients


def _insert_before_cloudflare(chain, new_items):
    """Put new models after the fast/smart ones but before the Cloudflare tail (last resort)."""
    existing = set(chain)
    new_items = [m for m in new_items if m not in existing]
    idx = next((i for i, m in enumerate(chain) if m[0] == "cloudflare"), len(chain))
    return chain[:idx] + new_items + chain[idx:]


def install_extra_providers(g):
    """g = globals() of main.py. Extends TEXT_MODELS / IMAGE_MODELS in place and wraps
    get_client_for_provider so the new providers work in the normal streaming loop."""
    clients = _build_clients()
    if not clients:
        return

    text_new = (
        [("zai", m) for m in ZAI_TEXT]
        + [("nvidia", m) for m in NVIDIA_TEXT]
        + [("mistral", m) for m in MISTRAL_TEXT]
    )
    vision_new = (
        [("zai", m) for m in ZAI_VISION]
        + [("nvidia", m) for m in NVIDIA_VISION]
        + [("mistral", m) for m in MISTRAL_VISION]
    )
    text_new += [m for m in AUTO_TEXT_MODELS if m not in text_new]
    vision_new += [m for m in AUTO_IMAGE_MODELS if m not in vision_new]
    text_new = [m for m in text_new if m[0] in clients]
    vision_new = [m for m in vision_new if m[0] in clients]

    # mutate the lists in place so every existing reference sees the new models
    g["TEXT_MODELS"][:] = _insert_before_cloudflare(g["TEXT_MODELS"], text_new)
    g["IMAGE_MODELS"][:] = _insert_before_cloudflare(g["IMAGE_MODELS"], vision_new)
    g["MAX_TOKENS_BY_PROVIDER"].update({k: v for k, v in MAX_TOKENS.items() if k in clients})

    _original = g["get_client_for_provider"]

    def get_client_for_provider(provider):
        return clients.get(provider) or _original(provider)

    g["get_client_for_provider"] = get_client_for_provider
    print("✅ Extra providers loaded: " + ", ".join(sorted(clients)))
