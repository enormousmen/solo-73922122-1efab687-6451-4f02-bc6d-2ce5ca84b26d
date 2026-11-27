"""终端复盘只读 API（POST /api/terminal/replay）测试。

覆盖：收包校验（已发通告/不早于发送/同秒顺序/去重）、前缀期限从收包时刻起算、
首选优先 -> 最近更新 -> 前缀数值最小的选源、选定后无路由不改选、
换代与旧路由保留期限联动、两种断网原因、左闭右开分段与只读保证。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

OLD = "2001:db8:10:1::/64"
NEW = "2001:db8:20:2::/64"
ALPHA = "uplink-alpha"
BETA = "uplink-beta"
USUAL_VALID = 86_400
USUAL_PREF = 14_400


@pytest.fixture(autouse=True)
def _reset():
    r = client.post("/api/demo/reset")
    assert r.status_code == 200
    yield


def replay(start, end, receptions):
    r = client.post(
        "/api/terminal/replay",
        json={
            "start_seconds": start,
            "end_seconds": end,
            "receptions": receptions,
        },
    )
    return r


def advance(to):
    r = client.post("/api/clock/advance", json={"to": to})
    assert r.status_code == 200, r.text


def submit(**overrides):
    body = {
        "new_prefix": NEW,
        "new_uplink": BETA,
        "valid_lifetime_seconds": 7200,
        "preferred_lifetime_seconds": 3600,
    }
    body.update(overrides)
    r = client.post("/api/renumbering", json=body)
    assert r.status_code == 201, r.text
    return r.json()["order"]["id"]


def seg_brief(resp):
    data = resp.json()
    return [
        (
            s["start_seconds"],
            s["end_seconds"],
            s["status"],
            s["source_prefix"],
            s["uplink"],
            s["reason"],
        )
        for s in data["segments"]
    ]


def setup_cutover_with_ra():
    """t=100 发换代前 RA(seq2)；t=200 换代；t=200 发换代后 RA(seq3)；时钟推到 90000。"""
    advance(100)
    client.post("/api/ra/send", json={"note": "换代前照常 RA"})
    oid = submit()
    advance(200)
    client.post(f"/api/renumbering/{oid}/complete")
    client.post("/api/ra/send", json={"note": "换代后 RA"})
    advance(90_000)


# ---------------------------------------------------------------------- #
# 输入校验
# ---------------------------------------------------------------------- #
def test_reject_unknown_sequence():
    advance(100)
    r = replay(0, 100, [{"sequence": 99, "received_at": 0}])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "unknown_advertisement"


def test_reject_received_before_sent():
    advance(200)
    client.post("/api/ra/send")  # seq 2, sent_at=200
    r = replay(0, 200, [{"sequence": 2, "received_at": 50}])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "received_before_sent"


def test_reject_duplicate_sequence():
    advance(100)
    r = replay(
        0,
        100,
        [
            {"sequence": 1, "received_at": 0},
            {"sequence": 1, "received_at": 10},
        ],
    )
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "duplicate_reception"


def test_reject_bad_interval_and_end_beyond_now():
    advance(100)
    r = replay(100, 50, [{"sequence": 1, "received_at": 0}])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "bad_interval"

    r = replay(0, 100, [{"sequence": 1, "received_at": 100}])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "received_after_interval"

    # 恰好在 end 时刻（区间外）也不可见；end-1 则允许
    ok = replay(0, 100, [{"sequence": 1, "received_at": 99}])
    assert ok.status_code == 200
    boundary = replay(0, 100, [{"sequence": 1, "received_at": 100}])
    assert boundary.status_code == 422
    assert boundary.json()["error"]["code"] == "received_after_interval"

    r = replay(0, 10_000, [{"sequence": 1, "received_at": 0}])
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "interval_beyond_now"


def test_reject_empty_receptions_and_bad_shape():
    advance(10)
    r = client.post(
        "/api/terminal/replay",
        json={"start_seconds": 0, "end_seconds": 10, "receptions": []},
    )
    assert r.status_code == 422  # pydantic min_length

    r = client.post(
        "/api/terminal/replay",
        json={
            "start_seconds": -1,
            "end_seconds": 10,
            "receptions": [{"sequence": 1, "received_at": 0}],
        },
    )
    assert r.status_code == 422


# ---------------------------------------------------------------------- #
# 基础语义
# ---------------------------------------------------------------------- #
def test_terminal_starts_with_no_address_then_baseline_online():
    advance(100)
    r = replay(0, 100, [{"sequence": 1, "received_at": 10}])
    assert r.status_code == 200, r.text
    assert seg_brief(r) == [
        (0, 10, "offline", None, None, "no_valid_address"),
        (10, 100, "online", OLD, ALPHA, None),
    ]
    assert r.json()["summary"] == {
        "interval_seconds": 100,
        "online_seconds": 90,
        "offline_seconds": 10,
        "segment_count": 2,
    }


def test_lifetimes_count_from_reception_time_not_send_time():
    # 基线 RA t=0 发送，终端 t=1000 才收到：期限从 1000 起算
    advance(2000)
    r = replay(0, 2000, [{"sequence": 1, "received_at": 1000}])
    prefixes = {p["prefix"]: p for p in r.json()["known_prefixes_at_end"]}
    assert prefixes[OLD]["valid_until"] == 1000 + USUAL_VALID
    assert prefixes[OLD]["preferred_until"] == 1000 + USUAL_PREF
    assert prefixes[OLD]["updated_at"] == 1000


def test_receptions_before_interval_are_included():
    advance(500)
    # 收包在区间之前：分段仍从收包时刻起算，但区间 [200,500) 内一直在线，
    # 且返回结果保留区间前那段（50 起），说明收包确实计入了终端状态。
    r = replay(200, 500, [{"sequence": 1, "received_at": 50}])
    assert r.status_code == 200
    brief = seg_brief(r)
    assert brief == [(50, 500, "online", OLD, ALPHA, None)]
    # 区间内没有任何离线秒
    assert r.json()["summary"]["offline_seconds"] == 0
    assert r.json()["summary"]["online_seconds"] == 300


def test_half_open_interval_end_excludes_event_at_end():
    # preferred_until = 0 + 14400 恰等于 end，不应在区间内产生分段
    advance(USUAL_PREF)
    r = replay(0, USUAL_PREF, [{"sequence": 1, "received_at": 0}])
    assert seg_brief(r) == [(0, USUAL_PREF, "online", OLD, ALPHA, None)]


# ---------------------------------------------------------------------- #
# 选源规则
# ---------------------------------------------------------------------- #
def test_preferred_wins_over_deprecated_even_when_deprecated_is_newer():
    setup_cutover_with_ra()
    # t=400 只收到旧前缀条目（seq2，preferred=14400 仍首选）；
    # t=500 收到换代后 RA（seq3）：新前缀首选，旧前缀立刻弃用。
    r = replay(
        0,
        1000,
        [
            {"sequence": 2, "received_at": 400},
            {"sequence": 3, "received_at": 500},
        ],
    )
    assert r.status_code == 200, r.text
    brief = seg_brief(r)
    # 500 之后即使旧前缀更新时刻(400)在前、新前缀(500)在后，首选都是新前缀
    assert brief == [
        (0, 400, "offline", None, None, "no_valid_address"),
        (400, 500, "online", OLD, ALPHA, None),
        (500, 1000, "online", NEW, BETA, None),
    ]


def test_deprecated_tie_picks_numeric_smaller_prefix():
    setup_cutover_with_ra()
    # 同秒收到 seq2+seq3：旧前缀 preferred=0（被 seq3 覆盖），
    # 新前缀首选期 300..3900；3900 后两者都弃用且 updated_at 相同 -> 取数值小的旧前缀
    r = replay(
        0,
        5000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 300},
        ],
    )
    brief = seg_brief(r)
    assert brief == [
        (0, 300, "offline", None, None, "no_valid_address"),
        (300, 3900, "online", NEW, BETA, None),
        (3900, 5000, "online", OLD, ALPHA, None),
    ]


def test_same_second_receptions_follow_input_order():
    setup_cutover_with_ra()
    # 同秒两条：先 seq3（新前缀）再 seq2（旧前缀，仍首选）。
    # seq2 后旧前缀重新进入首选期，应改选旧前缀。
    r = replay(
        0,
        1000,
        [
            {"sequence": 3, "received_at": 300},
            {"sequence": 2, "received_at": 300},
        ],
    )
    brief = seg_brief(r)
    assert brief == [
        (0, 300, "offline", None, None, "no_valid_address"),
        (300, 1000, "online", OLD, ALPHA, None),
    ]
    # 反过来输入顺序则选新前缀
    r2 = replay(
        0,
        1000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 300},
        ],
    )
    assert seg_brief(r2)[-1] == (300, 1000, "online", NEW, BETA, None)


def test_recent_update_wins_among_same_class():
    # 验证“同类选最近更新的”：终端只知道新前缀时，重复收到 RA 会刷新期限，
    # 且首选期结束本身不改变选源结果（不产生分段）。
    setup_cutover_with_ra()  # 时钟到 90000；旧路由 86500 撤路
    # 再推进到 95000 后发 RA(seq4)，只含 NEW（OLD 已 withdrawn）
    advance(95_000)
    r4 = client.post("/api/ra/send", json={"note": "撤路后的 RA"})
    assert r4.status_code == 201
    seq4_entries = r4.json()["advertisement"]["prefixes"]
    assert [e["prefix"] for e in seq4_entries] == [NEW]
    advance(100_000)

    r = replay(
        0,
        100_000,
        [
            # 只收 seq3（t=200 发，含新旧两条，终端因此知道两个前缀）
            {"sequence": 3, "received_at": 300},
            # t=97000 收 seq4：只刷新新前缀，旧前缀期限不变
            {"sequence": 4, "received_at": 97_000},
        ],
    )
    assert r.status_code == 200, r.text
    new_state = next(p for p in r.json()["known_prefixes_at_end"] if p["prefix"] == NEW)
    # 新前缀期限从第二次收包时刻 97000 重新起算
    assert new_state["valid_until"] == 97_000 + 7200
    assert new_state["preferred_until"] == 97_000 + 3600
    assert new_state["updated_at"] == 97_000
    old_state = next(p for p in r.json()["known_prefixes_at_end"] if p["prefix"] == OLD)
    # 旧前缀只在 300 更新过，期限不被 seq4 影响（seq4 没提及它）
    assert old_state["updated_at"] == 300
    assert old_state["valid_until"] == 300 + USUAL_VALID - 100

    brief = seg_brief(r)
    # 关键：3900 新前缀首选期结束时，旧前缀仍有效但更新时刻相同，取数值小的 OLD；
    # 7500 新前缀失效后只剩 OLD；86500 路由撤路 -> 有址无路；86600 旧址失效 -> 无址；
    # 97000 收到 seq4，新前缀以更近的更新时刻“复活”。
    assert brief == [
        (0, 300, "offline", None, None, "no_valid_address"),
        (300, 3900, "online", NEW, BETA, None),
        (3900, 86500, "online", OLD, ALPHA, None),
        (86500, 86600, "offline", OLD, None, "no_outbound_route"),
        (86600, 97000, "offline", None, None, "no_valid_address"),
        (97000, 100000, "online", NEW, BETA, None),  # seq4 到达，新前缀复活
    ]


def test_recent_update_breaks_tie_between_two_deprecated_prefixes():
    # 可控时间线：cutover@200，两条换代后 RA(seq2,seq3) 都在 200 发送。
    client.post("/api/demo/reset")
    advance(200)
    oid = submit()
    client.post(f"/api/renumbering/{oid}/complete")
    client.post("/api/ra/send")  # seq2 at 200（NEW 首选 + OLD 弃用截断）
    client.post("/api/ra/send")  # seq3 at 200（同上）
    advance(6000)

    # t=300 同秒收到两条：两个前缀 updated_at 都是 300；
    # 3900 后新前缀首选期结束，两者都弃用且更新时刻并列 -> 取数值最小的旧前缀。
    r = replay(
        0,
        6000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 300},
        ],
    )
    assert r.status_code == 200
    assert seg_brief(r) == [
        (0, 300, "offline", None, None, "no_valid_address"),
        (300, 3900, "online", NEW, BETA, None),
        (3900, 6000, "online", OLD, ALPHA, None),
    ]

    # 同序号重复接收必须被拒绝（不能用重复收包来刷新更新时刻）
    dup = replay(
        0,
        6000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 2, "received_at": 5000},
        ],
    )
    assert dup.status_code == 422
    assert dup.json()["error"]["code"] == "duplicate_reception"

    # t=5000 才第一次收 seq3：新前缀 updated_at=5000（更近），反超旧前缀。
    r2 = replay(
        0,
        6000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 5000},
        ],
    )
    assert r2.status_code == 200
    assert seg_brief(r2) == [
        (0, 300, "offline", None, None, "no_valid_address"),
        (300, 3900, "online", NEW, BETA, None),
        (3900, 5000, "online", OLD, ALPHA, None),  # 并列 -> 数值最小
        (5000, 6000, "online", NEW, BETA, None),  # 更新时刻更近 -> 反超
    ]


# ---------------------------------------------------------------------- #
# 路由联动：换代、保留期限与两种断网原因
# ---------------------------------------------------------------------- #
def test_late_advertisement_full_timeline_has_both_offline_reasons():
    setup_cutover_with_ra()
    # 终端晚收到全部通告：t=300 同秒收 seq2(旧) 与 seq3(新)
    r = replay(
        0,
        90_000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 300},
        ],
    )
    assert r.status_code == 200, r.text
    brief = seg_brief(r)
    assert brief == [
        (0, 300, "offline", None, None, "no_valid_address"),
        (300, 3900, "online", NEW, BETA, None),
        (3900, 86500, "online", OLD, ALPHA, None),
        # 旧路由在 t=86500 撤路，但终端的旧地址有效期到 86600：
        # 有地址、无路由 —— 选定后不改选
        (86500, 86600, "offline", OLD, None, "no_outbound_route"),
        (86600, 90_000, "offline", None, None, "no_valid_address"),
    ]
    assert r.json()["old_route_deadline"] == 86500
    assert r.json()["cutover_at"] == 200
    # 86500 分段的路由状态是 withdrawn
    withdrawn_seg = next(s for s in r.json()["segments"] if s["reason"] == "no_outbound_route")
    assert withdrawn_seg["route_state"] == "withdrawn"
    assert r.json()["summary"]["offline_seconds"] == 300 + 100 + (90_000 - 86_600)


def test_terminal_that_never_hears_new_prefix_keeps_old_after_cutover():
    setup_cutover_with_ra()
    # 只收旧前缀通告 seq2（t=300）：换代不影响终端选源，旧址 retained 继续走 alpha
    r = replay(0, 90_000, [{"sequence": 2, "received_at": 300}])
    brief = seg_brief(r)
    assert brief == [
        (0, 300, "offline", None, None, "no_valid_address"),
        (300, 86500, "online", OLD, ALPHA, None),
        (86500, 86700, "offline", OLD, None, "no_outbound_route"),
        (86700, 90_000, "offline", None, None, "no_valid_address"),
    ]


def test_new_prefix_has_no_route_before_cutover():
    # 未换代时已发 RA 只有旧前缀：全区间旧前缀始终 active，cutover_at 为 None。
    advance(500)
    r = replay(0, 500, [{"sequence": 1, "received_at": 0}])
    assert r.status_code == 200
    assert r.json()["cutover_at"] is None
    assert seg_brief(r) == [(0, 500, "online", OLD, ALPHA, None)]


def test_selection_does_not_change_when_route_disappears():
    setup_cutover_with_ra()
    r = replay(
        0,
        90_000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 300},
        ],
    )
    # 撤路前后选中的都是 OLD（3900 之后一直是 OLD），只是 uplink 从 alpha 变 null
    segs = r.json()["segments"]
    retained = next(s for s in segs if s["start_seconds"] == 3900)
    withdrawn = next(s for s in segs if s["reason"] == "no_outbound_route")
    assert retained["source_prefix"] == withdrawn["source_prefix"] == OLD
    assert retained["uplink"] == ALPHA and withdrawn["uplink"] is None


# ---------------------------------------------------------------------- #
# 只读保证
# ---------------------------------------------------------------------- #
def test_replay_is_read_only():
    setup_cutover_with_ra()
    before = client.get("/api/state").json()
    r = replay(
        0,
        90_000,
        [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 300},
        ],
    )
    assert r.status_code == 200
    after = client.get("/api/state").json()
    assert after["clock"] == before["clock"]
    assert len(after["events"]) == len(before["events"])
    assert after["advertisements_sent"] == before["advertisements_sent"]
    assert after["routes"] == before["routes"]


def test_repeated_replay_is_deterministic():
    setup_cutover_with_ra()
    body = {
        "start_seconds": 0,
        "end_seconds": 90_000,
        "receptions": [
            {"sequence": 2, "received_at": 300},
            {"sequence": 3, "received_at": 300},
        ],
    }
    r1 = client.post("/api/terminal/replay", json=body).json()
    r2 = client.post("/api/terminal/replay", json=body).json()
    assert r1["segments"] == r2["segments"]
