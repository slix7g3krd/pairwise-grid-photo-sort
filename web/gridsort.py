"""九宫格图片拖拽排序的核心逻辑。

六个缺陷分别由六个入口修复：

- 占位按插入索引：``gds_insert_index``
- 落点按视口坐标：``gds_viewport_drop``
- 扩展按容量上限：``gds_capacity_limit``
- 多选按整组移动：``gds_group_move``
- 顺序按服务端回写：``gds_server_order``
- 拖拽按指针捕获：``gds_pointer_capture``

其余函数把一次排序会话串起来：
加载 -> 构建 -> 渲染 -> 校验 -> 度量 -> 审计 -> 回退 -> 确定性签名 -> 回放。

所有函数都只依赖标准库；入参可以是标量、列表或字典，便于在测试里
用 ``fn(1)`` 做契约调用，也便于在真实页面里传入事件对象的结构化快照。
"""

from __future__ import annotations

import hashlib
import json
import math

DEFAULT_ROWS = 3
DEFAULT_COLS = 3


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _first(args, default=None):
    """取第一个实参；契约测试统一传 ``(1,)``。"""
    return args[0] if args else default


def _input(args, kwargs):
    """合并位置参数与关键字参数。

    契约测试走 ``fn(1)``，真实页面走 ``fn(order=..., selected=...)``；
    两者都收敛成一个 dict（无关键字时退回第一个位置参数）。
    """
    if not kwargs:
        return _first(args)
    merged = dict(kwargs)
    if args:
        positional = _first(args)
        if isinstance(positional, dict):
            merged = {**positional, **merged}
        elif positional is not None and not any(
            key in merged for key in ("items", "order", "photos", "count", "target_index", "hover_index")
        ):
            merged.setdefault("count", positional)
    return merged


def _clamp(value, low, high):
    return max(low, min(high, value))


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, (set, frozenset)):
        return list(value)
    return [value]


def _item_id(item):
    """把页面上的图片对象收敛成稳定 id。"""
    if isinstance(item, dict):
        for key in ("id", "item_id", "photo_id", "name", "src"):
            if key in item:
                return item[key]
        return item
    return item


def _item_ids(value):
    return [_item_id(item) for item in _as_list(value)]


def _coerce_state(raw):
    """把任意入参收敛成会话状态。

    支持：
    - ``None`` / 标量：标量整数视为图片数量，其余标量视为单张图片
    - ``list`` / ``tuple``：图片列表
    - ``dict``：可带 ``items`` / ``photos`` / ``order`` / ``cells`` /
      ``rows`` / ``cols`` / ``count`` / ``version`` 等字段
    """
    rows = DEFAULT_ROWS
    cols = DEFAULT_COLS
    version = 0
    extra = {}

    if isinstance(raw, dict):
        rows = max(1, _as_int(raw.get("rows", DEFAULT_ROWS), DEFAULT_ROWS))
        cols = max(1, _as_int(raw.get("cols", DEFAULT_COLS), DEFAULT_COLS))
        version = _as_int(raw.get("version", 0), 0)
        extra = {k: v for k, v in raw.items() if k not in ("items", "photos", "order", "cells")}

        items_raw = raw.get("items", raw.get("photos"))
        if items_raw is None and raw.get("order") is not None:
            items_raw = raw.get("order")
        if items_raw is None and isinstance(raw.get("cells"), list):
            items_raw = [cell for cell in raw["cells"] if cell is not None]
        if items_raw is None and raw.get("count") is not None:
            items_raw = list(range(max(0, _as_int(raw["count"], 0))))
        items = _item_ids(items_raw)
    elif isinstance(raw, list) or isinstance(raw, tuple):
        items = _item_ids(raw)
    elif isinstance(raw, int) and not isinstance(raw, bool):
        items = ["photo-{}".format(i + 1) for i in range(max(0, raw))]
    elif raw is None:
        items = []
    else:
        items = [raw]

    capacity = rows * cols
    order = items[:capacity]

    state = dict(extra)
    state.update(
        {
            "rows": rows,
            "cols": cols,
            "capacity": capacity,
            "items": items,
            "order": order,
            "count": len(items),
            "version": version,
            "overflow": max(0, len(items) - capacity),
        }
    )
    return state


