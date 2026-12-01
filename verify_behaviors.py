"""六项修复的行为自检（不依赖仓库契约测试，逐条断言业务行为）。

运行：
    python3 verify_behaviors.py
    python3 -I verify_behaviors.py   # 隔离模式也可（脚本自行把仓库根加入 sys.path）

覆盖：
  0. 15 个入口 f(1) 均返回非 None 的 dict 且 ok
  1. 窗口按缩放比感知重排（100% 笔记本 -> 200% 4K，物理尺寸/字号翻倍）
  2. 停靠按工作区重算（720p 模式变化后旧矩形 78% 在屏外 -> 重算后完全在内）
  3. 位置按相对锚点保存（分数锚点与物理分辨率解耦，换拓扑可还原）
  4. 字体缓存按缩放比失效（旧 1x 缓存发虚 blur=0.5 -> 按 scale 分键重建后锐利）
  5. 交换链按屏幕复用（90 帧拖动仅 2 次建链、88 次复用；第二次拖动零新建；
     朴素每帧重建 90 次、90 帧超预算）
  6. 还原按可见性校正（锚点跨拓扑重映射全可见；旧物理大坐标被校正回工作区）
  7. 九个生命周期入口（load/build/render/validate/metrics/audit/
     fallback/determinism/replay）
  8. 有状态 API、JSON 落盘往返、自定义脚本重放与坏参数拒绝
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

# 兼容 ``python3 -I``：隔离模式不会把脚本目录加入 sys.path。
sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop.dpimigrate as mod  # noqa: E402

failures: list[str] = []
checks_run = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global checks_run
    checks_run += 1
    status = "PASS" if cond else "FAIL"
    if not cond:
        failures.append(f"{name} {detail}")
    print(f"[{status}] {name}" + (f" -- {detail}" if detail and not cond else ""))


def approx(a, b, tol=1e-6):
    return abs(a - b) <= tol


# ---------------------------------------------------------------------------
# 0. 统一契约：15 个入口 f(1)
# ---------------------------------------------------------------------------
ENTRIES = [
    "dpm_dpi_relayout", "dpm_dock_workarea", "dpm_anchor_save",
    "dpm_font_cache", "dpm_swapchain_reuse", "dpm_restore_visible",
    "load_dpimigrate", "build_dpimigrate", "render_dpimigrate",
    "validate_dpimigrate", "metrics_dpimigrate", "audit_dpimigrate",
    "fallback_dpimigrate", "determinism_dpimigrate", "replay_dpimigrate",
]
reports = {}
for name in ENTRIES:
    r = getattr(mod, name)(1)
    reports[name] = r
    check(f"entry {name}(1) dict", isinstance(r, dict), f"got {type(r)!r}")
    check(f"entry {name}(1) ok", isinstance(r, dict) and r.get("ok", True),
          str(r.get("error", ""))[:200])

# ---------------------------------------------------------------------------
# 1. 修复一：缩放比感知重排
# ---------------------------------------------------------------------------
dpi = reports["dpm_dpi_relayout"]
check("dpi old/new scale", dpi["old_scale"] == 1.0 and dpi["new_scale"] == 2.0)
check("dpi logical rect mapped across monitor origin",
      dpi["logical_rect"] == [2040, 80, 1280, 780], str(dpi["logical_rect"]))
check("dpi physical pixel size = logical * 2",
      dpi["render_pixel_size"] == [2560, 1560], str(dpi["render_pixel_size"]))
check("dpi font/icon/spacing scaled",
      dpi["ui"]["font_px"] == 28 and dpi["ui"]["icon_px"] == 48
      and dpi["ui"]["spacing_px"] == 16, str(dpi["ui"]))
bug = dpi["buggy_stale_100pct"]
check("dpi buggy path keeps 100% pixels/fonts",
      bug["scale"] == 1.0 and bug["render_pixel_size"] == [1280, 780]
      and bug["font_px"] == 14 and bug["content_half_size"] is True)
check("dpi correct/buggy ratio exactly 2.0",
      dpi["regression"]["pixel_ratio_correct_vs_buggy"] == [2.0, 2.0]
      and dpi["regression"]["font_ratio"] == 2.0)
check("dpi fixed flags", dpi["fixed"]["content_not_shrunk"] is True
      and dpi["fixed"]["scale_applied"] == 2.0)

w = mod.make_world()
r = mod.relayout_window(w, "win_editor", mod.MON_4K, reason="test")
check("dpi stateful cross-origin mapping", r["logical_rect"] == [2040, 80, 1280, 780])
check("dpi emits DPI_RELAYOUT", any(e["type"] == "DPI_RELAYOUT" for e in w["events"]))
# 同屏 scale 变化（4K 从 200% 改 150%）
mod.apply_monitor_mode(w, mod.MON_4K, physical_w=3840, physical_h=2160, scale=1.5)
ed = w["windows"]["win_editor"]
check("dpi monitor scale change propagates to window",
      approx(ed["scale"], 1.5) and ed["pixel_size"] == [1920, 1170],
      f"scale={ed['scale']} px={ed['pixel_size']}")

# ---------------------------------------------------------------------------
# 2. 修复二：停靠按工作区重算
# ---------------------------------------------------------------------------
dock = reports["dpm_dock_workarea"]
check("dock initial right-half rect on 4k workarea",
      dock["initial_dock_rect"] == [2880, 0, 960, 1040], str(dock["initial_dock_rect"]))
check("dock new (720p@100%) workarea",
      dock["new_workarea"] == [1920, 0, 1280, 680], str(dock["new_workarea"]))
bn = dock["buggy_no_recompute"]
check("dock stale rect mostly offscreen",
      bn["inside_workarea"] is False and bn["half_or_more_offscreen"] is True
      and bn["offscreen_fraction"] > 0.7, str(bn))
fr = dock["fixed_recompute"]
check("dock recomputed rect fully inside new workarea",
      fr["rect"] == [2560, 0, 640, 680] and fr["inside_workarea"] is True
      and fr["offscreen_fraction"] == 0.0 and fr["all_inside_workarea"] is True,
      str(fr))
# 四条边的停靠几何都必须落在工作区内
ww = mod.make_world()
for edge in mod.EDGES:
    rep = mod.dock_window(ww, "win_terminal", edge, monitor_id=mod.MON_LAP)
    check(f"dock edge {edge} inside workarea", rep["inside_workarea"], str(rep["rect"]))
try:
    mod.dock_rect_for_edge([0, 0, 100, 100], "diagonal")
    check("dock bad edge rejected", False)
except mod.DpmConfigError:
    check("dock bad edge rejected", True)
# 工作区变化事件自动触发重算（接线验证）
w2 = mod.make_world()
mod.dock_window(w2, "win_preview", mod.EDGE_RIGHT, monitor_id=mod.MON_4K)
mode = mod.apply_monitor_mode(w2, mod.MON_4K, physical_w=1280, physical_h=720, scale=1.0)
check("dock mode change auto-recomputes",
      mode["dock_recompute"]["all_inside_workarea"]
      and mode["dock_recompute"]["recomputed"] == 1)
check("dock DOCK_RECOMPUTE event emitted",
      any(e["type"] == "DOCK_RECOMPUTE" for e in w2["events"]))

# ---------------------------------------------------------------------------
# 3. 修复三：相对锚点保存
# ---------------------------------------------------------------------------
anchor = reports["dpm_anchor_save"]
check("anchor format/count", anchor["format"] == mod.ANCHOR_FORMAT
      and anchor["windows_saved"] == 3)
check("anchor all fractions in unit interval",
      anchor["all_fractions_in_unit_interval"] is True)
ex = {e["window"]: e["rel"] for e in anchor["anchor_examples"]}
check("anchor preview fraction subtracts monitor origin",
      approx(ex["win_preview"][0], 100 / 1920, 1e-5)
      and approx(ex["win_preview"][2], 1500 / 1920, 1e-5), str(ex["win_preview"]))
check("anchor survives monitor swap (remap all visible)",
      anchor["survives_monitor_swap"]["all_visible"] is True
      and len(anchor["survives_monitor_swap"]["remapped_windows"]) == 3)
phys_preview = anchor["legacy_physical_document"]["windows"][2]
check("legacy physical doc records panel pixels",
      phys_preview["physical_rect_on_panel"] == [200, 160, 3000, 1560],
      str(phys_preview))
# JSON 落盘往返 + load 入口
w3 = mod.make_world()
saved = mod.save_anchors(w3)
with tempfile.TemporaryDirectory() as td:
    p = Path(td) / "layout.json"
    mod.save_anchors(w3, path=p)
    check("anchor json file written", p.exists() and json.loads(p.read_text("utf-8"))["format"]
          == mod.ANCHOR_FORMAT)
    loaded = mod.load_dpimigrate(str(p))
    check("load_dpimigrate(path) reads anchor doc",
          loaded["ok"] and loaded["windows"] == 3 and loaded["format"] == mod.ANCHOR_FORMAT)
# 同拓扑往返：还原矩形与原矩形偏差 <= 1 DIP
w4 = mod.make_world()
doc4 = mod.save_anchors(w4)["document"]
before = {wid: list(w["rect"]) for wid, w in w4["windows"].items()}
restored = mod.restore_anchors(w4, doc4)
max_drift = 0
for rep in restored["reports"]:
    b = before[rep["window_id"]]
    max_drift = max(max_drift, max(abs(a - c) for a, c in zip(b, rep["rect"])))
check("anchor round-trip drift <= 1 DIP", max_drift <= 1, f"max_drift={max_drift}")

# ---------------------------------------------------------------------------
# 4. 修复四：字体缓存按缩放比失效
# ---------------------------------------------------------------------------
fc = reports["dpm_font_cache"]
bugf = fc["buggy_shared_cache"]
check("font buggy 1x cache on 2x screen is blurry",
      bugf["text_blurry"] is True and bugf["sharp"] is False
      and approx(bugf["blur_metric"], 0.5), str(bugf))
fixf = fc["fixed_scale_keyed"]
check("font editor rebuilt at 2x (28px glyphs)",
      fixf["editor_cache"]["scale"] == 2.0
      and fixf["editor_cache"]["raster_font_px"] == 28
      and fixf["editor_cache"]["atlas_px"] == [2048, 2048]
      and fixf["editor_cache"]["sharp"] is True, str(fixf["editor_cache"]))
check("font other window keeps 1x cache",
      fixf["terminal_cache_still_valid"]["raster_font_px"] == 14)
check("font caches keyed by scale {1,2}", set(fixf["caches_by_scale"]) == {"1", "2"})
check("font all text sharp after fix", fixf["all_text_sharp"] is True)
# 显式按 scale 失效
wf = mod.make_world()
mod.ensure_font_cache(wf, 2.0)
inv = mod.invalidate_font_caches(wf, scales=[2.0], reason="test")
check("font invalidate only target scale key",
      inv["invalidated"] == 1 and "2" not in wf["render_ctx"]["font_caches"]
      and "1" not in wf["render_ctx"]["font_caches"])
check("font invalidation event emitted",
      any(e["type"] == "FONT_CACHE_INVALIDATE" for e in wf["events"]))
# 非法缩放拒绝
try:
    mod.build_font_cache(mod.make_world(), 0)
    check("font non-positive scale rejected", False)
except mod.DpmConfigError:
    check("font non-positive scale rejected", True)

# ---------------------------------------------------------------------------
# 5. 修复五：交换链按屏幕复用
# ---------------------------------------------------------------------------
sw = reports["dpm_swapchain_reuse"]
fx5 = sw["fixed"]; nv = sw["naive_every_frame_rebuild"]
check("swap drag 90 frames", sw["frames"] == 90)
check("swap fixed: 88 reuse / 2 create",
      fx5["reuse_count"] == 88 and fx5["create_count"] == 2
      and fx5["rebuild_like_count"] == 2, str({k: fx5[k] for k in ("reuse_count","create_count")}))
check("swap reuse hit rate 88/90", approx(fx5["reuse_hit_rate"], 88 / 90, 1e-6))
check("swap reuse dominates rebuilds", sw["reuse_dominates"] is True)
check("swap second drag fully reused (cross-drag pool)",
      fx5["second_drag_all_reused"] is True and fx5["second_drag_reuse_count"] == 60)
check("swap pool has one chain per screen",
      set(fx5["pool_monitors"]) == {mod.MON_LAP, mod.MON_4K}
      and fx5["chains_by_monitor"]["mon_lap"]["generation"] == 1
      and fx5["chains_by_monitor"]["mon_4k"]["generation"] == 1)
check("swap fixed over-budget frames (2 transitions) << naive 90",
      fx5["dropped_or_over_budget_frames"] == 2
      and nv["over_budget_frames"] == 90
      and fx5["dropped_or_over_budget_frames"] < nv["over_budget_frames"])
check("swap naive rebuilds every frame",
      nv["rebuild_count"] == 90 and nv["reuse_count"] == 0
      and approx(nv["avg_frame_cost_ms"], mod.REBUILD_COST_MS))
check("swap improvement stats",
      sw["improvement"]["rebuild_like_reduction"] == 88
      and sw["improvement"]["over_budget_reduction"] == 88
      and sw["improvement"]["avg_cost_reduction_pct"] > 95)
# 有状态：短拖动计数自洽
ws = mod.make_world()
drag60 = mod.simulate_drag(ws, "win_editor", frames=60)
check("swap stateful 60-frame counts",
      drag60["first_drag"]["reuse_count"] == 58
      and drag60["first_drag"]["create_count"] == 2)

# ---------------------------------------------------------------------------
# 6. 修复六：还原按可见性校正
# ---------------------------------------------------------------------------
rv = reports["dpm_restore_visible"]
ar = rv["anchor_restore"]
check("restore anchor all visible after topology swap",
      ar["all_visible"] is True and len(ar["remapped_windows"]) == 3
      and all(r["fully_visible"] for r in ar["reports"]))
lr = rv["legacy_physical_restore"]
wp = next(r for r in lr["reports"] if r["window_id"] == "win_preview")
check("restore legacy 4k physical coords were bad",
      wp["raw_visible_fraction"] < 0.5 and "win_preview" in lr["raw_bad_windows"],
      str(wp["raw_visible_fraction"]))
check("restore legacy corrected into workarea",
      wp["fully_visible"] is True and wp["final_rect"] == [0, 0, 1920, 1040]
      and lr["all_visible_after_correction"] is True, str(wp["final_rect"]))
check("restore top-level all windows visible", rv["all_windows_visible"] is True)
# 校正器对完全失效坐标的保证
c = mod.correct_visibility([9000, 9000, 1200, 900], [0, 0, 1920, 1040])
check("visibility corrector rescues off-screen rect",
      c["fully_visible"] and mod.rect_inside(c["rect"], [0, 0, 1920, 1040])
      and c["visible_fraction_after"] >= 0.999, str(c))
c2 = mod.correct_visibility([-500, -500, 3000, 2000], [0, 0, 1280, 720])
check("visibility corrector clamps oversized rect",
      mod.rect_inside(c2["rect"], [0, 0, 1280, 720]) and c2["fully_visible"], str(c2))
# 锚点引用缺失显示器 -> 重映射主显（有状态）
wr = mod.make_world({"topology": "dual"})
docr = mod.save_anchors(wr)["document"]
only = mod.make_world({"topology": "single"})
res = mod.restore_anchors(only, docr)
check("restore missing monitors remap to primary",
      res["all_visible"] and set(res["remapped_windows"]) == {"win_editor", "win_terminal", "win_preview"})

# ---------------------------------------------------------------------------
# 7. 生命周期入口
# ---------------------------------------------------------------------------
load1 = reports["load_dpimigrate"]
check("load(1) bootstrap report", load1["ok"] and load1["loaded"]
      and load1["monitor_count"] == 2 and load1["window_count"] == 3)
load2 = mod.load_dpimigrate(1)
check("load(1) idempotent on registry world", load2["ok"] and load2["already_loaded"] is True)

b = reports["build_dpimigrate"]
check("build(1) report + topology valid",
      b["ok"] and b["built"] and b["topology_valid"] is True
      and b["scale_factors"] == [1.0, 2.0]
      and all(b["capabilities"].values()))

rd = reports["render_dpimigrate"]
check("render(1) descriptors + DPI correctness",
      rd["ok"] and rd["rendered_windows"] == 3
      and rd["all_physical_dpi_correct"] is True
      and rd["all_font_caches_ready"] is True
      and rd["logical_layout_preserved"] is True)
check("render(1) drag reuse evidence",
      rd["drag_reuse_summary"]["reuse_count"] > rd["drag_reuse_summary"]["rebuild_like_count"]
      and rd["drag_reuse_summary"]["naive_dropped_frames"] > 0)

vd = reports["validate_dpimigrate"]
check("validate(1) canonical world valid", vd["valid"] is True and vd["valid_config"] is True
      and not vd["errors"])
check("validate(1) rejects all bad configs",
      vd["bad_config_rejected"] is True
      and len(vd["bad_config_detail"]["rejected"]) == vd["bad_config_detail"]["bad_configs_total"])
check("validate(1) six requirement checks all true", all(vd["checks"].values()),
      json.dumps(vd["checks"], ensure_ascii=False))

mt = reports["metrics_dpimigrate"]
check("metrics(1) all requirements met",
      mt["all_requirements_met"] is True and all(mt["checks"].values()),
      json.dumps(mt["checks"], ensure_ascii=False))
check("metrics(1) carries quantitative counters",
      mt["metrics"]["swapchain_reuses"] >= 88 and mt["metrics"]["anchor_saves"] == 1
      and mt["metrics"]["restore_all_visible"] is True)

au = reports["audit_dpimigrate"]
check("audit(1) all six stages ran", au["all_stages_ran"] is True
      and all(au["stage_coverage"].values()), json.dumps(au["stage_coverage"], ensure_ascii=False))
check("audit(1) event stream non-empty with seq monotonic",
      au["event_count"] >= 15 and [e["seq"] for e in au["events"]]
      == list(range(1, au["event_count"] + 1)))
for required_type in ("DPI_RELAYOUT", "DOCK_RECOMPUTE", "ANCHOR_SAVE",
                      "FONT_CACHE_INVALIDATE", "FONT_CACHE_REBUILD",
                      "SWAPCHAIN_CREATE", "RESTORE_VISIBILITY_CORRECT"):
    check(f"audit contains {required_type}", au["by_type"].get(required_type, 0) >= 1)

fb = reports["fallback_dpimigrate"]
check("fallback(1) all safe + structured errors",
      fb["all_safe"] is True and fb["all_errors_structured"] is True
      and fb["scenario_count"] == 4)
for s in fb["scenarios"]:
    check(f"fallback scenario {s['scenario']} recovered", s["recovered"] is True
          and isinstance(s["error"], dict) and s["error"].get("code"))
one = mod.fallback_dpimigrate("SWAPCHAIN_DEVICE_LOST")
check("fallback single scenario by name", one["ok"] and one["recovered"])
try:
    mod.fallback_dpimigrate("NO_SUCH_SCENARIO")
    check("fallback unknown scenario raises", False)
except mod.DpmConfigError:
    check("fallback unknown scenario raises", True)

dt = reports["determinism_dpimigrate"]
check("determinism(1) two pipelines identical",
      dt["deterministic"] is True and dt["diff"] == []
      and dt["event_count_a"] == dt["event_count_b"], str(dt["diff"][:3]))

rp = reports["replay_dpimigrate"]
check("replay(1) canonical script all steps ok",
      rp["ok"] is True and rp["replayed"] == len(mod.CANONICAL_SCRIPT) == 12
      and all(s["ok"] for s in rp["steps"]))
_world_pipe, _run = mod.run_canonical_pipeline()
check("replay(1) snapshot equals direct canonical pipeline",
      mod.diff_snapshots(rp["final_snapshot"], mod.snapshot_world(_world_pipe)) == [])

# ---------------------------------------------------------------------------
# 8. 自定义脚本 / 坏脚本 / 状态隔离
# ---------------------------------------------------------------------------
custom = [
    {"op": "build", "topology": "dual"},
    {"op": "warm_fonts"},
    {"op": "relayout", "window": "win_editor", "monitor": mod.MON_4K},
    {"op": "dock", "window": "win_terminal", "edge": "left", "monitor": mod.MON_LAP},
    {"op": "anchor_save"},
    {"op": "replace_topology", "topology": "single"},
    {"op": "restore"},
    {"op": "validate"},
]
cr = mod.replay_dpimigrate(custom)
check("custom replay all steps ok and final valid",
      cr["ok"] and all(s["ok"] for s in cr["steps"])
      and cr["validation"]["valid"] is True,
      json.dumps([s for s in cr["steps"] if not s["ok"]], ensure_ascii=False))
bad_script = [{"op": "nope"}]
br = mod.replay_dpimigrate(bad_script)
check("replay unknown op structured failure (no raise)", br["ok"] is False
      and br["steps"][0]["ok"] is False and "error" in br["steps"][0])
# 配置 dict 自定义入参（vinyl 风格 payload 路径）
pay = mod.dpm_dpi_relayout({"window_id": "win_terminal", "target_monitor": mod.MON_4K})
check("payload dict call path", pay["ok"] and pay["to_monitor"] == mod.MON_4K
      and pay["new_scale"] == 2.0)

# 全局注册表隔离与重置
mod.reset_worlds()
fresh = mod.coerce_world(None)
check("reset_worlds + coerce None builds world",
      isinstance(fresh, dict) and len(fresh["monitors"]) == 2)

# ---------------------------------------------------------------------------
print()
print(f"checks run: {checks_run}, failures: {len(failures)}")
if failures:
    print("SOME FAILED:")
    for f in failures:
        print("  -", f)
    print("ALL PASS" if False else "SOME FAILED")
    sys.exit(1)
print("ALL PASS")
sys.exit(0)
