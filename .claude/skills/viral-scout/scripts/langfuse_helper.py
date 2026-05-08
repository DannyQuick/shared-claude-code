"""Shared Langfuse initialization and prompt loading for viral-scout."""
import os
from pathlib import Path
import re

_langfuse = None
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

def get_langfuse():
    global _langfuse
    if _langfuse is not None:
        return _langfuse
    try:
        from config import LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY, LANGFUSE_HOST
        pk = LANGFUSE_PUBLIC_KEY or os.environ.get("LANGFUSE_PUBLIC_KEY", "")
        sk = LANGFUSE_SECRET_KEY or os.environ.get("LANGFUSE_SECRET_KEY", "")
        host = LANGFUSE_HOST or os.environ.get("LANGFUSE_BASE_URL", "https://us.cloud.langfuse.com")
        if not pk or not sk:
            _langfuse = False
            return False
        from langfuse import Langfuse
        _langfuse = Langfuse(public_key=pk, secret_key=sk, host=host)
        return _langfuse
    except Exception:
        _langfuse = False
        return False

def fetch_prompt(name, version=None, label=None, local_fallback=True):
    """Fetch a named prompt from Langfuse, then local prompts/{name}.txt.

    Returns the prompt template string, or None if Langfuse is not configured
    and no local file exists.
    """
    lf = get_langfuse()
    if lf:
        try:
            kwargs = {"name": name}
            if version is not None:
                kwargs["version"] = version
            if label is not None:
                kwargs["label"] = label
            prompt_obj = lf.get_prompt(**kwargs)
            return prompt_obj.prompt
        except Exception as e:
            print(f"[langfuse] Failed to fetch prompt '{name}': {e}")

    if local_fallback:
        return load_local_prompt(name)
    return None


def create_prompt(name, prompt_text, labels=None, tags=None):
    """Register a new prompt version in Langfuse.

    Returns the created prompt object, or None on failure.
    """
    lf = get_langfuse()
    if not lf:
        return None
    try:
        kwargs = {"name": name, "prompt": prompt_text}
        if labels:
            kwargs["labels"] = labels
        if tags:
            kwargs["tags"] = tags
        return lf.create_prompt(**kwargs)
    except Exception as e:
        print(f"[langfuse] Failed to create prompt '{name}': {e}")
        return None


def load_local_prompt(name):
    """Load a bundled local prompt template."""
    path = PROMPTS_DIR / f"{name}.txt"
    if path.exists():
        return path.read_text()
    return None


def compile_local_template(template, variables):
    """Compile {{variable}} placeholders with string values."""
    def repl(match):
        key = match.group(1).strip()
        return str(variables.get(key, match.group(0)))

    return re.sub(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}", repl, template)


def compile_prompt(name, variables, version=None, label=None, local_fallback=True):
    """Fetch and compile a prompt through Langfuse or bundled prompt files.

    Uses Langfuse's native .compile() when available. Local fallback keeps Phase 2
    and Phase 3 runnable without Langfuse credentials or network access to
    Langfuse.
    """
    lf = get_langfuse()
    if lf:
        try:
            kwargs = {"name": name}
            if version is not None:
                kwargs["version"] = version
            if label is not None:
                kwargs["label"] = label
            prompt_obj = lf.get_prompt(**kwargs)
            return prompt_obj.compile(**variables)
        except Exception as e:
            print(f"[langfuse] Failed to compile prompt '{name}': {e}")

    if not local_fallback:
        return None
    template = load_local_prompt(name)
    if not template:
        print(f"[prompts] Missing local prompt '{name}' at {PROMPTS_DIR / (name + '.txt')}")
        return None
    return compile_local_template(template, variables)


def flush():
    lf = get_langfuse()
    if lf:
        try:
            lf.flush()
        except Exception:
            pass
