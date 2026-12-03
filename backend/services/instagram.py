"""Validation for public-facing Instagram copy (internal planning labels stay local)."""
import re


def require_english_copy(value: str, label: str) -> str:
    if not isinstance(value, str) or not re.search(r"[a-zA-Z]", value) or re.search(
        r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]", value
    ):
        raise ValueError(f"Instagram 的{label}需要英文，请检查大纲或重新生成。")
    return value