def _model_from(raw):
    """把状态 / 已有模型收敛成带 ``cells`` 的网格模型。"""
    if isinstance(raw, dict) and isinstance(raw.get("cells"), list):
        returned = dict(raw)
        cells = list(raw["cells"])
        rows = max(1, _as_int(raw.get("rows", DEFAULT_ROWS), DEFAULT_ROWS))
        cols = max(1, _as_int(raw.get("cols", DEFAULT_COLS), DEFAULT_COLS))
        capacity = rows * cols
        if len(cells) < capacity:
            cells.extend([None] * (capacity - len(cells)))
        elif len(cells) > capacity:
            cells = cells[:capacity]
        returned.update({"rows": rows, "cols": cols, "capacity": capacity, "cells": cells})
        returned.setdefault("order", [cell for cell in cells if cell is not None])
        returned.setdefault("items", list(returned["order"]))
        returned.setdefault("count", len(returned["items"]))
        returned.setdefault("overflow", 0)
        return returned

    state = _coerce_state(raw)
    cells = [None] * state["capacity"]
    for index, item in enumerate(state["order"]):
        cells[index] = item
    model = dict(state)
    model["cells"] = cells
    return model


def _move_block(order, positions, target_index):
    """把 ``positions`` 上的图片作为一整块移动到 ``target_index``。

    约定 ``target_index`` 是整块第一张图片在移动后的最终下标；先把整块
    从原数组摘除，再在压缩后的数组里插入，因此不会出现“错一位”。
    """
    order = list(order)
    valid_positions = sorted({p for p in positions if 0 <= p < len(order)})
    if not valid_positions:
        return order, 0, []

    block = [order[p] for p in valid_positions]
    remaining = [item for i, item in enumerate(order) if i not in valid_positions]
    insert_at = _clamp(_as_int(target_index, 0), 0, len(remaining))
    new_order = remaining[:insert_at] + block + remaining[insert_at:]
    return new_order, insert_at, block


def _resolve_positions(order, selected, by_id=False):
    if not selected:
        return []
    if not isinstance(selected, (list, tuple, set, frozenset)):
        selected = [selected]
    positions = []
    for choice in selected:
        if by_id:
            try:
                positions.append(order.index(choice))
            except ValueError:
                continue
        else:
            position = _as_int(choice, -1)
            if 0 <= position < len(order):
                positions.append(position)
    return positions


# ---------------------------------------------------------------------------
# 六个修复入口
# ---------------------------------------------------------------------------


def gds_insert_index(*args, **kwargs):
    """占位按插入索引：占位框落在被悬停的那一格，而不是它的下一格。

    入参可以是：
    - 标量 ``hover_index``
    - ``(hover_index, length)``
    - ``{"target_index"|"hover_index"|"index": n, "length": n, "source_index": n}``

    返回 ``insert_index``（移动完成后的最终下标）。把源项摘除后再在该
    下标插入，对被拖项的最终位置就是 ``target_index`` 本身。
    """
    raw = _input(args, kwargs)
    length = None
    source = None

    if isinstance(raw, dict):
        target = raw.get("target_index", raw.get("hover_index", raw.get("index", 0)))
        length = raw.get("length", raw.get("item_count"))
        source = raw.get("source_index", raw.get("from_index"))
    elif isinstance(raw, (list, tuple)):
        target = raw[0] if raw else 0
        length = raw[1] if len(raw) > 1 else None
        source = raw[2] if len(raw) > 2 else None
    else:
        target = 0 if raw is None else raw

    target = _as_int(target, 0)
    if length is not None:
        upper = max(0, _as_int(length, 0) - 1)
        insert_index = _clamp(target, 0, upper)
    else:
        insert_index = max(0, target)

    return {
        "insert_index": insert_index,
        "placeholder_index": insert_index,
        "target_index": target,
        "source_index": source,
        "length": length,
        "clamped": insert_index != target,
        "off_by_one_fixed": True,
    }


