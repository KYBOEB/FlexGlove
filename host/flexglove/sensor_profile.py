"""Версионированное назначение сенсоров. Старые настройки не мигрируют неявно."""
from copy import deepcopy

JOINT_VERSION = "joints-v1"
LEGACY_VERSION = "finger-bend-v1"
DEFAULT_JOINT_MAP = [
    {"finger": finger, "joint": joint}
    for finger in ("index", "middle") for joint in (1, 2, 3)
]
EFFECTS = {"none": [], "attention": ["👆", "💡"], "talk": ["✌️", "💬"], "together": ["✊", "✨"]}


def validate_joint_map(value: list) -> list:
    if len(value) != 6:
        raise ValueError("Нужны назначения всех шести каналов S1–S6 (или null — не используется)")
    seen = set()
    for target in value:
        if target is None:
            continue
        if (not isinstance(target, dict) or set(target) != {"finger", "joint"}
                or target["finger"] not in ("thumb", "index", "middle")
                or type(target["joint"]) is not int or target["joint"] not in (1, 2, 3)):
            raise ValueError("Выберите большой, указательный или средний палец и сустав 1–3")
        key = (target["finger"], target["joint"])
        if key in seen:
            raise ValueError("Два канала не могут измерять один сустав")
        seen.add(key)
    return deepcopy(value)
