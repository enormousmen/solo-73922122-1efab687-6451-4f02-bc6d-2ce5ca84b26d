"""终端侧复盘：给定复盘区间与终端收包记录，逐段回放源前缀选择与出站上联。

本模块是 *只读* 的：只读取 :class:`~app.engine.DrillStore` 中本轮已经发出的
RA、换代时刻和路由保留期限，不推进虚拟时钟、不写事件、不改变任何演练状态。

语义（与题目一一对应）
----------------------
1. 虚拟时钟：区间为整数秒的左闭右开区间 ``[start, end)``，且
   ``end <= store.now``；区间前（``t < start``）的收包同样计入终端状态。
2. 只接受本轮已发通告：收包记录里的 ``sequence`` 必须能在已发送 RA 中找到；
   收包时刻不得早于该 RA 的发送时刻；同秒多条按输入顺序处理。
3. 终端起初没有任何地址；每收到一条 RA，就用条目里的 preferred/valid
   lifetime 从 *收包时刻* 起算更新对应前缀的期限；RA 没提到的前缀沿用原期限。
4. 新连接在 *有效* 地址（``valid_until > t``）中优先选仍在首选期
   （``preferred_until > t``）的；同类选最近更新（``updated_at`` 最大）的；
   再并列取数值最小的前缀。选定之后即使该前缀没有出站路由也不改选。
5. 出站可用性结合实际换代时刻与旧路由保留期限判断：
   - 新前缀：换代时刻之前没有路由，换代之后经新上联 active；
   - 原前缀：换代前 active；换代后 retained 到已发 RA 承诺的最晚
     ``valid_until``，到期 withdrawn。
6. 断网区分两种原因：
   - ``no_valid_address``：没有任何仍在有效期内的地址；
   - ``no_outbound_route``：选中的源前缀在该时刻没有出站上联。
7. 收包、到期、换代即时生效；只在结果变化处切分；实现基于事件时刻扫描，
   不做逐秒遍历。
"""

from __future__ import annotations

import ipaddress
from typing import Any

from .engine import DrillError, iso_at


# ---------------------------------------------------------------------- #
# 终端前缀状态
# ---------------------------------------------------------------------- #
class _PrefixState:
    """终端视角下单个前缀的当前期限与最近更新时刻。"""

    __slots__ = ("prefix", "valid_until", "preferred_until", "updated_at", "update_index")

    def __init__(
        self,
        prefix: str,
        valid_until: int,
        preferred_until: int,
        updated_at: int,
        update_index: int,
    ) -> None:
        self.prefix = prefix
        self.valid_until = valid_until
        self.preferred_until = preferred_until
        self.updated_at = updated_at
        # 同秒收包时的输入序号，保证处理过程可解释；最终并列仍按前缀数值。
        self.update_index = update_index

    def is_valid(self, at: int) -> bool:
        return self.valid_until > at

    def is_preferred(self, at: int) -> bool:
        return self.preferred_until > at


def _prefix_numeric(prefix: str) -> int:
    return int(ipaddress.IPv6Network(prefix).network_address)