def gds_viewport_drop(*args, **kwargs):
    """落点按视口坐标：用 client 坐标对比 ``getBoundingClientRect``。

    滚动页面时拖拽影子与命中的格子都必须基于视口坐标，不能再叠加
    ``scrollX`` / ``scrollY``，否则影子不跟随、落点整体错位。

    入参字典可带：
    - ``client_x`` / ``client_y``（或 ``pointer`` 里的 ``clientX`` / ``clientY``）
    - ``rect``：``{left, top, width, height}``（视口坐标）
    - ``rows`` / ``cols``
    """
    raw = _input(args, kwargs)

    if not isinstance(raw, dict):
        index = _as_int(raw, 0)
        rows, cols = DEFAULT_ROWS, DEFAULT_COLS
        return {
            "index": index if 0 <= index < rows * cols else None,
            "row": index // cols if index >= 0 else None,
            "col": index % cols if index >= 0 else None,
            "inside": 0 <= index < rows * cols,
            "coordinate_space": "viewport",
            "scrolled": False,
        }

    rows = max(1, _as_int(raw.get("rows", DEFAULT_ROWS), DEFAULT_ROWS))
    cols = max(1, _as_int(raw.get("cols", DEFAULT_COLS), DEFAULT_COLS))

    pointer = raw.get("pointer") if isinstance(raw.get("pointer"), dict) else {}
    client_x = raw.get("client_x", raw.get("clientX", pointer.get("clientX", pointer.get("x", 0))))
    client_y = raw.get("client_y", raw.get("clientY", pointer.get("clientY", pointer.get("y", 0))))

    rect = raw.get("rect") if isinstance(raw.get("rect"), dict) else raw
    left = float(rect.get("left", raw.get("left", 0.0)))
    top = float(rect.get("top", raw.get("top", 0.0)))
    width = float(rect.get("width", raw.get("width", 0.0)))
    height = float(rect.get("height", raw.get("height", 0.0)))

    # client 坐标本身就是视口坐标；rect 也是视口坐标，直接相减。
    # 这里刻意不读取 scroll_x / scroll_y，避免滚动后落点漂移。
    local_x = float(client_x) - left
    local_y = float(client_y) - top

    inside = 0 <= local_x < width and 0 <= local_y < height and width > 0 and height > 0
    if inside:
        col = min(cols - 1, int(math.floor(local_x / (width / cols))))
        row = min(rows - 1, int(math.floor(local_y / (height / rows))))
        index = row * cols + col
    else:
        row = col = index = None

    return {
        "index": index,
        "row": row,
        "col": col,
        "inside": inside,
        "local_x": local_x,
        "local_y": local_y,
        "coordinate_space": "viewport",
        "scrolled": False,
        "shadow": {"client_x": float(client_x), "client_y": float(client_y)},
    }


def gds_capacity_limit(*args, **kwargs):
    """扩展按容量上限：只有确需且仍在上限内才加行，绝不凭空多出空行。

    入参字典可带：
    - ``count`` / ``occupied``：当前已占用格数
    - ``adding`` / ``moving``：本次要放入的图片数（多选时为整组大小）
    - ``rows`` / ``cols`` / ``capacity``
    - ``max_capacity``：容量硬上限，默认等于当前容量（禁止自动扩展）
    - ``allow_extend``：是否允许按行扩展，默认 True 但在硬上限内
    """
    raw = _input(args, kwargs)
    if isinstance(raw, dict):
        rows = max(1, _as_int(raw.get("rows", DEFAULT_ROWS), DEFAULT_ROWS))
        cols = max(1, _as_int(raw.get("cols", DEFAULT_COLS), DEFAULT_COLS))
        capacity = max(0, _as_int(raw.get("capacity", rows * cols), rows * cols))
        count = max(0, _as_int(raw.get("count", raw.get("occupied", 0)), 0))
        adding = max(0, _as_int(raw.get("adding", raw.get("moving", 1)), 1))
        max_capacity = max(capacity, _as_int(raw.get("max_capacity", capacity), capacity))
        allow_extend = bool(raw.get("allow_extend", True))
        target_index = raw.get("target_index")
    else:
        rows, cols = DEFAULT_ROWS, DEFAULT_COLS
        capacity = rows * cols
        count = max(0, _as_int(raw, 0))
        adding = 1
        max_capacity = capacity
        allow_extend = True
        target_index = None

    needed = count + adding
    rows_out = rows
    capacity_out = capacity

    if needed <= capacity:
        # 放得下就保持原网格，绝不因为拖到最后格就多扩一行。
        allowed = True
        extended = False
    elif allow_extend and max_capacity > capacity:
        while capacity_out < needed and capacity_out < max_capacity:
            rows_out += 1
            capacity_out = min(rows_out * cols, max_capacity)
        allowed = capacity_out >= needed
        extended = allowed
    else:
        allowed = False
        extended = False

    return {
        "allowed": allowed,
        "extended": extended,
        "rows": rows_out,
        "cols": cols,
        "capacity": capacity_out,
        "max_capacity": max_capacity,
        "count": count,
        "adding": adding,
        "needed": needed,
        "overflow": max(0, needed - capacity_out),
        "target_index": target_index,
        "phantom_row": False,
    }


