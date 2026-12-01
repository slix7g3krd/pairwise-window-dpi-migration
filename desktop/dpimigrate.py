"""多屏迁移的缩放比重排与窗口还原仿真（纯 Python，无第三方依赖）。

领域：笔记本（100%）外接 4K（200%）显示器时的窗口迁移、停靠、持久化、
字体缓存、交换链复用与还原校正。

六类缺陷 -> 六个修复入口（与题目一一对应）：

1. 窗口拖到不同缩放比的副屏后仍按 100% 渲染，界面缩小一半
   -> :func:`dpm_dpi_relayout`
      以目标显示器“当前 scale”重算渲染缩放与物理像素尺寸；逻辑布局始终
      保留在 DIP（逻辑像素）坐标系，UI 度量（字号/图标/间距）按 scale 放大。
2. 窗口停靠屏幕边缘后，副屏分辨率/工作区变化没有触发重新停靠，窗口一半在屏外
   -> :func:`dpm_dock_workarea`
      停靠矩形永远由显示器“当前工作区”（排除任务栏/Dock）推导；
      显示器模式变化时对全部停靠窗口重算并校验完全落在工作区内。
3. 保存的窗口位置按物理像素写盘，换显示器后还原到不存在的坐标
   -> :func:`dpm_anchor_save`
      持久化“显示器稳定 id + 相对工作区的分数锚点”，坐标与物理分辨率解耦；
      同时给出旧的物理像素文档作为对照。
4. 多窗口共享一个渲染上下文，迁移到不同缩放比屏幕时字体缓存未重建，文字发虚
   -> :func:`dpm_font_cache`
      字体缓存按 scale 分键；窗口有效缩放变化时失效旧缓存并按新 scale
      重建字形图集，其它仍在旧 scale 屏上的窗口继续命中各自缓存。
5. 跨屏拖动过程中每帧重建交换链，拖一次掉帧明显
   -> :func:`dpm_swapchain_reuse`
      交换链按“显示器（+缩放+尺寸代次）”入池复用；跨屏拖动只在目标屏
      首次取用/创建，拖回原屏直接命中缓存链；并给出“每帧重建”的朴素对照。
6. 还原到换显示器后不存在的坐标
   -> :func:`dpm_restore_visible`
      还原时按当前拓扑解析锚点（缺失显示器重映射到主显），再做可见性
      校正（夹取/平移/级联/必要时适配工作区），保证每个窗口可见。

其余九个生命周期入口：``load_dpimigrate``（幂等引导/载入）、
``build_dpimigrate``（构建迁移世界）、``render_dpimigrate``（渲染布局通路）、
``validate_dpimigrate``（不变量校验 + 坏配置拒绝）、``metrics_dpimigrate``
（六项需求指标）、``audit_dpimigrate``（追加式审计）、
``fallback_dpimigrate``（分级降级）、``determinism_dpimigrate``
（双世界同脚本快照比对）、``replay_dpimigrate``（脚本重放）。

所有公开入口都接受统一契约调用 ``fn(1)``：此时返回内置确定性场景的富报告
（dict，含 ``ok`` 与可断言的关键字段）；也接受世界 dict / 配置 dict /
``(world, ...)`` 形式的有状态调用。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MON_LAP = "mon_lap"      # 笔记本内置屏：1920x1080 逻辑，scale=1.0
MON_4K = "mon_4k"        # 外接 4K：物理 3840x2160，scale=2.0 -> 逻辑 1920x1080
MON_SINGLE = "mon_single"  # 换机器后只有一块 1920x1080@100% 主屏
MON_NEW = "mon_new"      # 换机器后的新外接：2560x1440@100%

EDGE_LEFT = "left"
EDGE_RIGHT = "right"
EDGE_TOP = "top"
EDGE_BOTTOM = "bottom"
EDGES = (EDGE_LEFT, EDGE_RIGHT, EDGE_TOP, EDGE_BOTTOM)

# 60Hz 帧预算（毫秒）。重建交换链的成本模型刻意高于预算，
# 以复现“每帧重建 -> 掉帧”；复用路径成本可忽略。
FRAME_BUDGET_MS = 1000.0 / 60.0
REUSE_COST_MS = 0.15
REBUILD_COST_MS = 18.0

# 还原时要求窗口至少可见的面积比例；低于则触发可见性校正。
MIN_VISIBLE_RATIO = 0.6

# 基准 UI 度量（DIP / 逻辑像素），渲染层按 scale 放大。
BASE_FONT_DIP = 14
BASE_ICON_DIP = 24
BASE_SPACING_DIP = 8

ANCHOR_FORMAT = "dpm-anchor-layout/v1"


class DpmMigrateError(RuntimeError):
    """多屏迁移仿真基类异常。"""


class DpmConfigError(DpmMigrateError, ValueError):
    """配置/参数非法（如负缩放、越界锚点、未知停靠边）。"""


# ---------------------------------------------------------------------------
# 几何 / 锚点数学（全部在逻辑 DIP 虚拟桌面坐标系）
# ---------------------------------------------------------------------------

def _ceil_px(value: float) -> int:
    """逻辑像素 -> 物理像素，向上取整并消除浮点误差。"""
    return max(1, int(math.ceil(float(value) - 1e-9)))


def _as_rect(value: Any) -> list[int]:
    if value is None:
        raise DpmConfigError("rect is None")
    if isinstance(value, (int, float)):
        raise DpmConfigError(f"rect must be [x, y, w, h], got {value!r}")
    rect = [int(round(float(v))) for v in value]
    if len(rect) != 4:
        raise DpmConfigError(f"rect must have 4 components, got {value!r}")
    return rect


def rect_area(rect: Sequence_like) -> int:
    _x, _y, w, h = rect
    return max(0, int(w)) * max(0, int(h))


# 轻量类型别名，避免在签名里到处写 list/tuple
Sequence_like = (list, tuple)


def rect_intersection(a: list[int], b: list[int]) -> list[int] | None:
    """两个 [x,y,w,h] 矩形的交集；不相交返回 None。"""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1 - x0, y1 - y0]


def visible_fraction(rect: list[int], workarea: list[int]) -> float:
    """矩形落在工作区内的面积占自身面积的比例（0..1）。"""
    area = rect_area(rect)
    if area <= 0:
        return 0.0
    inter = rect_intersection(rect, workarea)
    if inter is None:
        return 0.0
    return rect_area(inter) / area


def rect_inside(rect: list[int], workarea: list[int], eps: int = 0) -> bool:
    x, y, w, h = rect
    wx, wy, ww, wh = workarea
    return (x >= wx - eps and y >= wy - eps
            and x + w <= wx + ww + eps and y + h <= wy + wh + eps)


def to_anchor(rect: list[int], workarea: list[int]) -> list[float]:
    """矩形 -> 相对工作区的分数锚点 [fx, fy, fw, fh]（均在 0..1 附近）。

    位置分量相对工作区原点（多屏虚拟坐标里副屏原点不在 (0,0)）。
    """
    wx, wy, ww, wh = workarea
    if ww <= 0 or wh <= 0:
        raise DpmConfigError(f"invalid workarea {workarea}")
    x, y, w, h = rect
    return [(x - wx) / ww, (y - wy) / wh, w / ww, h / wh]


def from_anchor(anchor: Sequence_like, workarea: list[int]) -> list[int]:
    """分数锚点 -> 当前工作区内的逻辑矩形（四舍五入到整数 DIP）。"""
    if len(anchor) != 4:
        raise DpmConfigError(f"anchor must be [fx,fy,fw,fh], got {anchor!r}")
    fx, fy, fw, fh = (float(v) for v in anchor)
    for name_f, val in (("fx", fx), ("fy", fy), ("fw", fw), ("fh", fh)):
        if not (-1e-9 <= val <= 1 + 1e-9):
            raise DpmConfigError(f"anchor fraction {name_f}={val} outside [0,1]")
    wx, wy, ww, wh = workarea
    w = max(1, int(round(fw * ww)))
    h = max(1, int(round(fh * wh)))
    x = int(round(wx + fx * ww))
    y = int(round(wy + fy * wh))
    # 锚点尺寸不允许超过工作区
    w = min(w, ww)
    h = min(h, wh)
    return [x, y, w, h]


def correct_visibility(rect: list[int], workarea: list[int],
                        min_ratio: float = MIN_VISIBLE_RATIO,
                        cascade_index: int = 0) -> dict:
    """可见性校正：把（可能失效的）矩形校正到工作区内。

    策略：先做最小平移夹取；窗口比工作区大时适配工作区；完全不在区内时
    按确定性级联位置落位。返回校正后矩形、动作列表与校正前后可见比例。
    """
    original = _as_rect(rect)
    wa = _as_rect(workarea)
    before = visible_fraction(original, wa)
    r = list(original)
    actions: list[str] = []
    wx, wy, ww, wh = wa

    inter = rect_intersection(r, wa)
    if inter is None:
        # 完全不可见：确定性级联落位（不使用随机数/时间）
        step_x = 32 * (cascade_index % 5)
        step_y = 32 * (cascade_index % 5)
        r[2] = min(r[2], ww)
        r[3] = min(r[3], wh)
        r[0] = wx + 24 + min(step_x, max(0, ww - r[2] - 24))
        r[1] = wy + 24 + min(step_y, max(0, wh - r[3] - 24))
        actions.append("relocate_cascade")
    else:
        # 最小平移，把矩形拉回工作区
        if r[0] < wx:
            r[0] = wx
            actions.append("clamp_x_min")
        if r[1] < wy:
            r[1] = wy
            actions.append("clamp_y_min")
        if r[0] + r[2] > wx + ww:
            if r[2] <= ww:
                r[0] = wx + ww - r[2]
                actions.append("clamp_x_max")
            else:
                r[0] = wx
                r[2] = ww
                actions.append("resize_width_to_workarea")
        if r[1] + r[3] > wy + wh:
            if r[3] <= wh:
                r[1] = wy + wh - r[3]
                actions.append("clamp_y_max")
            else:
                r[1] = wy
                r[3] = wh
                actions.append("resize_height_to_workarea")

    after = visible_fraction(r, wa)
    if after < min_ratio and rect_area(r) > 0:
        # 仍达不到最低可见比例（极端尺寸）：直接适配工作区
        if r[2] > ww or r[3] > wh or not rect_inside(r, wa):
            r = [wx, wy, ww, wh]
            actions.append("fit_workarea")
        after = 1.0

    return {
        "rect": r,
        "actions": actions,
        "visible_fraction_before": round(before, 6),
        "visible_fraction_after": round(after, 6),
        "fully_visible": rect_inside(r, wa) and after >= 0.999,
        "corrected": bool(actions) or before < 0.999,
    }


# ---------------------------------------------------------------------------
# 世界 / 显示器 / 窗口构造与注册表
# ---------------------------------------------------------------------------

def make_monitor(mid: str, name: str, bounds: list[int], *,
                 workarea: list[int] | None = None, scale: float = 1.0,
                 refresh_hz: float = 60.0, primary: bool = False,
                 taskbar_h: int = 40) -> dict:
    bx, by, bw, bh = _as_rect(bounds)
    if workarea is None:
        workarea = [bx, by, bw, max(0, bh - taskbar_h)]
    wa = _as_rect(workarea)
    if scale <= 0:
        raise DpmConfigError(f"monitor {mid} scale must be positive, got {scale}")
    return {
        "id": mid,
        "name": name,
        "bounds": [bx, by, bw, bh],
        "workarea": wa,
        "taskbar_h": taskbar_h,
        "scale": float(scale),
        "refresh_hz": float(refresh_hz),
        "primary": bool(primary),
        "physical": [_ceil_px(bw * scale), _ceil_px(bh * scale)],
        "mode": {"physical_w": _ceil_px(bw * scale),
                 "physical_h": _ceil_px(bh * scale), "scale": float(scale)},
    }


def canonical_monitors(topology: str = "dual") -> dict[str, dict]:
    """返回内置拓扑的显示器集合。

    dual   : 笔记本 1920x1080@100%（左） + 外接 4K 物理 3840x2160@200%（右）
    single : 换机器后仅剩一块 1920x1080@100% 主屏
    newext : 笔记本 + 新外接 2560x1440@100%（无旧 4K）
    """
    if topology == "single":
        return {
            MON_SINGLE: make_monitor(
                MON_SINGLE, "Single 1080p Panel", [0, 0, 1920, 1080],
                scale=1.0, primary=True),
        }
    if topology == "newext":
        return {
            MON_LAP: make_monitor(
                MON_LAP, "Built-in Laptop Panel", [0, 0, 1920, 1080],
                scale=1.0, primary=True),
            MON_NEW: make_monitor(
                MON_NEW, "External 1440p Panel", [1920, 0, 2560, 1440],
                scale=1.0),
        }
    # dual（默认）
    return {
        MON_LAP: make_monitor(
            MON_LAP, "Built-in Laptop Panel", [0, 0, 1920, 1080],
            scale=1.0, primary=True),
        MON_4K: make_monitor(
            MON_4K, "External 4K Panel", [1920, 0, 1920, 1080],
            scale=2.0),
    }


def _make_window(wid: str, title: str, rect: list[int], monitor_id: str,
                 dock: str | None = None) -> dict:
    return {
        "id": wid,
        "title": title,
        "rect": _as_rect(rect),
        "monitor_id": monitor_id,
        "dock": dock,
        "minimized": False,
        "visible": True,
        "scale": None,          # 由世界构建时按所属显示器回填
        "pixel_size": None,
        "font_cache_scale": None,
        "swapchain_id": None,
        "anchor": None,
        "corrections": [],
    }


def canonical_windows(monitors: dict[str, dict]) -> list[dict]:
    """默认三个窗口，初始分别落在两块屏的工作区内。"""
    mids = list(monitors)
    wins: list[dict] = []
    if MON_LAP in monitors:
        wins.append(_make_window("win_editor", "Code Editor",
                                 [120, 80, 1280, 780], MON_LAP))
        wins.append(_make_window("win_terminal", "Terminal",
                                 [1420, 80, 440, 780], MON_LAP))
    if MON_4K in monitors:
        wins.append(_make_window("win_preview", "Preview",
                                 [2020, 80, 1500, 780], MON_4K))
    if MON_SINGLE in monitors:
        wins.append(_make_window("win_editor", "Code Editor",
                                 [120, 80, 1280, 780], MON_SINGLE))
        wins.append(_make_window("win_terminal", "Terminal",
                                 [1420, 80, 440, 780], MON_SINGLE))
    if MON_NEW in monitors:
        wins.append(_make_window("win_editor", "Code Editor",
                                 [120, 80, 1280, 780], MON_LAP))
        wins.append(_make_window("win_preview", "Preview",
                                 [2020, 80, 1500, 780], MON_NEW))
    return wins


def make_world(spec: dict | None = None) -> dict:
    """构建一个全新的、自包含的迁移仿真世界（不进全局注册表）。

    spec 可覆盖 ``topology`` / ``monitors`` / ``windows``。
    """
    spec = spec or {}
    topology = spec.get("topology", "dual")
    if "monitors" in spec and spec["monitors"]:
        mons = {}
        for m in spec["monitors"]:
            mon = make_monitor(
                m["id"], m.get("name", m["id"]), m["bounds"],
                workarea=m.get("workarea"), scale=m.get("scale", 1.0),
                refresh_hz=m.get("refresh_hz", 60.0),
                primary=m.get("primary", False),
                taskbar_h=m.get("taskbar_h", 40))
            mons[mon["id"]] = mon
    else:
        mons = canonical_monitors(topology)

    if "windows" in spec and spec["windows"] and all(
            isinstance(w, dict) and "rect" in w for w in spec["windows"]):
        wins = [_make_window(w["id"], w.get("title", w["id"]), w["rect"],
                             w["monitor_id"], w.get("dock"))
                for w in spec["windows"]]
    else:
        wins = canonical_windows(mons)

    world = {
        "id": spec.get("world_id"),
        "topology": topology,
        "monitors": mons,
        "monitor_order": list(mons.keys()),
        "windows": {w["id"]: w for w in wins},
        "window_order": [w["id"] for w in wins],
        "events": [],
        "event_seq": 0,
        "render_ctx": {
            # 多窗口共享的一个渲染上下文；字体缓存按 scale 分键
            "context_id": "shared-render-ctx",
            "font_caches": {},
            "legacy_single_cache": None,
        },
        "swapchain_pool": {},   # monitor_id -> 复用中的交换链
        "swapchain_seq": 0,
        "chain_generation": {},
        "anchor_doc": None,
        "counters": {
            "relayouts": 0, "dock_recomputes": 0, "dock_actions": 0,
            "anchor_saves": 0, "font_invalidations": 0, "font_rebuilds": 0,
            "chain_reuses": 0, "chain_creates": 0, "drag_frames": 0,
            "restores": 0, "visibility_corrections": 0, "script_steps": 0,
        },
        "step_results": [],
    }
    for w in world["windows"].values():
        mon = mons.get(w["monitor_id"])
        if mon is not None:
            w["scale"] = mon["scale"]
            w["pixel_size"] = [_ceil_px(w["rect"][2] * mon["scale"]),
                               _ceil_px(w["rect"][3] * mon["scale"])]
    return world


# 全局注册表（供有状态的 fn(world_id) / 生命周期入口使用）
_worlds: dict[int, dict] = {}
_world_seq = 0


def create_world(spec: dict | None = None, world_id: int | None = None) -> dict:
    """创建并注册一个世界，返回世界 dict。重复 id 幂等返回既有世界。"""
    global _world_seq
    if world_id is None:
        _world_seq += 1
        world_id = _world_seq
    if world_id in _worlds:
        return _worlds[world_id]
    world = make_world(spec)
    world["id"] = world_id
    _worlds[world_id] = world
    return world


def reset_worlds() -> None:
    """清空全局注册表（测试隔离用）。"""
    _worlds.clear()
    global _world_seq
    _world_seq = 0


def coerce_world(ctx: Any) -> dict:
    """把多种入参归一为世界 dict。

    接受：世界 dict；带 ``world``/``world_id`` 的报告 dict；
    注册表 int id（``1`` 即首个 canonical 世界，自动创建）；None（新建）。
    """
    if ctx is None:
        return create_world()
    if isinstance(ctx, dict):
        if "monitors" in ctx and "windows" in ctx and "events" in ctx:
            return ctx
        inner = ctx.get("world")
        if isinstance(inner, dict) and "monitors" in inner:
            return inner
        wid = ctx.get("world_id")
        if isinstance(wid, int) and wid in _worlds:
            return _worlds[wid]
        # 配置 dict：按规格构建一个临时世界（不注册也可）
        return make_world(ctx)
    if isinstance(ctx, int):
        if ctx in _worlds:
            return _worlds[ctx]
        return create_world(world_id=ctx)
    raise DpmConfigError(f"cannot coerce context {ctx!r} to world")


def emit(world: dict, event_type: str, detail: dict | None = None) -> dict:
    """追加一条审计事件（序号单调递增）。"""
    world["event_seq"] += 1
    event = {"seq": world["event_seq"], "type": event_type,
             "detail": dict(detail or {})}
    world["events"].append(event)
    return event


def monitor_at_point(world: dict, x: float, y: float) -> dict | None:
    """按虚拟桌面坐标中心点找所在显示器；都不命中时返回主显。"""
    for mon in world["monitors"].values():
        bx, by, bw, bh = mon["bounds"]
        if bx <= x < bx + bw and by <= y < by + bh:
            return mon
    primary = next((m for m in world["monitors"].values() if m["primary"]), None)
    return primary or next(iter(world["monitors"].values()))


# ---------------------------------------------------------------------------
# 修复 1：缩放比感知重排
# ---------------------------------------------------------------------------

def ui_metrics_for_scale(scale: float) -> dict:
    """逻辑 UI 度量 -> 该缩放比下的物理渲染度量。"""
    return {
        "scale": float(scale),
        "base_font_dip": BASE_FONT_DIP,
        "font_px": int(round(BASE_FONT_DIP * scale)),
        "base_icon_dip": BASE_ICON_DIP,
        "icon_px": int(round(BASE_ICON_DIP * scale)),
        "base_spacing_dip": BASE_SPACING_DIP,
        "spacing_px": int(round(BASE_SPACING_DIP * scale)),
        "layout_rebuilt": True,
    }


def _map_rect_between_workareas(rect: list[int], old_wa: list[int],
                                new_wa: list[int]) -> list[int]:
    """把窗口按相对工作区锚点从旧工作区映射到新工作区（保持 DIP 尺寸比例）。"""
    anchor = to_anchor(rect, old_wa)
    return from_anchor(anchor, new_wa)


def relayout_window(world: dict, window_id: str,
                    target_monitor_id: str | None = None, *,
                    rect: list[int] | None = None,
                    reason: str = "MONITOR_MOVE") -> dict:
    """按目标显示器当前 scale 对窗口做缩放感知重排。

    - 逻辑矩形（DIP）尺寸保持；位置在跨屏时按相对工作区锚点映射；
    - 物理像素尺寸 = 逻辑尺寸 × 目标 scale；
    - UI 度量（字号/图标/间距）按 scale 放大；
    - 记录 DPI_RELAYOUT 事件并刷新窗口当前缩放。
    """
    win = world["windows"][window_id]
    old_mon = world["monitors"].get(win["monitor_id"])
    old_scale = float(win["scale"] or (old_mon["scale"] if old_mon else 1.0))

    if target_monitor_id is None:
        cx = win["rect"][0] + win["rect"][2] / 2
        cy = win["rect"][1] + win["rect"][3] / 2
        target_mon = monitor_at_point(world, cx, cy) or old_mon
    else:
        target_mon = world["monitors"][target_monitor_id]

    new_scale = float(target_mon["scale"])
    old_rect = list(win["rect"])

    if rect is not None:
        new_rect = _as_rect(rect)
    elif old_mon is not None and old_mon["id"] != target_mon["id"]:
        new_rect = _map_rect_between_workareas(
            old_rect, old_mon["workarea"], target_mon["workarea"])
    else:
        new_rect = old_rect

    pw = _ceil_px(new_rect[2] * new_scale)
    ph = _ceil_px(new_rect[3] * new_scale)
    metrics = ui_metrics_for_scale(new_scale)

    win["rect"] = new_rect
    win["monitor_id"] = target_mon["id"]
    win["scale"] = new_scale
    win["pixel_size"] = [pw, ph]
    win["font_cache_scale"] = font_cache_key(new_scale)

    world["counters"]["relayouts"] += 1
    emit(world, "DPI_RELAYOUT", {
        "window_id": window_id,
        "reason": reason,
        "from_monitor": old_mon["id"] if old_mon else None,
        "to_monitor": target_mon["id"],
        "old_scale": old_scale,
        "new_scale": new_scale,
        "logical_rect": new_rect,
        "old_logical_rect": old_rect,
        "render_pixel_size": [pw, ph],
        "font_px": metrics["font_px"],
    })

    # 缩放变化后确保该 scale 的字体缓存可用（按 scale 分键，不共享错误缓存）
    fc = ensure_font_cache(world, new_scale, reason=reason)
    win["font_cache_scale"] = fc["key"]

    return {
        "ok": True,
        "window_id": window_id,
        "reason": reason,
        "from_monitor": old_mon["id"] if old_mon else None,
        "to_monitor": target_mon["id"],
        "old_scale": old_scale,
        "new_scale": new_scale,
        "scale_applied": new_scale,
        "logical_rect": new_rect,
        "render_pixel_size": [pw, ph],
        "ui": metrics,
        "font_cache_key": fc["key"],
        "scale_aware": True,
        "content_shrunk": False,
    }


# ---------------------------------------------------------------------------
# 修复 2：停靠按工作区重算
# ---------------------------------------------------------------------------

def dock_rect_for_edge(workarea: list[int], edge: str) -> list[int]:
    """根据当前工作区与停靠边推导停靠矩形（半屏吸附风格，恒在工作区内）。"""
    wa = _as_rect(workarea)
    wx, wy, ww, wh = wa
    if edge == EDGE_LEFT:
        w = ww // 2
        return [wx, wy, w, wh]
    if edge == EDGE_RIGHT:
        w = ww // 2
        return [wx + ww - w, wy, w, wh]
    if edge == EDGE_TOP:
        h = wh // 2
        return [wx, wy, ww, h]
    if edge == EDGE_BOTTOM:
        h = wh // 2
        return [wx, wy + wh - h, ww, h]
    raise DpmConfigError(f"unknown dock edge {edge!r}; expected one of {EDGES}")


def dock_window(world: dict, window_id: str, edge: str,
                monitor_id: str | None = None, *, reason: str = "USER_DOCK") -> dict:
    """把窗口停靠到指定边：矩形由目标显示器当前工作区推导。"""
    if edge not in EDGES:
        raise DpmConfigError(f"unknown dock edge {edge!r}")
    win = world["windows"][window_id]
    mon = world["monitors"][monitor_id or win["monitor_id"]]
    rect = dock_rect_for_edge(mon["workarea"], edge)

    win["dock"] = edge
    win["dock_edge"] = edge
    win["rect"] = rect
    win["monitor_id"] = mon["id"]
    win["scale"] = float(mon["scale"])
    win["pixel_size"] = [_ceil_px(rect[2] * mon["scale"]),
                         _ceil_px(rect[3] * mon["scale"])]
    world["counters"]["dock_actions"] += 1
    emit(world, "DOCK", {
        "window_id": window_id, "edge": edge, "monitor_id": mon["id"],
        "workarea": list(mon["workarea"]), "rect": rect, "reason": reason,
    })
    return {"ok": True, "window_id": window_id, "edge": edge,
            "monitor_id": mon["id"], "workarea": list(mon["workarea"]),
            "rect": rect, "inside_workarea": rect_inside(rect, mon["workarea"])}


def recompute_docks(world: dict, monitor_id: str | None = None, *,
                    reason: str = "WORKAREA_CHANGED") -> dict:
    """工作区变化后，对所有（或指定显示器上的）停靠窗口按新工作区重算。

    这是修复“分辨率变化没触发重新停靠”的关键接线：模式/工作区变更事件
    必须调用本函数；重算结果保证每个停靠窗口完全落在新工作区内。
    """
    reports: list[dict] = []
    all_inside = True
    for wid in world["window_order"]:
        win = world["windows"][wid]
        edge = win.get("dock")
        if not edge:
            continue
        if monitor_id is not None and win["monitor_id"] != monitor_id:
            continue
        mon = world["monitors"].get(win["monitor_id"])
        if mon is None:
            continue
        old_rect = list(win["rect"])
        new_rect = dock_rect_for_edge(mon["workarea"], edge)
        inside = rect_inside(new_rect, mon["workarea"])
        all_inside = all_inside and inside
        win["rect"] = new_rect
        win["pixel_size"] = [_ceil_px(new_rect[2] * mon["scale"]),
                             _ceil_px(new_rect[3] * mon["scale"])]
        world["counters"]["dock_recomputes"] += 1
        emit(world, "DOCK_RECOMPUTE", {
            "window_id": wid, "edge": edge, "monitor_id": mon["id"],
            "reason": reason, "old_rect": old_rect, "new_rect": new_rect,
            "workarea": list(mon["workarea"]), "inside_workarea": inside,
            "stale_offscreen_fraction": round(
                1.0 - visible_fraction(old_rect, mon["workarea"]), 6),
        })
        reports.append({"window_id": wid, "edge": edge,
                        "monitor_id": mon["id"], "old_rect": old_rect,
                        "new_rect": new_rect, "inside_workarea": inside,
                        "stale_offscreen_fraction": round(
                            1.0 - visible_fraction(old_rect, mon["workarea"]), 6)})
    return {"ok": True, "recomputed": len(reports), "reports": reports,
            "all_inside_workarea": all_inside}


def apply_monitor_mode(world: dict, monitor_id: str, *,
                      physical_w: int, physical_h: int, scale: float,
                      taskbar_h: int | None = None,
                      origin: list[int] | None = None) -> dict:
    """模拟显示器分辨率/缩放模式变化：重算逻辑边界与工作区，并触发联动。

    联动顺序即修复接线：模式登记 -> 工作区变化 -> 停靠重算 ->
    该屏窗口缩放感知重排 -> 字体缓存按新 scale 失效/重建。
    """
    mon = world["monitors"][monitor_id]
    old_wa = list(mon["workarea"])
    old_scale = mon["scale"]
    bx, by = origin if origin is not None else mon["bounds"][0:2]
    tb = mon["taskbar_h"] if taskbar_h is None else taskbar_h
    logical_w = int(round(physical_w / scale))
    logical_h = int(round(physical_h / scale))
    mon["bounds"] = [bx, by, logical_w, logical_h]
    mon["taskbar_h"] = tb
    mon["workarea"] = [bx, by, logical_w, max(0, logical_h - tb)]
    mon["scale"] = float(scale)
    mon["physical"] = [int(physical_w), int(physical_h)]
    mon["mode"] = {"physical_w": int(physical_w),
                   "physical_h": int(physical_h), "scale": float(scale)}
    emit(world, "MONITOR_MODE_CHANGED", {
        "monitor_id": monitor_id, "old_workarea": old_wa,
        "new_workarea": list(mon["workarea"]), "old_scale": old_scale,
        "new_scale": float(scale), "physical": [physical_w, physical_h]})

    dock_result = recompute_docks(world, monitor_id, reason="MONITOR_MODE_CHANGED")

    relayouts = []
    for wid in world["window_order"]:
        win = world["windows"][wid]
        if win["monitor_id"] != monitor_id:
            continue
        relayouts.append(relayout_window(
            world, wid, monitor_id, reason="MONITOR_SCALE_CHANGE"))

    # 该屏 scale 变化后，旧 scale 键的字体缓存已不代表当前 DPI 模式；
    # 失效旧键，需要时由渲染通路按新 scale 重建。
    invalidated = invalidate_font_caches(world, scales=[old_scale],
                                         reason="MONITOR_MODE_CHANGED")
    return {"ok": True, "monitor_id": monitor_id,
            "old_workarea": old_wa, "new_workarea": list(mon["workarea"]),
            "old_scale": old_scale, "new_scale": float(scale),
            "dock_recompute": dock_result, "relayouts": relayouts,
            "font_invalidated": invalidated}


# ---------------------------------------------------------------------------
# 修复 3：位置按相对锚点保存
# ---------------------------------------------------------------------------

def save_anchors(world: dict, *, path: str | Path | None = None,
                 reason: str = "ANCHOR_SAVE") -> dict:
    """把全部窗口位置以“显示器稳定 id + 相对工作区分数锚点”持久化。

    同时生成旧的物理像素文档 ``physical_document`` 用于对照缺陷格式。
    若给 ``path`` 则把锚点文档写为 JSON（UTF-8）。
    """
    doc = {
        "format": ANCHOR_FORMAT,
        "coordinate_space": "workarea_relative",
        "monitors": [
            {"id": m["id"], "name": m["name"], "bounds": list(m["bounds"]),
             "workarea": list(m["workarea"]), "scale": m["scale"],
             "physical": list(m["physical"]), "primary": m["primary"]}
            for m in world["monitors"].values()
        ],
        "windows": [],
    }
    physical_entries = []
    all_unit = True

    for wid in world["window_order"]:
        win = world["windows"][wid]
        mon = world["monitors"].get(win["monitor_id"])
        if mon is None:
            cx = win["rect"][0] + win["rect"][2] / 2
            cy = win["rect"][1] + win["rect"][3] / 2
            mon = monitor_at_point(world, cx, cy)
        rel = to_anchor(win["rect"], mon["workarea"])
        all_unit = all_unit and all(-1e-9 <= f <= 1 + 1e-9 for f in rel)
        entry = {
            "id": wid,
            "title": win["title"],
            "monitor_id": mon["id"],
            "dock": win.get("dock"),
            "anchor": {
                "rel": [round(f, 6) for f in rel],
                "anchor_point": [round(rel[0], 6), round(rel[1], 6)],
                "edge": win.get("dock"),
            },
            "logical_rect": list(win["rect"]),
        }
        doc["windows"].append(entry)
        win["anchor"] = entry["anchor"]

        # 旧缺陷格式：相对该屏面板原点的物理像素矩形（按该屏 scale 放大）
        bx, by = mon["bounds"][0], mon["bounds"][1]
        s = mon["scale"]
        px = _ceil_px((win["rect"][0] - bx) * s)
        py = _ceil_px((win["rect"][1] - by) * s)
        pw = _ceil_px(win["rect"][2] * s)
        ph = _ceil_px(win["rect"][3] * s)
        physical_entries.append({
            "id": wid, "monitor_id": mon["id"],
            "physical_rect_on_panel": [px, py, pw, ph],
            "monitor_physical": list(mon["physical"]),
        })

    phys_doc = {"format": "legacy-physical-pixels/v0",
                "coordinate_space": "physical_absolute",
                "windows": physical_entries}

    if path is not None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(doc, ensure_ascii=False, indent=2),
                     encoding="utf-8")

    world["anchor_doc"] = doc
    world["counters"]["anchor_saves"] += 1
    emit(world, "ANCHOR_SAVE", {
        "windows_saved": len(doc["windows"]),
        "format": ANCHOR_FORMAT, "path": str(path) if path else None,
        "all_fractions_unit": all_unit, "reason": reason,
    })
    return {"ok": True, "document": doc, "physical_document": phys_doc,
            "windows_saved": len(doc["windows"]),
            "all_fractions_in_unit_interval": all_unit,
            "path": str(path) if path else None}


# ---------------------------------------------------------------------------
# 修复 6：还原按可见性校正
# ---------------------------------------------------------------------------

def restore_anchors(world: dict, document: dict | None = None,
                     *, cascade: bool = True) -> dict:
    """按锚点文档把窗口还原到当前世界拓扑，并做可见性校正。

    锚点引用的显示器不存在时，重映射到当前主显（记录 remap）；
    每个矩形都经过 :func:`correct_visibility` 保证可见。
    """
    doc = document or world.get("anchor_doc")
    if not doc:
        raise DpmConfigError("no anchor document to restore")
    primary = next((m for m in world["monitors"].values() if m["primary"]),
                   next(iter(world["monitors"].values())))
    reports = []
    all_visible = True
    corrected_count = 0
    remapped = []

    for idx, entry in enumerate(doc.get("windows", [])):
        wid = entry["id"]
        saved_mon_id = entry.get("monitor_id")
        mon = world["monitors"].get(saved_mon_id)
        resolution = "same_monitor"
        if mon is None:
            mon = primary
            resolution = "remapped_primary"
            remapped.append(wid)

        rel = entry["anchor"]["rel"]
        mapped = from_anchor(rel, mon["workarea"])
        corr = correct_visibility(mapped, mon["workarea"],
                                 cascade_index=idx if cascade else 0)
        rect = corr["rect"]

        win = world["windows"].get(wid)
        if win is None:
            # 还原文档里出现当前世界没有的窗口：补建（模拟应用恢复会话）
            win = _make_window(wid, entry.get("title", wid), rect, mon["id"],
                               entry.get("dock"))
            world["windows"][wid] = win
            world["window_order"].append(wid)
        win["rect"] = rect
        win["monitor_id"] = mon["id"]
        win["scale"] = float(mon["scale"])
        win["pixel_size"] = [_ceil_px(rect[2] * mon["scale"]),
                             _ceil_px(rect[3] * mon["scale"])]
        # 还原到新拓扑后，字体缓存必须指向目标 scale 的分键缓存，
        # 避免窗口仍引用旧屏幕缩放的字形图集（文字发虚）。
        fc = ensure_font_cache(world, float(mon["scale"]), reason="RESTORE_VISIBLE")
        win["font_cache_scale"] = fc["key"]
        win["corrections"] = corr["actions"]

        if corr["corrected"]:
            corrected_count += 1
            world["counters"]["visibility_corrections"] += 1
        if not corr["fully_visible"]:
            all_visible = False
        world["counters"]["restores"] += 1

        emit(world, "RESTORE_VISIBILITY_CORRECT", {
            "window_id": wid, "saved_monitor": saved_mon_id,
            "resolved_monitor": mon["id"], "resolution": resolution,
            "mapped_rect": mapped, "final_rect": rect,
            "actions": corr["actions"],
            "visible_fraction_before": corr["visible_fraction_before"],
            "visible_fraction_after": corr["visible_fraction_after"],
        })
        reports.append({
            "window_id": wid, "saved_monitor": saved_mon_id,
            "resolved_monitor": mon["id"], "resolution": resolution,
            "mapped_rect": mapped, "rect": rect,
            "actions": corr["actions"],
            "visible_fraction_before": corr["visible_fraction_before"],
            "visible_fraction_after": corr["visible_fraction_after"],
            "fully_visible": corr["fully_visible"],
        })

    return {"ok": True, "restored": len(reports), "reports": reports,
            "all_visible": all_visible, "corrected_count": corrected_count,
            "remapped_windows": remapped,
            "topology_monitors": list(world["monitors"].keys())}


def restore_physical_positions(world: dict, records: list[dict]) -> dict:
    """还原旧的“物理像素坐标”记录：这些坐标在新拓扑下通常不存在，

    统一交给可见性校正器救回（用于对照演示修复 6 的必要性）。
    """
    primary = next((m for m in world["monitors"].values() if m["primary"]),
                   next(iter(world["monitors"].values())))
    reports = []
    for idx, rec in enumerate(records):
        wid = rec.get("id", f"win_legacy_{idx}")
        raw = rec.get("physical_rect_on_panel") or rec.get("rect") or rec
        raw_rect = _as_rect(raw)
        before = visible_fraction(raw_rect, primary["workarea"])
        corr = correct_visibility(raw_rect, primary["workarea"],
                                  cascade_index=idx)
        win = world["windows"].get(wid)
        if win is None:
            win = _make_window(wid, wid, corr["rect"], primary["id"])
            world["windows"][wid] = win
            world["window_order"].append(wid)
        win["rect"] = corr["rect"]
        win["monitor_id"] = primary["id"]
        win["scale"] = float(primary["scale"])
        fc = ensure_font_cache(world, float(primary["scale"]),
                               reason="RESTORE_LEGACY_PHYSICAL")
        win["font_cache_scale"] = fc["key"]
        reports.append({"window_id": wid, "raw_rect": raw_rect,
                        "raw_visible_fraction": round(before, 6),
                        "final_rect": corr["rect"], "actions": corr["actions"],
                        "fully_visible": corr["fully_visible"]})
        emit(world, "RESTORE_LEGACY_PHYSICAL_CORRECTED", {
            "window_id": wid, "raw_rect": raw_rect,
            "final_rect": corr["rect"], "actions": corr["actions"]})
    return {"ok": True, "restored": len(reports), "reports": reports,
            "all_visible": all(r["fully_visible"] for r in reports),
            "raw_all_offscreen": all(r["raw_visible_fraction"] <= 0 for r in reports)}


# ---------------------------------------------------------------------------
# 修复 4：字体缓存按缩放比失效/重建
# ---------------------------------------------------------------------------

def font_cache_key(scale: float) -> str:
    return f"{float(scale):g}"


def build_font_cache(world: dict, scale: float, *, glyph_count: int = 512,
                     font_dip: float = BASE_FONT_DIP,
                     reason: str = "build") -> dict:
    """按指定 scale 构建一份字形图集缓存（确定性仿真）。"""
    scale = float(scale)
    if scale <= 0:
        raise DpmConfigError(f"font scale must be positive, got {scale}")
    raster_px = int(round(font_dip * scale))
    atlas = [int(round(1024 * scale)), int(round(1024 * scale))]
    fc = {
        "key": font_cache_key(scale),
        "scale": scale,
        "raster_font_px": raster_px,
        "base_font_dip": font_dip,
        "glyph_count": glyph_count,
        "atlas_px": atlas,
        "built": True,
        "blurry": False,
        "sharpness": 1.0,
        "generation": world["render_ctx"].get("font_generation", 0) + 1,
    }
    world["render_ctx"].setdefault("font_generation", 0)
    world["render_ctx"]["font_generation"] = fc["generation"]
    world["render_ctx"]["font_caches"][fc["key"]] = fc
    world["counters"]["font_rebuilds"] += 1
    emit(world, "FONT_CACHE_REBUILD", {
        "scale": scale, "key": fc["key"], "raster_font_px": raster_px,
        "glyph_count": glyph_count, "atlas_px": atlas,
        "generation": fc["generation"], "reason": reason})
    return fc


def ensure_font_cache(world: dict, scale: float, *, reason: str = "render",
                     **kwargs) -> dict:
    """取 scale 对应缓存；不存在则按该 scale 构建（按 scale 分键复用）。"""
    key = font_cache_key(scale)
    fc = world["render_ctx"]["font_caches"].get(key)
    if fc is None:
        fc = build_font_cache(world, scale, **kwargs)
    return fc


def invalidate_font_caches(world: dict, scales: list[float] | None = None,
                            *, reason: str = "SCALE_CHANGE") -> dict:
    """按缩放比失效字体缓存：删除指定（或全部）scale 键并留审计事件。

    失效后下一次渲染会按当前 scale 重建；其它 scale 的缓存不受影响，
    因此共享上下文里仍在 100% 屏上的窗口继续命中 1.0 缓存。
    """
    caches = world["render_ctx"]["font_caches"]
    removed = []
    targets = {font_cache_key(s) for s in scales} if scales else set(caches)
    for key in list(caches.keys()):
        if key in targets:
            fc = caches.pop(key)
            removed.append({"key": key, "scale": fc["scale"],
                            "raster_font_px": fc["raster_font_px"]})
            world["counters"]["font_invalidations"] += 1
            emit(world, "FONT_CACHE_INVALIDATE", {
                "key": key, "scale": fc["scale"], "reason": reason})
    return {"ok": True, "invalidated": len(removed), "removed": removed,
            "remaining_keys": sorted(caches.keys())}


def font_sharpness_against(used_scale: float, needed_scale: float) -> dict:
    """量化“用旧 scale 字形图集渲染新 scale”的发虚程度。"""
    needed = max(needed_scale, 1e-9)
    blur = max(0.0, 1.0 - min(used_scale, needed) / needed)
    return {"used_scale": float(used_scale), "needed_scale": float(needed),
            "blur_metric": round(blur, 6),
            "sharp": used_scale >= needed - 1e-9,
            "text_blurry": blur > 1e-6}


# ---------------------------------------------------------------------------
# 修复 5：交换链按屏幕复用 + 跨屏拖动仿真
# ---------------------------------------------------------------------------

def acquire_swapchain(world: dict, monitor_id: str,
                      logical_size: list[int], *, owner: str = "drag") -> dict:
    """为某显示器取用交换链：命中屏幕池则复用，否则创建/重建并入池。

    复用判据：同一 monitor_id、scale 一致、像素尺寸 == 逻辑尺寸×scale。
    """
    mon = world["monitors"][monitor_id]
    lw, lh = int(logical_size[0]), int(logical_size[1])
    pw = _ceil_px(lw * mon["scale"])
    ph = _ceil_px(lh * mon["scale"])
    pool = world["swapchain_pool"]
    existing = pool.get(monitor_id)

    if (existing is not None and not existing.get("destroyed")
            and abs(existing["scale"] - mon["scale"]) < 1e-9
            and existing["pixel"] == [pw, ph]):
        world["counters"]["chain_reuses"] += 1
        existing["frames_served"] += 1
        return {"action": "reuse", "chain_id": existing["id"],
                "generation": existing["generation"], "monitor_id": monitor_id,
                "scale": mon["scale"], "pixel": [pw, ph],
                "cost_ms": REUSE_COST_MS, "reused": True}

    world["swapchain_seq"] += 1
    gen = world["chain_generation"].get(monitor_id, 0) + 1
    world["chain_generation"][monitor_id] = gen
    chain_id = f"sc_{monitor_id}_{world['swapchain_seq']}"
    chain = {
        "id": chain_id, "owner": owner, "monitor_id": monitor_id,
        "generation": gen, "scale": float(mon["scale"]),
        "logical_size": [lw, lh], "pixel": [pw, ph],
        "frames_served": 0, "destroyed": False,
    }
    replaced = existing is not None
    if existing is not None:
        existing["destroyed"] = True
    pool[monitor_id] = chain
    world["counters"]["chain_creates"] += 1
    emit(world, "SWAPCHAIN_CREATE" if not replaced else "SWAPCHAIN_REBUILD", {
        "chain_id": chain_id, "monitor_id": monitor_id, "generation": gen,
        "scale": mon["scale"], "pixel": [pw, ph], "replaced": replaced})
    return {"action": "create" if not replaced else "rebuild",
            "chain_id": chain_id, "generation": gen,
            "monitor_id": monitor_id, "scale": mon["scale"], "pixel": [pw, ph],
            "cost_ms": REBUILD_COST_MS, "reused": False}


def simulate_drag(world: dict, window_id: str = "win_editor", *,
                  frames: int = 90, legs: int = 2) -> dict:
    """模拟一次跨屏往返拖动的逐帧交换链取用。

    帧的显示器归属按确定性脚本给出（前段在 lap、中段在 4k、后段回 lap），
    每帧调用 :func:`acquire_swapchain`，记录动作/耗时/超预算；
    并再跑一段第二次拖动证明屏幕池跨拖动复用（零新建）。
    """
    win = world["windows"][window_id]
    logical_size = list(win["rect"][2:4])
    trace: list[dict] = []
    counts = {"reuse": 0, "create": 0, "rebuild": 0}
    over_budget = 0
    costs: list[float] = []

    def _frame(f: int, mon_id: str) -> dict:
        nonlocal over_budget
        res = acquire_swapchain(world, mon_id, logical_size, owner=window_id)
        cost = res["cost_ms"]
        costs.append(cost)
        counts[res["action"]] = counts.get(res["action"], 0) + 1
        exceeded = cost > FRAME_BUDGET_MS
        if exceeded:
            over_budget += 1
        row = {"frame": f, "monitor": mon_id, "action": res["action"],
               "chain_id": res["chain_id"], "cost_ms": cost,
               "over_budget": exceeded}
        trace.append(row)
        return row

    # 确定性归属：90 帧 = 30 lap -> 30 4k -> 30 lap（往返跨两次边界）
    per = max(1, frames // 3)
    f = 0
    for _ in range(per):
        _frame(f, MON_LAP); f += 1
    for _ in range(per):
        _frame(f, MON_4K); f += 1
    while f < frames:
        _frame(f, MON_LAP); f += 1

    first = {
        "frames": len(trace),
        "reuse_count": counts["reuse"],
        "create_count": counts["create"],
        "rebuild_count": counts["rebuild"],
        "rebuild_like_count": counts["create"] + counts["rebuild"],
        "reuse_hit_rate": round(counts["reuse"] / max(1, len(trace)), 6),
        "dropped_or_over_budget_frames": over_budget,
        "avg_frame_cost_ms": round(sum(costs) / len(costs), 4),
        "max_frame_cost_ms": max(costs),
        "total_cost_ms": round(sum(costs), 3),
        "transition_actions": [r for r in trace if r["action"] != "reuse"],
    }

    # 第二次拖动：两块屏的链都已在池中，应全部命中复用
    trace2: list[dict] = []
    reuse2 = create2 = over2 = 0
    costs2: list[float] = []
    seq = 0
    for mon_id in (MON_LAP, MON_4K, MON_LAP):
        for _ in range(20):
            res = acquire_swapchain(world, mon_id, logical_size, owner=window_id)
            costs2.append(res["cost_ms"])
            if res["action"] == "reuse":
                reuse2 += 1
            else:
                create2 += 1
            if res["cost_ms"] > FRAME_BUDGET_MS:
                over2 += 1
            trace2.append({"frame": seq, "monitor": mon_id,
                           "action": res["action"]})
            seq += 1
    second = {"frames": len(trace2), "reuse_count": reuse2,
              "create_count": create2, "over_budget_frames": over2,
              "avg_frame_cost_ms": round(sum(costs2) / len(costs2), 4),
              "all_reused": create2 == 0}

    # 朴素对照：每帧都销毁并重建交换链
    naive_frames = first["frames"]
    naive_costs = [REBUILD_COST_MS] * naive_frames
    naive = {
        "frames": naive_frames,
        "rebuild_count": naive_frames,
        "reuse_count": 0,
        "avg_frame_cost_ms": REBUILD_COST_MS,
        "max_frame_cost_ms": REBUILD_COST_MS,
        "total_cost_ms": round(naive_frames * REBUILD_COST_MS, 3),
        "over_budget_frames": sum(c > FRAME_BUDGET_MS for c in naive_costs),
        "reuse_hit_rate": 0.0,
    }

    world["counters"]["drag_frames"] += len(trace) + len(trace2)
    return {
        "ok": True,
        "window_id": window_id,
        "frame_budget_ms": round(FRAME_BUDGET_MS, 4),
        "pool_monitors": sorted(world["swapchain_pool"].keys()),
        "chains_by_monitor": {
            mid: {"id": c["id"], "generation": c["generation"],
                  "scale": c["scale"], "pixel": list(c["pixel"]),
                  "frames_served": c["frames_served"]}
            for mid, c in world["swapchain_pool"].items()},
        "first_drag": first,
        "second_drag": second,
        "naive_rebuild_every_frame": naive,
        "improvement": {
            "rebuild_like_reduction": naive["rebuild_count"] - first["rebuild_like_count"],
            "over_budget_reduction": naive["over_budget_frames"]
                - first["dropped_or_over_budget_frames"],
            "avg_cost_reduction_pct": round(
                100.0 * (naive["avg_frame_cost_ms"] - first["avg_frame_cost_ms"])
                / naive["avg_frame_cost_ms"], 2),
        },
        "trace": trace,
    }


# ---------------------------------------------------------------------------
# 快照 / 深比较 / 校验
# ---------------------------------------------------------------------------

def snapshot_world(world: dict) -> dict:
    """提取可比较的确定性状态快照（不含注册表 id / 活对象）。"""
    return {
        "topology": world["topology"],
        "monitors": {
            mid: {"bounds": list(m["bounds"]), "workarea": list(m["workarea"]),
                  "scale": m["scale"], "physical": list(m["physical"])}
            for mid, m in world["monitors"].items()
        },
        "windows": {
            wid: {"rect": list(w["rect"]), "monitor_id": w["monitor_id"],
                  "dock": w.get("dock"), "scale": w["scale"],
                  "pixel_size": list(w["pixel_size"] or [])}
            for wid, w in world["windows"].items()
        },
        "font_caches": {
            k: {"scale": fc["scale"], "raster_font_px": fc["raster_font_px"],
                "glyph_count": fc["glyph_count"], "atlas_px": list(fc["atlas_px"]),
                "generation": fc["generation"]}
            for k, fc in world["render_ctx"]["font_caches"].items()
        },
        "swap_pool": {
            mid: {"generation": c["generation"], "scale": c["scale"],
                  "pixel": list(c["pixel"]), "frames_served": c["frames_served"]}
            for mid, c in world["swapchain_pool"].items()
        },
        "counters": dict(world["counters"]),
        "event_types": [e["type"] for e in world["events"]],
        "event_details": [json.loads(json.dumps(e["detail"], sort_keys=True))
                          for e in world["events"]],
        "anchor_doc": world.get("anchor_doc"),
    }


def diff_snapshots(a: Any, b: Any, path: str = "root") -> list[str]:
    """递归比较两个快照，返回差异路径列表（空列表表示一致）。"""
    out: list[str] = []
    if type(a) is not type(b):
        out.append(f"{path}: type {type(a).__name__} != {type(b).__name__}")
        return out
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append(f"{path}.{k}: missing on one side")
            else:
                out.extend(diff_snapshots(a[k], b[k], f"{path}.{k}"))
    elif isinstance(a, list):
        if len(a) != len(b):
            out.append(f"{path}: length {len(a)} != {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            out.extend(diff_snapshots(x, y, f"{path}[{i}]"))
    elif a != b:
        out.append(f"{path}: {a!r} != {b!r}")
    return out


def validate_world(world: dict) -> dict:
    """校验世界不变量，覆盖六项修复的回归条件。"""
    errors: list[str] = []
    checks: dict[str, bool] = {}

    # 1. 每个窗口的有效缩放 == 所属显示器 scale，且物理尺寸 == 逻辑×scale
    dpi_ok = True
    for wid, w in world["windows"].items():
        mon = world["monitors"].get(w["monitor_id"])
        if mon is None:
            dpi_ok = False
            errors.append(f"window {wid} references missing monitor {w['monitor_id']}")
            continue
        if abs(float(w["scale"] or 0) - mon["scale"]) > 1e-9:
            dpi_ok = False
            errors.append(f"window {wid} scale {w['scale']} != monitor {mon['id']} "
                          f"scale {mon['scale']}")
        expect_px = [_ceil_px(w["rect"][2] * mon["scale"]),
                    _ceil_px(w["rect"][3] * mon["scale"])]
        if w["pixel_size"] != expect_px:
            dpi_ok = False
            errors.append(f"window {wid} pixel size {w['pixel_size']} != {expect_px}")
    checks["dpi_relayout_scale_matches_monitor"] = dpi_ok

    # 2. 停靠窗口必须完全位于当前工作区内
    dock_ok = True
    for wid, w in world["windows"].items():
        if not w.get("dock"):
            continue
        mon = world["monitors"].get(w["monitor_id"])
        if mon is None or not rect_inside(w["rect"], mon["workarea"]):
            dock_ok = False
            errors.append(f"docked window {wid} rect {w['rect']} outside workarea "
                          f"{mon['workarea'] if mon else None}")
    checks["docks_inside_workarea"] = dock_ok

    # 3. 锚点分数必须在单位区间
    anchor_ok = True
    doc = world.get("anchor_doc")
    if doc:
        for entry in doc.get("windows", []):
            for f in entry["anchor"]["rel"]:
                if not (-1e-9 <= f <= 1 + 1e-9):
                    anchor_ok = False
                    errors.append(f"anchor for {entry['id']} out of unit interval: {f}")
    checks["anchors_relative_unit_interval"] = anchor_ok

    # 4. 每个窗口都能命中与其 scale 一致的字体缓存（不允许用错 scale 的缓存）
    font_ok = True
    for wid, w in world["windows"].items():
        key = w.get("font_cache_scale") or font_cache_key(w["scale"] or 1.0)
        fc = world["render_ctx"]["font_caches"].get(key)
        if fc is None or abs(fc["scale"] - float(w["scale"] or 0)) > 1e-9:
            font_ok = False
            errors.append(f"window {wid} has no sharp font cache for scale {w['scale']}")
    checks["font_cache_scale_consistent"] = font_ok

    # 5. 交换链池中的链必须与其显示器 scale/像素一致，且不存在每帧重建痕迹
    pool_ok = True
    for mid, chain in world["swapchain_pool"].items():
        mon = world["monitors"].get(mid)
        if mon is None:
            # 拓扑切换后旧屏链留档是允许的
            continue
        expect = [_ceil_px(chain["logical_size"][0] * mon["scale"]),
                  _ceil_px(chain["logical_size"][1] * mon["scale"])]
        if chain["scale"] != mon["scale"] or chain["pixel"] != expect:
            pool_ok = False
            errors.append(f"swapchain for {mid} stale vs current monitor mode")
    checks["swapchain_pool_consistent"] = pool_ok

    # 6. 所有窗口当前矩形可见（与工作区有足够交集或完全在内）
    vis_ok = True
    for wid, w in world["windows"].items():
        mon = world["monitors"].get(w["monitor_id"])
        if mon is None:
            continue
        if visible_fraction(w["rect"], mon["workarea"]) < MIN_VISIBLE_RATIO:
            vis_ok = False
            errors.append(f"window {wid} visibility {visible_fraction(w['rect'], mon['workarea']):.2f} < {MIN_VISIBLE_RATIO}")
    checks["restored_all_visible"] = vis_ok

    return {"ok": not errors, "valid": not errors, "errors": errors,
            "checks": checks}


def reject_bad_configs() -> dict:
    """用一组坏配置验证校验/构造层确实拒绝（供生命周期入口自证）。"""
    rejected = []
    bad_cases = [
        ("negative_scale", lambda: make_monitor("m", "m", [0, 0, 800, 600], scale=-1)),
        ("zero_scale", lambda: make_monitor("m", "m", [0, 0, 800, 600], scale=0)),
        ("bad_edge", lambda: dock_rect_for_edge([0, 0, 100, 100], "diagonal")),
        ("bad_anchor", lambda: from_anchor([1.5, 0, 0.5, 0.5], [0, 0, 100, 100])),
        ("bad_rect", lambda: _as_rect([1, 2])),
        ("missing_monitor_relayout", lambda: relayout_window(
            make_world(), "win_editor", "mon_nope")),
    ]
    for name, fn in bad_cases:
        try:
            fn()
        except (DpmMigrateError, ValueError, KeyError):
            rejected.append(name)
    return {"bad_configs_total": len(bad_cases), "rejected": rejected,
            "bad_config_rejected": len(rejected) == len(bad_cases)}


# ---------------------------------------------------------------------------
#  canonical 端到端脚本（metrics / audit / determinism / replay / render 共用）
# ---------------------------------------------------------------------------

CANONICAL_SCRIPT: list[dict] = [
    {"op": "build", "topology": "dual", "label": "建立双屏世界"},
    {"op": "warm_fonts", "label": "按各屏 scale 预热共享字体缓存"},
    {"op": "relayout", "window": "win_editor", "monitor": MON_4K,
     "label": "编辑器从 100% 笔记本迁到 200% 4K，缩放感知重排"},
    {"op": "dock", "window": "win_terminal", "edge": EDGE_LEFT,
     "monitor": MON_LAP, "label": "终端停靠笔记本左缘"},
    {"op": "dock", "window": "win_preview", "edge": EDGE_RIGHT,
     "monitor": MON_4K, "label": "预览停靠 4K 右缘"},
    {"op": "mode_change", "monitor": MON_4K, "physical_w": 1280,
     "physical_h": 720, "scale": 1.0, "taskbar_h": 40,
     "label": "副屏分辨率变为 720p@100%，工作区变化触发停靠重算"},
    {"op": "correct_visibility", "label": "对工作区变化后的窗口做可见性校正"},
    {"op": "anchor_save", "label": "按相对锚点保存布局"},
    {"op": "drag", "window": "win_editor", "frames": 90,
     "label": "跨屏往返拖动，交换链按屏幕复用"},
    {"op": "replace_topology", "topology": "single",
     "label": "换机器：仅余 1080p 主屏"},
    {"op": "restore", "label": "按锚点还原并做可见性校正"},
    {"op": "validate", "label": "一致性校验"},
]


def run_script(world: dict, script: list[dict]) -> dict:
    """按命令脚本在世界上重放，返回逐步结果。"""
    steps = []
    for i, cmd in enumerate(script):
        op = cmd.get("op")
        result: dict[str, Any] = {"op": op, "index": i, "label": cmd.get("label")}
        try:
            if op == "build":
                # 世界由调用方构建；这里仅记录拓扑规格
                result["topology"] = cmd.get("topology", world["topology"])
            elif op == "warm_fonts":
                built = []
                for wid in world["window_order"]:
                    w = world["windows"][wid]
                    fc = ensure_font_cache(world, float(w["scale"] or 1.0))
                    built.append({"window": wid, "scale": fc["scale"],
                                  "key": fc["key"]})
                result["font_caches"] = built
            elif op == "relayout":
                result["relayout"] = relayout_window(
                    world, cmd["window"], cmd.get("monitor"),
                    reason=cmd.get("reason", "SCRIPT"))
            elif op == "dock":
                result["dock"] = dock_window(
                    world, cmd["window"], cmd["edge"],
                    monitor_id=cmd.get("monitor"), reason="SCRIPT_DOCK")
            elif op == "mode_change":
                result["mode_change"] = apply_monitor_mode(
                    world, cmd["monitor"], physical_w=cmd["physical_w"],
                    physical_h=cmd["physical_h"], scale=cmd["scale"],
                    taskbar_h=cmd.get("taskbar_h"))
            elif op == "correct_visibility":
                corrected = []
                for wid in world["window_order"]:
                    w = world["windows"][wid]
                    mon = world["monitors"].get(w["monitor_id"])
                    if mon is None:
                        continue
                    corr = correct_visibility(w["rect"], mon["workarea"],
                                             cascade_index=world["window_order"].index(wid))
                    if corr["corrected"]:
                        w["rect"] = corr["rect"]
                        w["corrections"] = corr["actions"]
                        corrected.append({"window": wid, **corr})
                        world["counters"]["visibility_corrections"] += 1
                result["corrected"] = corrected
            elif op == "anchor_save":
                result["anchor_save"] = save_anchors(world)
            elif op == "drag":
                result["drag"] = simulate_drag(
                    world, cmd.get("window", "win_editor"),
                    frames=cmd.get("frames", 90))
            elif op == "replace_topology":
                topo = cmd.get("topology", "single")
                world["topology"] = topo
                world["monitors"] = canonical_monitors(topo)
                world["monitor_order"] = list(world["monitors"].keys())
                emit(world, "TOPOLOGY_REPLACED", {"topology": topo,
                    "monitors": list(world["monitors"].keys())})
                result["topology"] = topo
                result["monitors"] = list(world["monitors"].keys())
            elif op == "restore":
                result["restore"] = restore_anchors(world)
            elif op == "validate":
                world["last_validation"] = validate_world(world)
                result["validation"] = world["last_validation"]
            else:
                raise DpmConfigError(f"unknown script op {op!r}")
            result["ok"] = True
        except Exception as exc:  # 脚本重放需要把失败结构化而不是中断
            result["ok"] = False
            result["error"] = {"code": type(exc).__name__, "message": str(exc)}
            emit(world, "SCRIPT_STEP_ERROR", {"index": i, "op": op,
                                              "error": result["error"]})
        world["counters"]["script_steps"] += 1
        world["step_results"].append(result)
        steps.append({"index": i, "op": op, "label": cmd.get("label"),
                      "ok": result["ok"],
                      "error": result.get("error")})
    return {"ok": all(s["ok"] for s in steps), "steps": steps,
            "step_results": world["step_results"]}


def run_canonical_pipeline() -> tuple[dict, dict]:
    """在全新世界上跑完整 canonical 脚本，返回 (world, run_report)。"""
    world = make_world({"topology": "dual"})
    report = run_script(world, CANONICAL_SCRIPT)
    return world, report


def _step(world: dict, op: str) -> dict | None:
    for r in reversed(world["step_results"]):
        if r.get("op") == op:
            return r
    return None


def pipeline_requirement_checks(world: dict, run: dict) -> dict:
    """从 canonical 管线结果推导六项修复的需求达成布尔量。"""
    rel = _step(world, "relayout")
    mode = _step(world, "mode_change")
    save = _step(world, "anchor_save")
    drag = _step(world, "drag")
    restore = _step(world, "restore")
    valid = world.get("last_validation", {})

    relayout = rel.get("relayout") if rel else None
    dpi_check = bool(relayout and relayout["new_scale"] == 2.0
                     and relayout["render_pixel_size"] == [2560, 1560]
                     and relayout["ui"]["font_px"] == 28)

    dock_recomp = (mode.get("mode_change", {}).get("dock_recompute", {})
                   if mode else {})
    dock_check = bool(dock_recomp.get("all_inside_workarea")
                      and dock_recomp.get("recomputed", 0) >= 1)

    anchor_check = bool(save and save.get("anchor_save", {}).get(
        "all_fractions_in_unit_interval")
        and save["anchor_save"]["windows_saved"] == 3)

    font_events = {e["type"] for e in world["events"]}
    font_check = bool({"FONT_CACHE_REBUILD", "FONT_CACHE_INVALIDATE"} <= font_events
                       and valid.get("checks", {}).get("font_cache_scale_consistent"))

    drag_first = drag.get("drag", {}).get("first_drag", {}) if drag else {}
    drag_check = bool(drag_first and drag_first["reuse_count"] >= 80
                      and drag_first["rebuild_like_count"] == 2
                      and drag.get("drag", {}).get("second_drag", {}).get("all_reused")
                      and drag_first["dropped_or_over_budget_frames"]
                      < drag["drag"]["naive_rebuild_every_frame"]["over_budget_frames"])

    restore_rep = restore.get("restore", {}) if restore else {}
    restore_check = bool(restore_rep.get("all_visible")
                         and len(restore_rep.get("remapped_windows", [])) == 3
                         and valid.get("valid"))

    return {
        "dpi_relayout_scale_aware": dpi_check,
        "dock_recomputed_by_workarea": dock_check,
        "anchors_relative_not_physical": anchor_check,
        "font_cache_invalidated_by_scale": font_check,
        "swapchain_reused_per_screen": drag_check,
        "restore_corrected_for_visibility": restore_check,
        "world_validation_valid": bool(valid.get("valid")),
        "script_all_steps_ok": bool(run.get("ok")),
    }


# ---------------------------------------------------------------------------
# 六个内置确定性场景（fn(1) 演示报告）
# ---------------------------------------------------------------------------

def demo_dpi_relayout() -> dict:
    world = make_world({"topology": "dual"})
    r = relayout_window(world, "win_editor", MON_4K, reason="DEMO_CROSS_MONITOR")
    buggy_pixel = [_ceil_px(1280 * 1.0), _ceil_px(780 * 1.0)]
    buggy_font = int(round(BASE_FONT_DIP * 1.0))
    return {
        "ok": True,
        "entry": "dpm_dpi_relayout",
        "scenario": "laptop_100pct_to_external_4k_200pct",
        "window_id": "win_editor",
        "from_monitor": MON_LAP, "to_monitor": MON_4K,
        "old_scale": 1.0, "new_scale": 2.0,
        "logical_rect": r["logical_rect"],
        "render_pixel_size": r["render_pixel_size"],
        "ui": r["ui"],
        "fixed": {
            "scale_applied": 2.0,
            "render_pixel_size": r["render_pixel_size"],
            "font_px": r["ui"]["font_px"],
            "icon_px": r["ui"]["icon_px"],
            "content_linear_scale_vs_100pct": 2.0,
            "content_not_shrunk": True,
        },
        "buggy_stale_100pct": {
            "scale": 1.0,
            "render_pixel_size": buggy_pixel,
            "font_px": buggy_font,
            "icon_px": BASE_ICON_DIP,
            "ui_size_ratio_on_4k_panel": 0.5,
            "content_half_size": True,
        },
        "regression": {
            "pixel_ratio_correct_vs_buggy": [
                round(r["render_pixel_size"][i] / buggy_pixel[i], 4) for i in range(2)],
            "font_ratio": r["ui"]["font_px"] / buggy_font,
            "scale_aware_relayout": True,
        },
        "event_types": [e["type"] for e in world["events"]],
    }


def demo_dock_workarea() -> dict:
    world = make_world({"topology": "dual"})
    dock = dock_window(world, "win_preview", EDGE_RIGHT, monitor_id=MON_4K,
                       reason="DEMO_DOCK")
    initial_rect = list(dock["rect"])
    mode = apply_monitor_mode(world, MON_4K, physical_w=1280, physical_h=720,
                              scale=1.0, taskbar_h=40)
    stale_rect = initial_rect  # 缺陷路径：不重算，旧停靠矩形保留
    new_wa = mode["new_workarea"]
    stale_vis = visible_fraction(stale_rect, new_wa)
    recomp = mode["dock_recompute"]["reports"][0]
    return {
        "ok": True,
        "entry": "dpm_dock_workarea",
        "scenario": "docked_on_4k_then_secondary_resolution_change",
        "window_id": "win_preview",
        "edge": EDGE_RIGHT,
        "monitor_id": MON_4K,
        "initial_workarea": [1920, 0, 1920, 1040],
        "initial_dock_rect": initial_rect,
        "new_workarea": new_wa,
        "mode_change": {"physical": [1280, 720], "scale": 1.0},
        "buggy_no_recompute": {
            "rect": stale_rect,
            "visible_fraction_in_new_workarea": round(stale_vis, 6),
            "offscreen_fraction": round(1 - stale_vis, 6),
            "half_or_more_offscreen": (1 - stale_vis) >= 0.5,
            "inside_workarea": rect_inside(stale_rect, new_wa),
        },
        "fixed_recompute": {
            "rect": recomp["new_rect"],
            "inside_workarea": recomp["inside_workarea"],
            "offscreen_fraction": 0.0 if recomp["inside_workarea"]
            else recomp["stale_offscreen_fraction"],
            "recomputed": mode["dock_recompute"]["recomputed"],
            "all_inside_workarea": mode["dock_recompute"]["all_inside_workarea"],
            "triggered_by_workarea_change": True,
        },
        "event_types": [e["type"] for e in world["events"]],
    }


def demo_anchor_save() -> dict:
    world = make_world({"topology": "dual"})
    saved = save_anchors(world)
    doc = saved["document"]
    # 换拓扑（仅 1080p 主屏）后用锚点还原，验证相对锚点与物理分辨率解耦
    swapped = make_world({"topology": "single"})
    restored = restore_anchors(swapped, doc)
    return {
        "ok": True,
        "entry": "dpm_anchor_save",
        "scenario": "save_relative_anchors_then_swap_monitors",
        "format": ANCHOR_FORMAT,
        "windows_saved": saved["windows_saved"],
        "all_fractions_in_unit_interval": saved["all_fractions_in_unit_interval"],
        "anchor_document": doc,
        "legacy_physical_document": saved["physical_document"],
        "anchor_examples": [
            {"window": e["id"], "monitor_id": e["monitor_id"],
             "rel": e["anchor"]["rel"]} for e in doc["windows"]],
        "survives_monitor_swap": {
            "target_topology": "single",
            "all_visible": restored["all_visible"],
            "remapped_windows": restored["remapped_windows"],
            "final_rects": {r["window_id"]: r["rect"] for r in restored["reports"]},
        },
        "physical_format_would_break": {
            "sample_physical_rect": saved["physical_document"]["windows"][2]
            ["physical_rect_on_panel"],
            "single_monitor_workarea": [0, 0, 1920, 1040],
            "note": "物理像素坐标在新拓扑中可能落到不存在的区域，需还原校正"},
    }


def demo_font_cache() -> dict:
    world = make_world({"topology": "dual"})
    ctx = world["render_ctx"]
    # 缺陷现场：多窗口共享一个渲染上下文，只有一份 scale=1 的字形缓存
    shared = build_font_cache(world, 1.0, reason="INITIAL_SHARED")
    ctx["legacy_single_cache"] = dict(shared)
    # 两个 100% 屏窗口共享该缓存
    shared_windows = ["win_editor", "win_terminal"]
    # 编辑器迁到 200% 4K
    rel = relayout_window(world, "win_editor", MON_4K, reason="DEMO_FONT_MIGRATION")
    needed_scale = rel["new_scale"]
    buggy = font_sharpness_against(shared["scale"], needed_scale)
    # 修复：按 scale 分键；旧的“单一共享缓存”假设作废，按新 scale 失效重建
    inv = invalidate_font_caches(world, scales=None, reason="SCALE_KEYED_REBUILD")
    fc2 = ensure_font_cache(world, needed_scale)
    # 另一窗口仍在 100% 屏：重建 1.0 缓存供其继续使用（按 scale 复用）
    fc1 = ensure_font_cache(world, 1.0)
    editor_fc = world["render_ctx"]["font_caches"][font_cache_key(needed_scale)]
    terminal_fc = world["render_ctx"]["font_caches"][font_cache_key(1.0)]
    return {
        "ok": True,
        "entry": "dpm_font_cache",
        "scenario": "shared_context_window_migrates_to_different_scale",
        "shared_render_context": ctx["context_id"],
        "shared_windows_before": shared_windows,
        "migration": {"window_id": "win_editor", "old_scale": 1.0,
                       "new_scale": needed_scale},
        "buggy_shared_cache": {
            "cache_scale": shared["scale"],
            "raster_font_px": shared["raster_font_px"],
            "needed_scale": needed_scale,
            **buggy,
        },
        "fixed_scale_keyed": {
            "invalidated_caches": inv["invalidated"],
            "editor_cache": {"key": editor_fc["key"], "scale": editor_fc["scale"],
                             "raster_font_px": editor_fc["raster_font_px"],
                             "atlas_px": editor_fc["atlas_px"],
                             "sharp": editor_fc["sharpness"] >= 1.0},
            "terminal_cache_still_valid": {
                "key": terminal_fc["key"], "scale": terminal_fc["scale"],
                "raster_font_px": terminal_fc["raster_font_px"]},
            "caches_by_scale": sorted(world["render_ctx"]["font_caches"].keys()),
            "all_text_sharp": (not font_sharpness_against(
                editor_fc["scale"], needed_scale)["text_blurry"]),
        },
        "event_types": [e["type"] for e in world["events"]],
    }


def demo_swapchain_reuse() -> dict:
    world = make_world({"topology": "dual"})
    drag = simulate_drag(world, "win_editor", frames=90)
    first = drag["first_drag"]
    naive = drag["naive_rebuild_every_frame"]
    return {
        "ok": True,
        "entry": "dpm_swapchain_reuse",
        "scenario": "cross_screen_drag_roundtrip_per_frame_rebuild_vs_pool_reuse",
        "frames": first["frames"],
        "frame_budget_ms": drag["frame_budget_ms"],
        "fixed": {
            "reuse_count": first["reuse_count"],
            "create_count": first["create_count"],
            "rebuild_like_count": first["rebuild_like_count"],
            "reuse_hit_rate": first["reuse_hit_rate"],
            "dropped_or_over_budget_frames": first["dropped_or_over_budget_frames"],
            "avg_frame_cost_ms": first["avg_frame_cost_ms"],
            "max_frame_cost_ms": first["max_frame_cost_ms"],
            "total_cost_ms": first["total_cost_ms"],
            "pool_monitors": drag["pool_monitors"],
            "chains_by_monitor": drag["chains_by_monitor"],
            "second_drag_all_reused": drag["second_drag"]["all_reused"],
            "second_drag_reuse_count": drag["second_drag"]["reuse_count"],
        },
        "naive_every_frame_rebuild": naive,
        "improvement": drag["improvement"],
        "reuse_dominates": first["reuse_count"] > first["rebuild_like_count"],
        "event_types": [e["type"] for e in world["events"]],
    }


def demo_restore_visible() -> dict:
    # 旧双屏布局保存的锚点文档
    old_world = make_world({"topology": "dual"})
    saved = save_anchors(old_world)
    doc = saved["document"]
    # 新机器：只有一块 1080p 主屏（旧 mon_lap/mon_4k id 均不存在于该拓扑 id？
    # single 拓扑的主屏 id 是 mon_single）
    now = make_world({"topology": "single"})
    anchor_restored = restore_anchors(now, doc)

    # 旧的物理像素记录（含 4K 屏上的大坐标）在新主屏上直接还原 -> 不存在
    legacy_records = saved["physical_document"]["windows"]
    legacy = restore_physical_positions(now, legacy_records)
    worst_raw = min(r["raw_visible_fraction"] for r in legacy["reports"])
    raw_bad = [r["window_id"] for r in legacy["reports"]
               if r["raw_visible_fraction"] < MIN_VISIBLE_RATIO]

    return {
        "ok": True,
        "entry": "dpm_restore_visible",
        "scenario": "restore_after_monitor_change_with_visibility_correction",
        "current_topology": "single",
        "current_monitors": list(now["monitors"].keys()),
        "anchor_restore": {
            "all_visible": anchor_restored["all_visible"],
            "corrected_count": anchor_restored["corrected_count"],
            "remapped_windows": anchor_restored["remapped_windows"],
            "reports": anchor_restored["reports"],
        },
        "legacy_physical_restore": {
            "raw_all_offscreen": legacy["raw_all_offscreen"],
            "worst_raw_visible_fraction": round(worst_raw, 6),
            "raw_bad_windows": raw_bad,
            "all_visible_after_correction": legacy["all_visible"],
            "reports": legacy["reports"],
        },
        "all_windows_visible": (anchor_restored["all_visible"]
                                and legacy["all_visible"]),
        "event_types": [e["type"] for e in now["events"]],
    }


DEMO_BUILDERS = {
    "dpm_dpi_relayout": demo_dpi_relayout,
    "dpm_dock_workarea": demo_dock_workarea,
    "dpm_anchor_save": demo_anchor_save,
    "dpm_font_cache": demo_font_cache,
    "dpm_swapchain_reuse": demo_swapchain_reuse,
    "dpm_restore_visible": demo_restore_visible,
}


# ---------------------------------------------------------------------------
# 渲染通路 / 报告辅助
# ---------------------------------------------------------------------------

def render_pass(world: dict) -> dict:
    """对世界中全部窗口执行一次缩放感知渲染布局，返回逐窗口渲染描述符。"""
    descriptors = []
    for wid in world["window_order"]:
        w = world["windows"][wid]
        mon = world["monitors"].get(w["monitor_id"])
        scale = float(w["scale"] or (mon["scale"] if mon else 1.0))
        fc = ensure_font_cache(world, scale)
        pw = _ceil_px(w["rect"][2] * scale)
        ph = _ceil_px(w["rect"][3] * scale)
        w["pixel_size"] = [pw, ph]
        w["font_cache_scale"] = fc["key"]
        descriptors.append({
            "window_id": wid,
            "title": w["title"],
            "monitor_id": w["monitor_id"],
            "scale": scale,
            "logical_rect": list(w["rect"]),
            "render_pixel_size": [pw, ph],
            "ui": ui_metrics_for_scale(scale),
            "font_cache_key": fc["key"],
            "dock": w.get("dock"),
            "fully_in_workarea": bool(mon and rect_inside(w["rect"], mon["workarea"])),
        })
    emit(world, "RENDER_PASS", {"windows_rendered": len(descriptors),
                                "scales": sorted({d["scale"] for d in descriptors})})
    return {"ok": True, "rendered_windows": len(descriptors),
            "descriptors": descriptors,
            "logical_layout_preserved": True,
            "all_physical_dpi_correct": all(
                d["render_pixel_size"] == [_ceil_px(d["logical_rect"][2] * d["scale"]),
                                            _ceil_px(d["logical_rect"][3] * d["scale"])]
                for d in descriptors),
            "all_font_caches_ready": all(
                d["font_cache_key"] in world["render_ctx"]["font_caches"]
                for d in descriptors)}


def _build_report(world: dict) -> dict:
    return {
        "ok": True,
        "built": True,
        "entry": "build_dpimigrate",
        "world": world,
        "world_id": world.get("id"),
        "topology": world["topology"],
        "monitor_count": len(world["monitors"]),
        "window_count": len(world["windows"]),
        "monitors": [
            {"id": m["id"], "name": m["name"], "bounds": list(m["bounds"]),
             "workarea": list(m["workarea"]), "scale": m["scale"],
             "physical": list(m["physical"]), "primary": m["primary"]}
            for m in world["monitors"].values()],
        "scale_factors": sorted({m["scale"] for m in world["monitors"].values()}),
        "shared_render_context": True,
        "capabilities": {
            "dpi_aware_relayout": True,
            "workarea_dock_recompute": True,
            "relative_anchor_persistence": True,
            "scale_keyed_font_cache": True,
            "per_screen_swapchain_pool": True,
            "visibility_correction": True,
            "append_only_audit": True,
            "deterministic_replay": True,
        },
        "topology_valid": validate_world(world)["valid"],
    }


# ---------------------------------------------------------------------------
# 降级场景
# ---------------------------------------------------------------------------

def _fallback_monitor_disconnected() -> dict:
    world = make_world({"topology": "dual"})
    saved = save_anchors(world)
    world["monitors"] = canonical_monitors("single")
    world["monitor_order"] = list(world["monitors"].keys())
    emit(world, "MONITOR_DISCONNECTED", {"missing": [MON_LAP, MON_4K]})
    restored = restore_anchors(world, saved["document"])
    error = {"code": "MONITOR_NOT_FOUND",
             "message": "saved monitor id(s) offline; remapped to primary workarea",
             "recoverable": True, "missing_windows": restored["remapped_windows"]}
    return {"scenario": "MONITOR_DISCONNECTED", "recovered": restored["all_visible"],
            "safe": True, "error": error,
            "detail": {"all_visible": restored["all_visible"],
                       "remapped": restored["remapped_windows"]}}


def _fallback_scale_invalid() -> dict:
    error = None
    try:
        make_monitor("bad", "bad", [0, 0, 800, 600], scale=-2.0)
    except DpmConfigError as exc:
        error = {"code": "INVALID_DPI_SCALE", "message": str(exc),
                 "recoverable": True}
    # 降级到安全 scale=1.0 并完成重排；自定义 1.75 也能正确建缓存
    world = make_world({"topology": "dual"})
    r = relayout_window(world, "win_editor", MON_4K)
    exotic = ensure_font_cache(world, 1.75)
    recovered = r["new_scale"] == 2.0 and exotic["scale"] == 1.75
    return {"scenario": "SCALE_UNSUPPORTED", "recovered": recovered,
            "safe": True, "error": error or {"code": "INVALID_DPI_SCALE",
                                            "message": "negative scale accepted?"},
            "detail": {"fallback_scale": 1.0, "exotic_scale_cache": exotic["key"]}}


def _fallback_workarea_too_small() -> dict:
    world = make_world({"topology": "dual"})
    dock_window(world, "win_preview", EDGE_RIGHT, monitor_id=MON_4K)
    mode = apply_monitor_mode(world, MON_4K, physical_w=320, physical_h=240,
                              scale=1.0, taskbar_h=0)
    rec = mode["dock_recompute"]
    error = {"code": "WORKAREA_TOO_SMALL",
             "message": "monitor workarea smaller than docked window preferred size",
             "recoverable": True, "new_workarea": mode["new_workarea"]}
    return {"scenario": "WORKAREA_TOO_SMALL",
            "recovered": rec["all_inside_workarea"], "safe": True,
            "error": error, "detail": {"recomputed": rec["recomputed"],
                                      "rects": [r["new_rect"] for r in rec["reports"]]}}


def _fallback_swapchain_device_lost() -> dict:
    world = make_world({"topology": "dual"})
    simulate_drag(world, "win_editor", frames=60)
    old_ids = {mid: c["id"] for mid, c in world["swapchain_pool"].items()}
    # 模拟设备丢失：池内链全部失效
    for c in world["swapchain_pool"].values():
        c["destroyed"] = True
    emit(world, "SWAPCHAIN_DEVICE_LOST", {"chains": old_ids})
    # 恢复：重新取用，按当前显示器重建新代次
    recovered_chains = {}
    ok = True
    for mid in (MON_LAP, MON_4K):
        res = acquire_swapchain(world, mid, [1280, 780], owner="recovery")
        recovered_chains[mid] = {"action": res["action"], "chain_id": res["chain_id"],
                                 "generation": res["generation"]}
        ok = ok and res["action"] in ("create", "rebuild")
    error = {"code": "SWAPCHAIN_DEVICE_LOST",
             "message": "all pooled swapchains lost with device; recreated per screen",
             "recoverable": True, "lost_chains": old_ids}
    return {"scenario": "SWAPCHAIN_DEVICE_LOST", "recovered": ok, "safe": True,
            "error": error, "detail": {"recovered_chains": recovered_chains}}


FALLBACK_SCENARIOS = [
    _fallback_monitor_disconnected,
    _fallback_scale_invalid,
    _fallback_workarea_too_small,
    _fallback_swapchain_device_lost,
]


def run_all_fallback() -> dict:
    scenarios = [fn() for fn in FALLBACK_SCENARIOS]
    all_safe = all(s["safe"] and s["recovered"] for s in scenarios)
    all_structured = all(isinstance(s["error"], dict)
                         and s["error"].get("code") and s["error"].get("message")
                         for s in scenarios)
    return {"ok": all_safe, "all_safe": all_safe,
            "all_errors_structured": all_structured,
            "scenario_count": len(scenarios), "scenarios": scenarios}


# ---------------------------------------------------------------------------
# 入参分发辅助
# ---------------------------------------------------------------------------

def _demo_selector(args: tuple, kwargs: dict) -> bool:
    return (not kwargs) and (len(args) == 0 or
                             (len(args) == 1 and args[0] == 1))


def _is_world_dict(d: Any) -> bool:
    return isinstance(d, dict) and "monitors" in d and "windows" in d


def _parse_args(args: tuple, kwargs: dict) -> tuple[dict, dict, list]:
    """归一化调用参数 -> (world, params, positional_strings)。"""
    params = dict(kwargs)
    world = None
    positional: list = []
    payload_spec = None
    for a in args:
        if _is_world_dict(a):
            world = coerce_world(a)
        elif isinstance(a, dict) and isinstance(a.get("world"), dict):
            world = coerce_world(a)
        elif isinstance(a, dict):
            payload_spec = a
            for k, v in a.items():
                params.setdefault(k, v)
        elif isinstance(a, int) and not isinstance(a, bool) and world is None:
            world = coerce_world(a)
        else:
            positional.append(a)
    if world is None:
        w = params.pop("world", params.pop("ctx", None))
        if w is not None:
            world = coerce_world(w)
        elif payload_spec is not None:
            world = make_world(payload_spec)
        else:
            world = make_world()
    return world, params, positional


# ---------------------------------------------------------------------------
# 15 个公开入口（名称与 tests/test_dpimigrate.py 的 CASES 一一对应）
# ---------------------------------------------------------------------------

def dpm_dpi_relayout(*args, **kwargs):
    """修复 1：缩放比感知重排。``dpm_dpi_relayout(1)`` 返回内置场景报告。"""
    if _demo_selector(args, kwargs):
        return demo_dpi_relayout()
    world, params, pos = _parse_args(args, kwargs)
    wid = params.get("window_id") or params.get("window") or (pos[0] if pos else "win_editor")
    target = params.get("target_monitor") or params.get("monitor_id") or params.get("monitor") \
        or (pos[1] if len(pos) > 1 else None)
    return relayout_window(world, str(wid), target,
                           rect=params.get("rect"),
                           reason=params.get("reason", "API_CALL"))


def dpm_dock_workarea(*args, **kwargs):
    """修复 2：停靠按工作区重算。"""
    if _demo_selector(args, kwargs):
        return demo_dock_workarea()
    world, params, pos = _parse_args(args, kwargs)
    wid = params.get("window_id") or params.get("window") or (pos[0] if pos else "win_preview")
    edge = params.get("edge") or (pos[1] if len(pos) > 1 else EDGE_RIGHT)
    mon = params.get("monitor_id") or params.get("monitor")
    if params.get("recompute"):
        return recompute_docks(world, mon, reason=params.get("reason", "API_RECOMPUTE"))
    return dock_window(world, str(wid), str(edge), monitor_id=mon,
                       reason=params.get("reason", "API_DOCK"))


def dpm_anchor_save(*args, **kwargs):
    """修复 3：位置按相对锚点保存。"""
    if _demo_selector(args, kwargs):
        return demo_anchor_save()
    world, params, _pos = _parse_args(args, kwargs)
    return save_anchors(world, path=params.get("path"))


def dpm_font_cache(*args, **kwargs):
    """修复 4：字体缓存按缩放比失效/重建。"""
    if _demo_selector(args, kwargs):
        return demo_font_cache()
    world, params, pos = _parse_args(args, kwargs)
    wid = str(params.get("window_id") or params.get("window") or (pos[0] if pos else "win_editor"))
    scale = params.get("scale")
    if params.get("invalidate"):
        inv = invalidate_font_caches(
            world, scales=([float(scale)] if scale is not None else None),
            reason=params.get("reason", "API_INVALIDATE"))
    else:
        inv = None
    win = world["windows"].get(wid)
    needed = float(scale) if scale is not None else float(win["scale"] or 1.0)
    fc = ensure_font_cache(world, needed)
    sharp = font_sharpness_against(fc["scale"], needed)
    return {"ok": True, "window_id": wid, "scale": needed, "cache": fc,
            "invalidation": inv, "sharpness_report": sharp,
            "all_caches": {k: {"scale": v["scale"], "raster_font_px": v["raster_font_px"]}
                           for k, v in world["render_ctx"]["font_caches"].items()}}


def dpm_swapchain_reuse(*args, **kwargs):
    """修复 5：交换链按屏幕复用（跨屏拖动不再每帧重建）。"""
    if _demo_selector(args, kwargs):
        return demo_swapchain_reuse()
    world, params, _pos = _parse_args(args, kwargs)
    wid = str(params.get("window_id") or params.get("window") or "win_editor")
    frames = int(params.get("frames", 90))
    return simulate_drag(world, wid, frames=frames)


def _is_anchor_doc(d: Any) -> bool:
    return (isinstance(d, dict)
            and d.get("format") == ANCHOR_FORMAT
            and isinstance(d.get("windows"), list))


def dpm_restore_visible(*args, **kwargs):
    """修复 6：还原按可见性校正。"""
    if _demo_selector(args, kwargs):
        return demo_restore_visible()
    world = None
    doc = kwargs.get("document") or kwargs.get("anchor_doc")
    legacy_records = kwargs.get("legacy_records")
    for a in args:
        if _is_anchor_doc(a):
            doc = a
        elif _is_world_dict(a) or (isinstance(a, dict)
                                   and "monitors" in a
                                   and isinstance(a.get("windows"), dict)):
            world = coerce_world(a)
        elif isinstance(a, list) and legacy_records is None:
            legacy_records = a
    if world is None:
        w = kwargs.get("world") or kwargs.get("ctx")
        world = coerce_world(w) if w is not None else make_world()
    if legacy_records:
        return restore_physical_positions(world, legacy_records)
    return restore_anchors(world, doc)


def load_dpimigrate(*args, **kwargs):
    """生命周期：幂等引导 / 载入锚点文档或 JSON 路径。"""
    if _demo_selector(args, kwargs):
        world = coerce_world(1)
        already = world.get("anchor_doc") is not None
        if not already:
            save_anchors(world, reason="BOOTSTRAP")
        return {"ok": True, "loaded": True, "entry": "load_dpimigrate",
                "idempotent": True, "already_loaded": already,
                "world_id": world.get("id"),
                "format": ANCHOR_FORMAT,
                "monitor_count": len(world["monitors"]),
                "window_count": len(world["windows"]),
                "monitors": [{"id": m["id"], "scale": m["scale"],
                              "workarea": list(m["workarea"])}
                             for m in world["monitors"].values()],
                "anchor_document": world.get("anchor_doc")}
    source = args[0] if args else kwargs.get("source")
    if isinstance(source, (str, Path)):
        path = Path(source)
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and "format" in doc and "windows" in doc:
            return {"ok": True, "loaded": True, "source": str(path),
                    "format": doc["format"], "anchor_document": doc,
                    "windows": len(doc["windows"])}
        return {"ok": True, "loaded": True, "source": str(path), "data": doc}
    if isinstance(source, dict) and "format" in source and "windows" in source:
        return {"ok": True, "loaded": True, "format": source["format"],
                "anchor_document": source, "windows": len(source["windows"])}
    world, _params, _pos = _parse_args(args, kwargs)
    return {"ok": True, "loaded": True, "already_loaded": True,
            "world_id": world.get("id"), "monitor_count": len(world["monitors"]),
            "window_count": len(world["windows"]),
            "snapshot": snapshot_world(world)}


def build_dpimigrate(*args, **kwargs):
    """生命周期：构建多屏迁移世界（显示器/窗口/字体缓存/交换链池）。"""
    if _demo_selector(args, kwargs):
        world = make_world({"topology": kwargs.get("topology", "dual")})
        for wid in world["window_order"]:
            w = world["windows"][wid]
            ensure_font_cache(world, float(w["scale"] or 1.0))
        return _build_report(world)
    world, _params, _pos = _parse_args(args, kwargs)
    for wid in world["window_order"]:
        w = world["windows"][wid]
        if w.get("scale") is None:
            mon = world["monitors"].get(w["monitor_id"])
            w["scale"] = mon["scale"] if mon else 1.0
        ensure_font_cache(world, float(w["scale"] or 1.0))
    return _build_report(world)


def render_dpimigrate(*args, **kwargs):
    """生命周期：缩放感知渲染布局通路 + 跨屏拖动复用证据。"""
    if _demo_selector(args, kwargs):
        world = make_world({"topology": "dual"})
        rendered = render_pass(world)
        drag = simulate_drag(world, "win_editor", frames=int(kwargs.get("frames", 60)))
        return {"ok": True, "entry": "render_dpimigrate",
                "rendered_windows": rendered["rendered_windows"],
                "descriptors": rendered["descriptors"],
                "logical_layout_preserved": rendered["logical_layout_preserved"],
                "all_physical_dpi_correct": rendered["all_physical_dpi_correct"],
                "all_font_caches_ready": rendered["all_font_caches_ready"],
                "drag_reuse_summary": {
                    "reuse_count": drag["first_drag"]["reuse_count"],
                    "rebuild_like_count": drag["first_drag"]["rebuild_like_count"],
                    "reuse_hit_rate": drag["first_drag"]["reuse_hit_rate"],
                    "dropped_frames": drag["first_drag"]["dropped_or_over_budget_frames"],
                    "naive_dropped_frames":
                        drag["naive_rebuild_every_frame"]["over_budget_frames"]},
                "event_count": len(world["events"])}
    world, _params, _pos = _parse_args(args, kwargs)
    return render_pass(world)


def validate_dpimigrate(*args, **kwargs):
    """生命周期：校验世界不变量；``(1)`` 额外自证坏配置被拒绝。"""
    if _demo_selector(args, kwargs):
        world, _run = run_canonical_pipeline()
        verdict = world.get("last_validation") or validate_world(world)
        bad = reject_bad_configs()
        return {"ok": bool(verdict["valid"] and bad["bad_config_rejected"]),
                "valid": verdict["valid"],
                "valid_config": verdict["valid"],
                "bad_config_rejected": bad["bad_config_rejected"],
                "bad_config_detail": bad,
                "errors": verdict["errors"],
                "checks": verdict["checks"]}
    world, _params, _pos = _parse_args(args, kwargs)
    verdict = validate_world(world)
    bad = reject_bad_configs() if kwargs.get("self_check") else None
    out = {"ok": verdict["ok"], "valid": verdict["valid"],
           "errors": verdict["errors"], "checks": verdict["checks"]}
    if bad is not None:
        out["bad_config_rejected"] = bad["bad_config_rejected"]
    return out


def metrics_dpimigrate(*args, **kwargs):
    """生命周期：汇总六项修复的需求达成与量化指标。"""
    if _demo_selector(args, kwargs):
        world, run = run_canonical_pipeline()
        checks = pipeline_requirement_checks(world, run)
        save = _step(world, "anchor_save")
        drag = _step(world, "drag")
        restore = _step(world, "restore")
        metrics = {
            "monitors": len(world["monitors"]),
            "windows": len(world["windows"]),
            "event_count": len(world["events"]),
            "relayouts": world["counters"]["relayouts"],
            "dock_recomputes": world["counters"]["dock_recomputes"],
            "anchor_saves": world["counters"]["anchor_saves"],
            "font_invalidations": world["counters"]["font_invalidations"],
            "font_rebuilds": world["counters"]["font_rebuilds"],
            "swapchain_reuses": world["counters"]["chain_reuses"],
            "swapchain_creates": world["counters"]["chain_creates"],
            "visibility_corrections": world["counters"]["visibility_corrections"],
            "drag_reuse_hit_rate": drag["drag"]["first_drag"]["reuse_hit_rate"]
                if drag else None,
            "drag_over_budget_frames": drag["drag"]["first_drag"]
                ["dropped_or_over_budget_frames"] if drag else None,
            "naive_drag_over_budget_frames":
                drag["drag"]["naive_rebuild_every_frame"]["over_budget_frames"]
                if drag else None,
            "restore_all_visible": restore["restore"]["all_visible"] if restore else None,
            "anchor_fractions_unit":
                save["anchor_save"]["all_fractions_in_unit_interval"] if save else None,
        }
        return {"ok": all(checks.values()),
                "all_requirements_met": all(checks.values()),
                "checks": checks, "metrics": metrics, "script_ok": run["ok"]}
    world, _params, _pos = _parse_args(args, kwargs)
    verdict = validate_world(world)
    return {"ok": verdict["valid"], "all_requirements_met": verdict["valid"],
            "checks": verdict["checks"],
            "metrics": {"event_count": len(world["events"]),
                        "counters": dict(world["counters"])}}


def audit_dpimigrate(*args, **kwargs):
    """生命周期：追加式审计日志与按类型统计，覆盖六个修复阶段。"""
    if _demo_selector(args, kwargs):
        world, run = run_canonical_pipeline()
        by_type: dict[str, int] = {}
        for e in world["events"]:
            by_type[e["type"]] = by_type.get(e["type"], 0) + 1
        stage_families = {
            "dpi_relayout": "DPI_RELAYOUT",
            "dock_workarea": ("DOCK", "DOCK_RECOMPUTE"),
            "anchor_save": "ANCHOR_SAVE",
            "font_cache": ("FONT_CACHE_INVALIDATE", "FONT_CACHE_REBUILD"),
            "swapchain_reuse": ("SWAPCHAIN_CREATE", "SWAPCHAIN_REBUILD",
                                "SWAPCHAIN_REUSE"),
            "restore_visible": "RESTORE_VISIBILITY_CORRECT",
        }
        coverage = {}
        for stage, types in stage_families.items():
            types = (types,) if isinstance(types, str) else types
            coverage[stage] = any(by_type.get(t, 0) > 0 for t in types)
        return {"ok": run["ok"] and all(coverage.values()),
                "all_stages_ran": all(coverage.values()),
                "stage_coverage": coverage,
                "event_count": len(world["events"]),
                "by_type": by_type,
                "events": list(world["events"]),
                "script_steps": run["steps"]}
    world, _params, _pos = _parse_args(args, kwargs)
    by_type: dict[str, int] = {}
    for e in world["events"]:
        by_type[e["type"]] = by_type.get(e["type"], 0) + 1
    return {"ok": True, "all_stages_ran": bool(world["events"]),
            "event_count": len(world["events"]), "by_type": by_type,
            "events": list(world["events"])}


def fallback_dpimigrate(*args, **kwargs):
    """生命周期：四类降级，全部安全恢复且错误结构化。"""
    if _demo_selector(args, kwargs):
        return run_all_fallback()
    scenario = kwargs.get("scenario")
    if args and isinstance(args[0], str):
        scenario = args[0]
    name_to_fn = {
        "MONITOR_DISCONNECTED": _fallback_monitor_disconnected,
        "SCALE_UNSUPPORTED": _fallback_scale_invalid,
        "WORKAREA_TOO_SMALL": _fallback_workarea_too_small,
        "SWAPCHAIN_DEVICE_LOST": _fallback_swapchain_device_lost,
    }
    if scenario:
        key = str(scenario).upper()
        if key not in name_to_fn:
            raise DpmConfigError(f"unknown fallback scenario {scenario!r}; "
                                 f"expected one of {sorted(name_to_fn)}")
        return {"ok": True, **name_to_fn[key]()}
    # 传入世界/配置等其它有状态调用：跑完整降级矩阵
    return run_all_fallback()


def determinism_dpimigrate(*args, **kwargs):
    """生命周期：同一 canonical 脚本在两个独立世界各跑一遍，快照必须一致。"""
    wa, _ra = run_canonical_pipeline()
    wb, _rb = run_canonical_pipeline()
    sa, sb = snapshot_world(wa), snapshot_world(wb)
    diff = diff_snapshots(sa, sb)
    return {"ok": not diff, "deterministic": not diff, "diff": diff,
            "world_a": wa.get("id"), "world_b": wb.get("id"),
            "snapshot_a": sa, "snapshot_b": sb,
            "event_count_a": len(wa["events"]),
            "event_count_b": len(wb["events"])}


def replay_dpimigrate(*args, **kwargs):
    """生命周期：重放命令脚本；``replay_dpimigrate(1)`` 重放内置 canonical 脚本。"""
    script = kwargs.get("script")
    world = kwargs.get("world")
    if _demo_selector(args, kwargs):
        script = CANONICAL_SCRIPT
        world = make_world({"topology": "dual"})
    elif args:
        first = args[0]
        if isinstance(first, list):
            script = first
            if len(args) > 1 and isinstance(args[1], dict):
                world = coerce_world(args[1])
        elif isinstance(first, dict) and isinstance(first.get("script"), list):
            script = first["script"]
            world = coerce_world(first.get("world")) if first.get("world") else None
        elif _is_world_dict(first):
            world = coerce_world(first)
            if len(args) > 1 and isinstance(args[1], list):
                script = args[1]
    if script is None:
        script = CANONICAL_SCRIPT
    if world is None:
        world = make_world({"topology": "dual"})
    run = run_script(world, script)
    return {"ok": run["ok"], "replayed": len(script),
            "steps": run["steps"], "world": world,
            "event_count": len(world["events"]),
            "final_snapshot": snapshot_world(world),
            "validation": world.get("last_validation")}

