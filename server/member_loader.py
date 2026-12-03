# member_loader.py
"""member.jsonを読み込み、メンバーデータへのアクセスを提供する"""
import re
import json
from pathlib import Path

from config import config

_MEMBER_JSON_PATH = Path(config.JSON_DIR) / "member.json"
MASTER_LABEL = "マスター"
MASTER_MASK_LABEL = "[マスター]"
OTHER_LABEL = "その他"
_FULLWIDTH_DIGITS = str.maketrans("0123456789", "０１２３４５６７８９")

_member_cache_key: tuple[str, int, int, int] | None = None
_member_cache_data: dict | None = None
_mask_cache_key: tuple[str, int, int, int] | None = None
_mask_cache_items: tuple[tuple[str, str], ...] = ()
_unmask_cache_key: tuple[str, int, int, int] | None = None
_unmask_cache_items: tuple[tuple[str, str], ...] = ()


def clear_member_cache() -> None:
    """メンバー情報・マスク置換テーブルのキャッシュをクリアする。"""
    global _member_cache_key, _member_cache_data
    global _mask_cache_key, _mask_cache_items
    global _unmask_cache_key, _unmask_cache_items
    _member_cache_key = None
    _member_cache_data = None
    _mask_cache_key = None
    _mask_cache_items = ()
    _unmask_cache_key = None
    _unmask_cache_items = ()


def _current_member_stat_key() -> tuple[str, int, int, int] | None:
    try:
        st = _MEMBER_JSON_PATH.stat()
    except OSError:
        return None
    return (str(_MEMBER_JSON_PATH), st.st_mtime_ns, st.st_size, st.st_ctime_ns)


def _default_master() -> dict:
    return {
        "name": "",
        "notes": "",
        "interests": [],
        "line_user_id": "",
        "discord_user_id": "",
    }


def _normalize_data(data: dict | None) -> dict:
    raw = data if isinstance(data, dict) else {}

    master = raw.get("master")
    if not isinstance(master, dict):
        master = _default_master()

    family = raw.get("family", [])
    if not isinstance(family, list):
        family = []

    friends = raw.get("friends", [])
    if not isinstance(friends, list):
        friends = []

    return {
        "master": master,
        "family": family,
        "friends": friends,
    }


def load_member_data() -> dict:
    global _member_cache_key, _member_cache_data
    key = _current_member_stat_key()
    if key is None:
        clear_member_cache()
        return {"master": _default_master(), "family": [], "friends": []}
    if _member_cache_key == key and _member_cache_data is not None:
        return _member_cache_data
    with open(_MEMBER_JSON_PATH, "r", encoding="utf-8") as f:
        data = _normalize_data(json.load(f))
    _member_cache_key = key
    _member_cache_data = data
    return data


def get_primary_name(member: dict) -> str:
    """name の最初の1つを返す（表示・照合の基準名）"""
    name = member.get("name", "")
    return name[0] if isinstance(name, list) else name


def get_all_names(member: dict) -> list:
    """name の全バリアントをリストで返す（マスク用）"""
    name = member.get("name", "")
    if isinstance(name, list):
        return [n for n in name if n]
    return [name] if name else []


def get_primary_call(member: dict) -> str:
    """call の最初の1つを返す（通知メッセージ等で使う表示名）"""
    call = member.get("call", "")
    return call[0] if isinstance(call, list) else call


def _to_fullwidth_digits(text: str) -> str:
    return str(text).translate(_FULLWIDTH_DIGITS)


def _label_variants(label: str) -> list[str]:
    """ラベルの揺れを吸収するための候補を返す"""
    bare = label.removeprefix("[").removesuffix("]")
    bare_fullwidth = _to_fullwidth_digits(bare)
    variants = {
        label,
        bare,
        f"[{bare_fullwidth}]",
        f"［{bare}］",
        f"［{bare_fullwidth}］",
        bare_fullwidth,
    }
    return [variant for variant in variants if variant]


def find_by_user_id(user_id: str, data: dict | None = None) -> dict | None:
    if not user_id:
        return None
    members = load_member_data() if data is None else data
    all_members = [members.get("master", _default_master())] + members.get("family", [])
    for member in all_members:
        if member.get("line_user_id") == user_id:
            return member
        if member.get("discord_user_id") == user_id:
            return member
    return None


def get_call_name_by_user_id(user_id: str, default: str = "", data: dict | None = None) -> str:
    member = find_by_user_id(user_id, data=data)
    if not member:
        return default
    return get_primary_call(member) or get_primary_name(member) or default


def get_speaker_patterns(data: dict | None = None) -> list:
    """
    話者判定用パターンを返す
    [(patterns_list, call_name, speaker_id), ...]
    例: (["あら", "かしら"], "お母さん", "family1")
    """
    members = load_member_data() if data is None else data
    result = []
    for i, member in enumerate(members.get("family", []), 1):
        patterns = [p for p in member.get("speech_patterns", []) if p]
        call = get_primary_call(member)
        result.append((patterns, call, f"family{i}"))
    return result


def get_family_call_map(data: dict | None = None) -> dict:
    """speaker_id → call_name のマッピングを返す"""
    members = load_member_data() if data is None else data
    return {
        f"family{i}": get_primary_call(member)
        for i, member in enumerate(members.get("family", []), 1)
    }