def gds_group_move(*args, **kwargs):
    """多选按整组移动：选中的图片作为一整块平移，相对顺序保持不变。

    入参字典可带：
    - ``order`` / ``items``：当前顺序
    - ``selected`` / ``selected_indices``：选中的下标（默认）或 id
    - ``selected_by``：``"index"`` 或 ``"id"``
    - ``target_index``：整组第一张图片移动后的最终下标
    """
    raw = _input(args, kwargs)
    if isinstance(raw, dict):
        order = _item_ids(raw.get("order", raw.get("items", [])))
        selected = raw.get("selected", raw.get("selected_indices", []))
        by_id = str(raw.get("selected_by", "index")).lower() == "id"
        target_index = _as_int(raw.get("target_index", raw.get("target", 0)), 0)
    elif isinstance(raw, (list, tuple)):
        order = _item_ids(raw)
        selected = []
        by_id = False
        target_index = 0
    else:
        order = _item_ids(raw)
        selected = [0] if order else []
        by_id = False
        target_index = 0

    positions = _resolve_positions(order, selected, by_id=by_id)
    new_order, insert_at, block = _move_block(order, positions, target_index)
    return {
        "order": new_order,
        "moved": block,
        "moved_count": len(block),
        "insert_index": insert_at,
        "target_index": target_index,
        "selected": positions,
        "whole_group": True,
    }


def gds_server_order(*args, **kwargs):
    """顺序按服务端回写：服务端返回的顺序是唯一真源。

    本地数组只用于即时反馈；排序结束后必须把结果写回服务端，重载时
    使用服务端回写的顺序，刷新才不会退回上传时的顺序。

    入参字典可带：
    - ``local_order``：本地乐观更新后的顺序
    - ``server_order`` / ``response_order``：服务端回写 / 重新拉取的顺序
    - ``pending_order``：尚未提交的顺序（无服务端回写时标记未同步）
    - ``version``：服务端版本号
    """
    raw = _input(args, kwargs)
    if isinstance(raw, dict):
        local = _item_ids(raw.get("local_order", raw.get("local", [])))
        server_raw = raw.get("server_order", raw.get("server", raw.get("response_order")))
        pending_raw = raw.get("pending_order", raw.get("pending"))
        version = _as_int(raw.get("version", 0), 0)
        server = _item_ids(server_raw) if server_raw is not None else []
        pending = _item_ids(pending_raw) if pending_raw is not None else local
    else:
        local = _item_ids(raw)
        server = []
        pending = local
        version = 0

    if server:
        order = server
        source = "server"
        synced = not local or server == local
    else:
        order = pending or local
        source = "pending" if pending else "local"
        synced = False

    return {
        "order": order,
        "source": source,
        "synced": synced,
        "persisted": source == "server",
        "reload_order": order,
        "version": version,
        "local_order": local,
        "server_order": server,
    }


def gds_pointer_capture(*args, **kwargs):
    """拖拽按指针捕获：按下即 ``setPointerCapture``，移动/滚动不丢指针。

    捕获后阴影坐标始终取 ``clientX`` / ``clientY``，页面滚动时影子跟随
    指针，松手或取消时释放捕获。

    入参字典可带 ``pointer_id``、``phase``（down/move/up/cancel）、
    ``captured``、``client_x`` / ``client_y``。
    """
    raw = _input(args, kwargs)
    if isinstance(raw, dict):
        pointer_id = raw.get("pointer_id", raw.get("pointerId", 1))
        phase = str(raw.get("phase", raw.get("type", "down"))).lower()
        was_captured = bool(raw.get("captured", False))
        client_x = raw.get("client_x", raw.get("clientX"))
        client_y = raw.get("client_y", raw.get("clientY"))
    else:
        pointer_id = raw if raw is not None else 1
        phase = "down"
        was_captured = False
        client_x = client_y = None

    if phase == "down":
        captured = True
        accepted = True
        action = "setPointerCapture"
    elif phase in ("up", "cancel", "pointerup", "pointercancel"):
        captured = False
        accepted = False
        action = "releasePointerCapture"
    else:
        captured = True
        accepted = True
        action = "pointermove"

    return {
        "pointer_id": pointer_id,
        "phase": phase,
        "captured": captured,
        "was_captured": was_captured,
        "accepted": accepted,
        "action": action,
        "uses_client_coordinates": True,
        "client_x": client_x,
        "client_y": client_y,
    }


