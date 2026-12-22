"""Style fidelity, subject relevance and keeping the selection through generation."""
from itertools import islice

import pytest

from backend.services.reference_ranking import STYLE_CUES, cues
from backend.services.visual_research import (
    _metadata, bind_references, feature_index, ranked_references, resolve_references,
)
from backend.style_profiles import GLUMOO_STYLES


def top(topic, style):
    return list(islice(ranked_references(_metadata(), topic, style), 6))


def test_all_styles_are_distinct_and_repeatable():
    assert set(GLUMOO_STYLES) == {f"glumoo_{i}" for i in STYLE_CUES}
    selections = set()
    for style in ["glumoo", *GLUMOO_STYLES]:
        picks = top("窗边给猫梳毛", style)
        assert picks == top("窗边给猫梳毛", style)
        assert len({_metadata()[p["id"]]["group"] for p in picks}) == 6
        selections.add(tuple(p["id"] for p in picks))
    assert len(selections) == 23


@pytest.mark.parametrize("topic,animal", [
    ("窗边给猫梳毛", "猫"), ("a kitten at home", "猫"), ("金毛梳毛", "狗"), ("puppy at home", "狗")
])
def test_daylight_matches_subject_in_both_languages(topic, animal):
    picks = top(topic, "glumoo_2")
    assert all(animal in p["match"] and not p["different_pet"] for p in picks)
    assert all(2 in feature_index()[p["id"]]["styles"] for p in picks)


def test_sparse_style_marks_transferable_cues_and_subject_mismatch():
    picks = top("窗边给猫梳毛", "glumoo_5")
    assert all("猫" in p["reason"] and "户外" in p["match"] for p in picks[:2])
    assert all(p["different_pet"] for p in picks if "狗" in cues(p["reason"]) and "猫" not in cues(p["reason"]))
    assert all(p["basis"] == "风格自带示例" for p in top("书房", "glumoo_22")[:2])
    assert "狗" not in cues("category dogwood")
    assert "猫" not in cues("category")


def test_pinned_and_rejected_groups_stay_out_of_refill():
    index = _metadata()
    old = top("草地野餐", "glumoo_5")
    lock = old[2]["id"]
    skipped = [p["id"] for p in old if p["id"] != lock]
    new = list(islice(ranked_references(index, "草地野餐", "glumoo_5", skipped, selected=[lock]), 5))
    assert not {index[p["id"]]["group"] for p in old} & {index[p["id"]]["group"] for p in new}


def test_style_only_refresh_and_confirm_keep_order(client, monkeypatch, tmp_path):
    monkeypatch.setenv("HISTORY_DIR", str(tmp_path))
    path = "/api/studio/references"
    first = client.post(path, json={"style": "glumoo_21"}).json["items"]
    ids = [p["id"] for p in first]
    second = client.post(path, json={"style": "glumoo_21", "selected_ids": ids[:1], "excluded_ids": ids[1:]}).json["items"]
    assert second[0] == first[0]
    assert {p["id"] for p in second} & set(ids) == {ids[0]}
    _, final = resolve_references("", "glumoo_21", selected_ids=[p["id"] for p in second])
    assert final == second
    assert client.post(path, json={"style": "glumoo", "excluded_ids": "bad"}).status_code == 400
    assert client.post(path, json={"style": "glumoo", "topic": []}).status_code == 400


def test_one_photo_per_page_keeps_explicit_bindings_and_does_not_copy_other_pet():
    pages = [{"type":"content", "content":s} for s in
             ["主参考图序号：3", "主参考图：3", "无编号", "参考图 #1", "参考图编号：６", "主参考图：2"]]
    dog = next(k for k,v in feature_index().items() if v["group"] == 2)
    bind_references(pages, [dog], "猫", "glumoo_5")
    assert [p["reference_number"] for p in pages] == [3, 4, 5, 1, 6, 2]
    assert "必须按用户主题" in pages[4]["reference_guidance"]
    assert not any(p["reference_guidance"] for p in pages[:4])


@pytest.mark.parametrize("topic", [
    "窗边给金毛梳毛的十分钟，居家日常，不写功效或喂食剂量。",
    "brushing a golden retriever at home by the window, avoid feeding scenes",
])
def test_negative_instructions_do_not_promote_feeding(topic):
    picks = top(topic, "glumoo_2")
    assert len(picks) == 6
    assert all("喂食" not in cues(p["reason"]) for p in picks)
    assert all("狗" in p["match"] for p in picks)
    assert "梳毛" in picks[0]["match"]
    assert sum("金毛" in p["match"] for p in picks) >= 2
    assert all(not p["id"].startswith("053e530eb5c99173") for p in picks)


def test_keep_explicit_subject_across_negative_clauses():
    from backend.services.reference_ranking import brief_cues
    _, wanted, excluded = brief_cues("不拍猫，只拍金毛在家喂食，不写喂食剂量")
    assert "狗" in wanted and "喂食" in wanted and "猫" in excluded
