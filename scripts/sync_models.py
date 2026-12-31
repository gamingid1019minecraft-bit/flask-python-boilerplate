"""Write the backend's free model catalogue into main.py and extra_providers.py."""
import json
import re
import sys
import urllib.request

URL = "https://ilmcoreback.vercel.app/models/catalog"
FILES = {
    "main.py": {"groq", "google", "openrouter", "together", "cloudflare"},
    "extra_providers.py": {"zai", "nvidia", "mistral"},
}
# The ids end up in Python source, so accept only characters a model id can contain.
SAFE_ID = re.compile(r"[A-Za-z0-9@][A-Za-z0-9._:/@-]{0,119}")
BLOCK = re.compile(r"(# BEGIN AUTO MODELS[^\n]*\n).*?(# END AUTO MODELS)", re.DOTALL)


def rewrite(source, models, providers):
    nl = "\r\n" if "\r\n" in source else "\n"
    outside = BLOCK.sub("", source)
    mine = sorted(
        (m["provider"], m["model_id"], bool(m["vision"])) for m in models
        if m["provider"] in providers and SAFE_ID.fullmatch(m["model_id"])
        and f'("{m["provider"]}", "{m["model_id"]}")' not in outside
    )
    lines = []
    for name, chosen in (("AUTO_TEXT_MODELS", mine), ("AUTO_IMAGE_MODELS", [m for m in mine if m[2]])):
        lines.append(f"{name} = [")
        lines += [f"    ({json.dumps(p)}, {json.dumps(i)})," for p, i, _ in chosen]
        lines.append("]")
    body = "".join(line + nl for line in lines)
    result, count = BLOCK.subn(lambda match: match[1] + body + match[2], source)
    if count != 1:
        raise RuntimeError("AUTO MODELS block not found")
    return result


def main():
    with urllib.request.urlopen(URL, timeout=60) as response:
        models = json.load(response)["models"]
    if not models:
        print("Catalogue is empty; leaving the files unchanged.")
        return 0
    for path, providers in FILES.items():
        with open(path, encoding="utf-8", newline="") as handle:
            source = handle.read()
        updated = rewrite(source, models, providers)
        compile(updated, path, "exec")  # never write a file that would not start
        with open(path, "w", encoding="utf-8", newline="") as handle:
            handle.write(updated)
        print(f"{path}: {'updated' if updated != source else 'no change'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