# ---------------------------------------------------------------------- #
# 输入校验
# ---------------------------------------------------------------------- #
def _validate_and_prepare(
    store: Any,
    start: int,
    end: int,
    receptions: list[dict[str, int]],
) -> list[dict[str, int]]:
    if not isinstance(start, int) or isinstance(start, bool) or start < 0:
        raise DrillError(422, "bad_interval", "start_seconds 必须是非负整数")
    if not isinstance(end, int) or isinstance(end, bool):
        raise DrillError(422, "bad_interval", "end_seconds 必须是整数")
    if end <= start:
        raise DrillError(
            422,
            "bad_interval",
            f"复盘区间左闭右开，必须满足 end_seconds({end}) > start_seconds({start})",
            {"start_seconds": start, "end_seconds": end},
        )
    if end > store.now:
        raise DrillError(
            422,
            "interval_beyond_now",
            f"结束时刻 {end} 不能晚于当前虚拟时间 {store.now}",
            {"end_seconds": end, "virtual_now": store.now},
        )

    if not isinstance(receptions, list):
        raise DrillError(422, "bad_receptions", "receptions 必须是数组")

    by_sequence = {ra["sequence"]: ra for ra in store.advertisements}
    seen: set[int] = set()
    prepared: list[dict[str, int]] = []
    for idx, item in enumerate(receptions):
        if not isinstance(item, dict):
            raise DrillError(422, "bad_reception", f"第 {idx} 条收包记录必须是对象")
        seq = item.get("sequence")
        received_at = item.get("received_at")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
            raise DrillError(
                422, "bad_reception", f"第 {idx} 条收包记录的 sequence 必须是 >=1 的整数"
            )
        if not isinstance(received_at, int) or isinstance(received_at, bool) or received_at < 0:
            raise DrillError(
                422, "bad_reception", f"第 {idx} 条收包记录的 received_at 必须是非负整数"
            )
        if seq in seen:
            raise DrillError(
                422,
                "duplicate_reception",
                f"通告序号 {seq} 出现了多次，同一条通告只能记录一次接收",
                {"sequence": seq},
            )
        ra = by_sequence.get(seq)
        if ra is None:
            raise DrillError(
                422,
                "unknown_advertisement",
                f"通告序号 {seq} 不在本轮已发送 RA 中（共 {len(by_sequence)} 条）",
                {"sequence": seq, "known_sequences": sorted(by_sequence)},
            )
        if received_at < ra["sent_at"]:
            raise DrillError(
                422,
                "received_before_sent",
                f"序号 {seq} 的 RA 在 t={ra['sent_at']} 才发送，不可能在 t={received_at} 收到",
                {
                    "sequence": seq,
                    "sent_at": ra["sent_at"],
                    "received_at": received_at,
                },
            )
        if received_at >= end:
            raise DrillError(
                422,
                "received_after_interval",
                f"序号 {seq} 的接收时刻 t={received_at} 不在左闭右开区间 "
                f"[{start}, {end}) 内，请调整 end_seconds 或删除该记录",
                {"sequence": seq, "received_at": received_at, "end_seconds": end},
            )
        seen.add(seq)
        prepared.append(
            {
                "sequence": seq,
                "received_at": received_at,
                "input_index": idx,
                "sent_at": ra["sent_at"],
            }
        )
    # 同秒按输入顺序；不同秒按接收时刻。
    prepared.sort(key=lambda r: (r["received_at"], r["input_index"]))
    return prepared


# ---------------------------------------------------------------------- #
# 路由侧：结合换代时刻与旧路由保留期限
# ---------------------------------------------------------------------- #
def _route_at(store: Any, prefix: str, at: int) -> tuple[str, str | None]:
    """返回 ``(route_state, uplink)``：前缀在虚拟时刻 ``at`` 的出站情况。"""
    original = store.lan["original_prefix"]
    cutover_at = store.cutover_at
    record = store.prefixes.get(prefix)

    if prefix == original:
        uplink = store.lan["original_uplink"]
        if cutover_at is None or at < cutover_at:
            return "active", uplink
        deadline = store.promised_deadline(original)
        if deadline is None or at >= deadline:
            return "withdrawn", None
        return "retained", uplink

    # 新前缀（或任何非原前缀）：换代前路由未就绪，换代后 active。
    if cutover_at is not None and at >= cutover_at and record is not None:
        return "active", record["uplink"]
    return "no_route", None


def _uplink_hint(store: Any, prefix: str) -> str | None:
    record = store.prefixes.get(prefix)
    if record is not None:
        return record["uplink"]
    for ra in store.advertisements:
        for entry in ra["prefixes"]:
            if entry["prefix"] == prefix:
                return entry["uplink"]
    return None