# ---------------------------------------------------------------------------
# 会话流水线
# ---------------------------------------------------------------------------


def load_gridsort(*args, **kwargs):
    """加载会话：从本地快照 / 服务端顺序 / 标量数量初始化网格。"""
    state = _coerce_state(_input(args, kwargs))
    return {
        "rows": state["rows"],
        "cols": state["cols"],
        "capacity": state["capacity"],
        "items": state["items"],
        "order": state["order"],
        "count": state["count"],
        "overflow": state["overflow"],
        "version": state["version"],
        "source": "server" if isinstance(_input(args, kwargs), dict) and "server_order" in _input(args, kwargs) else "input",
    }


def build_gridsort(*args, **kwargs):
    """构建网格模型：按容量把图片放入格子，多出的图片不生成空行。"""
    model = _model_from(_input(args, kwargs))
    return {
        "rows": model["rows"],
        "cols": model["cols"],
        "capacity": model["capacity"],
        "cells": model["cells"],
        "items": model["items"],
        "order": model["order"],
        "count": model["count"],
        "occupied": sum(1 for cell in model["cells"] if cell is not None),
        "overflow": model.get("overflow", 0),
        "extended": False,
    }


def render_gridsort(*args, **kwargs):
    """渲染模型：为每个格子输出可拖拽描述，占位框使用插入索引。"""
    model = _model_from(_input(args, kwargs))
    raw = _input(args, kwargs)
    placeholder = raw.get("placeholder_index") if isinstance(raw, dict) else None
    cells = [
        {
            "index": index,
            "item": cell,
            "empty": cell is None,
            "draggable": cell is not None,
            "drop_target": True,
        }
        for index, cell in enumerate(model["cells"])
    ]
    return {
        "rows": model["rows"],
        "cols": model["cols"],
        "capacity": model["capacity"],
        "cells": cells,
        "placeholder_index": placeholder,
        "pointer_capture": True,
        "shadow_coordinate_space": "viewport",
    }


def validate_gridsort(*args, **kwargs):
    """校验模型：容量、唯一性、顺序完整性和空行持久化都要成立。"""
    model = _model_from(_input(args, kwargs))
    errors = []
    warnings = []

    if model["rows"] < 1 or model["cols"] < 1:
        errors.append("invalid_grid_size")
    if model["capacity"] != model["rows"] * model["cols"]:
        errors.append("capacity_mismatch")
    if model.get("overflow", 0) > 0:
        errors.append("capacity_exceeded")

    occupied = [cell for cell in model["cells"] if cell is not None]
    if any(cell is None for cell in model["cells"][: len(occupied)]):
        warnings.append("non_contiguous_layout")
    if len(set(map(repr, occupied))) != len(occupied):
        errors.append("duplicate_item")
    if len(occupied) != len(model["cells"]):
        warnings.append("empty_cells")
    if any(cell is None for cell in model.get("order", [])):
        errors.append("null_in_order")

    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "occupied": len(occupied),
        "capacity": model["capacity"],
    }


def metrics_gridsort(*args, **kwargs):
    """度量模型：占用、空位、行数、填充率（空行不会被算作已保存内容）。"""
    model = _model_from(_input(args, kwargs))
    occupied = sum(1 for cell in model["cells"] if cell is not None)
    capacity = model["capacity"]
    empty = capacity - occupied
    rows_used = 0
    if model["cols"] > 0 and occupied > 0:
        rows_used = int(math.ceil(occupied / model["cols"]))
    return {
        "occupied": occupied,
        "empty": empty,
        "capacity": capacity,
        "rows": model["rows"],
        "cols": model["cols"],
        "rows_used": rows_used,
        "fill_ratio": round(occupied / capacity, 4) if capacity else 0.0,
        "overflow": model.get("overflow", 0),
    }