def get_speaker_label_map(data: dict | None = None) -> dict:
    """speaker_id → 表示ラベル のマッピングを返す"""
    members = load_member_data() if data is None else data
    return {
        **get_family_call_map(members),
        "other": OTHER_LABEL,
        "master": MASTER_LABEL,
    }


def get_speaker_mask_label_map(data: dict | None = None) -> dict:
    """speaker_id → AI向けマスクラベル のマッピングを返す"""
    members = load_member_data() if data is None else data
    labels = {"other": OTHER_LABEL, "master": MASTER_MASK_LABEL}
    for i, _member in enumerate(members.get("family", []), 1):
        labels[f"family{i}"] = f"[家族{i}]"
    for i, _member in enumerate(members.get("friends", []), 1):
        labels[f"friend{i}"] = f"[友達{i}]"
    return labels


def get_mask_replacements(data: dict | None = None) -> dict:
    """mask_names用: {実名: ラベル}"""
    members = load_member_data() if data is None else data
    master = members.get("master", _default_master())
    family = members.get("family", [])
    friends = members.get("friends", [])
    rep = {}
    for name in get_all_names(master):
        rep[name] = MASTER_MASK_LABEL
    for i, member in enumerate(family, 1):
        for name in get_all_names(member):
            rep[name] = f"[家族{i}]"
    for i, friend in enumerate(friends, 1):
        name = friend.get("name", "")
        if name and name != "友達の呼び名":
            rep[name] = f"[友達{i}]"
    return rep


def get_unmask_replacements(data: dict | None = None) -> dict:
    """unmask_names用: {ラベル: 復元表示名}"""
    members = load_member_data() if data is None else data
    master = members.get("master", _default_master())
    family = members.get("family", [])
    friends = members.get("friends", [])
    rep = {}
    master_name = get_primary_name(master)
    if master_name:
        for label in _label_variants(MASTER_MASK_LABEL):
            rep[label] = master_name
    for i, member in enumerate(family, 1):
        name = get_primary_call(member) or get_primary_name(member)
        if name:
            for label in _label_variants(f"[家族{i}]"):
                rep[label] = name
    for i, friend in enumerate(friends, 1):
        name = friend.get("name", "")
        if name and name != "友達の呼び名":
            for label in _label_variants(f"[友達{i}]"):
                rep[label] = name
    return rep


def has_line_users() -> bool:
    members = load_member_data()
    for member in [members.get("master", _default_master())] + members.get("family", []):
        if member.get("line_user_id"):
            return True
    return False


def has_discord_users() -> bool:
    members = load_member_data()
    for member in [members.get("master", _default_master())] + members.get("family", []):
        if member.get("discord_user_id"):
            return True
    return False


def to_hira(s: str) -> str:
    """カタカナをひらがなへ正規化する。"""
    return ''.join(
        chr(ord(c) - 0x60) if 'ァ' <= c <= 'ン' else c
        for c in s
    )


def _to_hira(s: str) -> str:
    return to_hira(s)


def _sorted_mask_items(data: dict) -> tuple[tuple[str, str], ...]:
    replacements = {}
    for name, label in get_mask_replacements(data).items():
        replacements[name] = label
        replacements[to_hira(name)] = label

    # 助詞や敬称が後続しても確実に隠すため、境界判定よりも長い名前から順に
    # 文字列置換する。アシスタント名は replacement 対象に含めない。
    return tuple(
        (name, replacements[name])
        for name in sorted({n for n in replacements if n}, key=len, reverse=True)
    )


def _sorted_unmask_items(data: dict) -> tuple[tuple[str, str], ...]:
    replacements = get_unmask_replacements(data)
    return tuple(
        (label, replacements[label])
        for label in sorted({label for label in replacements if label}, key=len, reverse=True)
    )


def mask_names(text: str, data: dict | None = None) -> str:
    """家族・マスターの名前をラベルに置換（アシスタント名は対象外）"""
    global _mask_cache_key, _mask_cache_items
    if data is None:
        loaded = load_member_data()
        key = _member_cache_key
        if key is not None and _mask_cache_key == key:
            items = _mask_cache_items
        else:
            items = _sorted_mask_items(loaded)
            if key is not None:
                _mask_cache_key = key
                _mask_cache_items = items
    else:
        items = _sorted_mask_items(data)

    for name, label in items:
        text = text.replace(name, label)
    return text


def unmask_names(text: str, data: dict | None = None) -> str:
    """ラベルを元の名前に戻す"""
    global _unmask_cache_key, _unmask_cache_items
    text = re.sub(r"\[/?section\]", "", text, flags=re.IGNORECASE)
    if data is None:
        loaded = load_member_data()
        key = _member_cache_key
        if key is not None and _unmask_cache_key == key:
            items = _unmask_cache_items
        else:
            items = _sorted_unmask_items(loaded)
            if key is not None:
                _unmask_cache_key = key
                _unmask_cache_items = items
    else:
        items = _sorted_unmask_items(data)

    for label, name in items:
        text = text.replace(label, name)
    return text