# ---------------------------------------------------------------------- #
# 终端侧：源前缀选择
# ---------------------------------------------------------------------- #
def _select_prefix(states: dict[str, _PrefixState], at: int) -> _PrefixState | None:
    """新连接在时刻 ``at`` 的选源：首选优先 -> 最近更新 -> 前缀数值最小。"""
    candidates = [s for s in states.values() if s.is_valid(at)]
    if not candidates:
        return None
    # 排序键取最大：首选(1>0)、更新时刻、更新序号（同秒输入顺序）、前缀数值取负。
    candidates.sort(
        key=lambda s: (
            1 if s.is_preferred(at) else 0,
            s.updated_at,
            s.update_index,
            -_prefix_numeric(s.prefix),
        ),
        reverse=True,
    )
    return candidates[0]


# ---------------------------------------------------------------------- #
# 复盘主流程
# ---------------------------------------------------------------------- #
def replay_terminal(
    store: Any,
    *,
    start: int,
    end: int,
    receptions: list[dict[str, int]],
) -> dict[str, Any]:
    """只读复盘，返回分段结果与断网统计。"""
    prepared = _validate_and_prepare(store, start, end, receptions)
    ra_by_seq = {ra["sequence"]: ra for ra in store.advertisements}

    # ---- 第 1 步：按 (接收时刻, 输入顺序) 处理收包，维护终端前缀状态，
    #      同时收集所有“曾经设置过的”到期时刻作为候选事件点 ----------------
    states: dict[str, _PrefixState] = {}
    event_times: set[int] = {start}

    for r in prepared:
        t = r["received_at"]
        # 收包本身即时生效：区间前的收包（t < start）也必须作为候选点，
        # 这样 start 分段才能体现“区间前收包也计入”。
        if t < end:
            event_times.add(t)
        ra = ra_by_seq[r["sequence"]]
        # 同一条 RA 的多个条目按通告中的条目顺序作用于终端。
        for entry in ra["prefixes"]:
            prefix = entry["prefix"]
            valid_until = t + entry["valid_lifetime_seconds"]
            preferred_until = t + entry["preferred_lifetime_seconds"]
            states[prefix] = _PrefixState(
                prefix=prefix,
                valid_until=valid_until,
                preferred_until=preferred_until,
                updated_at=t,
                update_index=r["input_index"],
            )
            for deadline in (valid_until, preferred_until):
                if start < deadline < end:
                    event_times.add(deadline)

    # ---- 第 2 步：路由侧事件（换代、旧路由保留到期） ----------------------
    if store.cutover_at is not None and start <= store.cutover_at < end:
        event_times.add(store.cutover_at)
    original = store.lan["original_prefix"]
    old_deadline = store.promised_deadline(original)
    if old_deadline is not None and start < old_deadline < end:
        event_times.add(old_deadline)

    # ---- 第 3 步：事件时刻扫描（不逐秒）。每个事件点把 received_at <= t
    #      的收包全部作用后再计算状态，体现“收包/到期/换代即时生效” ---------
    ordered_receptions = prepared  # 已按 (received_at, input_index) 排序
    applied: dict[str, _PrefixState] = {}
    cursor = 0
    raw_segments: list[dict[str, Any]] = []

    def apply_up_to(at: int) -> None:
        nonlocal cursor
        while cursor < len(ordered_receptions):
            r = ordered_receptions[cursor]
            if r["received_at"] > at:
                break
            ra = ra_by_seq[r["sequence"]]
            for entry in ra["prefixes"]:
                prefix = entry["prefix"]
                applied[prefix] = _PrefixState(
                    prefix=prefix,
                    valid_until=r["received_at"] + entry["valid_lifetime_seconds"],
                    preferred_until=r["received_at"] + entry["preferred_lifetime_seconds"],
                    updated_at=r["received_at"],
                    update_index=r["input_index"],
                )
            cursor += 1

    for t in sorted(event_times):
        apply_up_to(t)
        chosen = _select_prefix(applied, t)
        if chosen is None:
            snapshot = {
                "source_prefix": None,
                "uplink": None,
                "status": "offline",
                "reason": "no_valid_address",
                "reason_message": (
                    "终端在该时刻没有任何有效地址：尚未收到通告条目，"
                    "或已知前缀均已超过有效寿命（valid lifetime）。"
                ),
            }
        else:
            route_state, uplink = _route_at(store, chosen.prefix, t)
            if uplink is not None:
                snapshot = {
                    "source_prefix": chosen.prefix,
                    "uplink": uplink,
                    "status": "online",
                    "reason": None,
                    "reason_message": None,
                    "route_state": route_state,
                }
            else:
                snapshot = {
                    "source_prefix": chosen.prefix,
                    "uplink": None,
                    "status": "offline",
                    "reason": "no_outbound_route",
                    "reason_message": (
                        f"选中的源前缀 {chosen.prefix} 在该时刻没有出站路由"
                        f"（路由状态 {route_state}）；按规则选定后不因无路由改选。"
                    ),
                    "route_state": route_state,
                }
        raw_segments.append({"at": t, **snapshot})

    # ---- 第 4 步：相邻同结果合并为左闭右开分段，只在变化处切分 ------------
    segments: list[dict[str, Any]] = []
    for idx, seg in enumerate(raw_segments):
        seg_end = raw_segments[idx + 1]["at"] if idx + 1 < len(raw_segments) else end
        identity = (
            seg["source_prefix"],
            seg["uplink"],
            seg["status"],
            seg["reason"],
        )
        if segments and (
            segments[-1]["end_seconds"] == seg["at"]
            and (
                segments[-1]["source_prefix"],
                segments[-1]["uplink"],
                segments[-1]["status"],
                segments[-1]["reason"],
            )
            == identity
        ):
            segments[-1]["end_seconds"] = seg_end
            segments[-1]["end_iso"] = iso_at(seg_end)
            continue
        segments.append(
            {
                "start_seconds": seg["at"],
                "end_seconds": seg_end,
                "start_iso": iso_at(seg["at"]),
                "end_iso": iso_at(seg_end),
                "source_prefix": seg["source_prefix"],
                "uplink": seg["uplink"],
                "status": seg["status"],
                "reason": seg["reason"],
                "reason_message": seg["reason_message"],
                "route_state": seg.get("route_state"),
            }
        )

    offline_seconds = sum(
        s["end_seconds"] - s["start_seconds"] for s in segments if s["status"] == "offline"
    )
    online_seconds = (end - start) - offline_seconds

    return {
        "query": {
            "start_seconds": start,
            "end_seconds": end,
            "receptions": [
                {"sequence": r["sequence"], "received_at": r["received_at"]} for r in receptions
            ],
        },
        "clock": store.clock_view(),
        "cutover_at": store.cutover_at,
        "cutover_at_iso": iso_at(store.cutover_at) if store.cutover_at is not None else None,
        "old_route_deadline": old_deadline,
        "old_route_deadline_iso": iso_at(old_deadline) if old_deadline is not None else None,
        "receptions_processed": [
            {
                "sequence": r["sequence"],
                "sent_at": r["sent_at"],
                "sent_at_iso": iso_at(r["sent_at"]),
                "received_at": r["received_at"],
                "received_at_iso": iso_at(r["received_at"]),
                "delay_seconds": r["received_at"] - r["sent_at"],
            }
            for r in prepared
        ],
        "known_prefixes_at_end": [
            {
                "prefix": s.prefix,
                "valid_until": s.valid_until,
                "preferred_until": s.preferred_until,
                "updated_at": s.updated_at,
                "uplink": _uplink_hint(store, s.prefix),
                "valid_at_end": s.is_valid(end),
                "preferred_at_end": s.is_preferred(end),
            }
            for s in sorted(states.values(), key=lambda s: (_prefix_numeric(s.prefix),))
        ],
        "segments": segments,
        "summary": {
            "interval_seconds": end - start,
            "online_seconds": online_seconds,
            "offline_seconds": offline_seconds,
            "segment_count": len(segments),
        },
    }