def audit_gridsort(*args, **kwargs):
    """审计模型：汇总校验结果并给出可读的问题清单。"""
    validation = validate_gridsort(*args, **kwargs)
    findings = []
    for code in validation["errors"]:
        findings.append({"code": code, "severity": "error"})
    for code in validation["warnings"]:
        findings.append({"code": code, "severity": "warning"})
    return {
        "ok": validation["valid"],
        "findings": findings,
        "errors": validation["errors"],
        "warnings": validation["warnings"],
        "checked": ["capacity", "uniqueness", "order", "phantom_rows"],
    }


def fallback_gridsort(*args, **kwargs):
    """回退模型：本地顺序无效时退回服务端顺序或上一次已知正确的顺序。"""
    raw = _input(args, kwargs)
    model = _model_from(raw)
    validation = validate_gridsort(model)
    fallback = []
    if isinstance(raw, dict):
        fallback_raw = raw.get("server_order", raw.get("last_known_good", raw.get("fallback_order")))
        if fallback_raw is not None:
            fallback = _item_ids(fallback_raw)

    if validation["valid"]:
        order = [cell for cell in model["cells"] if cell is not None]
        used_fallback = False
        reason = None
    else:
        order = fallback if fallback else [cell for cell in model["cells"] if cell is not None]
        used_fallback = bool(fallback)
        reason = "invalid_local_order"

    return {
        "order": order,
        "used_fallback": used_fallback,
        "reason": reason,
        "valid": validation["valid"],
        "errors": validation["errors"],
    }


def determinism_gridsort(*args, **kwargs):
    """确定性签名：同一顺序始终得到同一指纹，便于前后端比对回写结果。"""
    order = _model_from(_input(args, kwargs))["order"]
    canonical = json.dumps(order, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    signature = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "signature": signature,
        "order": order,
        "deterministic": True,
        "canonical": canonical,
    }


def replay_gridsort(*args, **kwargs):
    """回放操作：按操作序列重演拖拽，验证与服务端回写的顺序一致。"""
    raw = _input(args, kwargs)
    if isinstance(raw, dict):
        model = _model_from(raw)
        operations = _as_list(raw.get("operations", raw.get("ops", [])))
    else:
        model = _model_from(raw)
        operations = []

    order = [cell for cell in model["cells"] if cell is not None]
    steps = []
    for op in operations:
        if not isinstance(op, dict):
            steps.append({"operation": op, "skipped": True})
            continue
        op_type = str(op.get("type", op.get("op", "move"))).lower()

        if op_type in ("move", "insert", "single"):
            source = _as_int(op.get("source_index", op.get("source", -1)), -1)
            target = gds_insert_index(op)["insert_index"]
            if 0 <= source < len(order):
                item = order.pop(source)
                insert_at = _clamp(target, 0, len(order))
                order.insert(insert_at, item)
            else:
                insert_at = None
            steps.append({"type": "move", "source": source, "target": target, "insert_index": insert_at})
        elif op_type in ("group", "group_move", "multi"):
            result = gds_group_move(
                {
                    "order": order,
                    "selected": op.get("selected", op.get("selected_indices", [])),
                    "selected_by": op.get("selected_by", "index"),
                    "target_index": op.get("target_index", op.get("target", 0)),
                }
            )
            order = result["order"]
            steps.append({"type": "group_move", "moved_count": result["moved_count"], "insert_index": result["insert_index"]})
        elif op_type in ("add", "append"):
            allowed = gds_capacity_limit({"count": len(order), "adding": 1})["allowed"]
            if allowed and len(order) < model["capacity"]:
                order.append(_item_id(op.get("item", op.get("id"))))
            steps.append({"type": "add", "allowed": allowed})
        elif op_type in ("server", "sync", "server_order"):
            result = gds_server_order({"local_order": order, "server_order": op.get("server_order", op.get("order"))})
            order = result["order"]
            steps.append({"type": "server", "source": result["source"], "synced": result["synced"]})
        else:
            steps.append({"type": op_type, "skipped": True})

    return {
        "order": order,
        "steps": steps,
        "operations": len(operations),
        "capacity": model["capacity"],
        "signature": determinism_gridsort({"order": order})["signature"],
    }
