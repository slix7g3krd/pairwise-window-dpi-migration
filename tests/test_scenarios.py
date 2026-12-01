"""六项修复的场景回归测试（在 15 个契约用例之外的行为断言）。

运行：``python -m pytest -q``
所有断言基于 ``desktop.dpimigrate`` 的公开入口与核心状态机；
``fn(1)`` 返回内置确定性场景的富报告。
"""

from __future__ import annotations

import pytest

import desktop.dpimigrate as dpm


@pytest.fixture(autouse=True)
def _isolate_registry():
    dpm.reset_worlds()
    yield
    dpm.reset_worlds()


# --- 0. 契约富返回 -----------------------------------------------------------

ENTRY_NAMES = [
    "dpm_dpi_relayout", "dpm_dock_workarea", "dpm_anchor_save",
    "dpm_font_cache", "dpm_swapchain_reuse", "dpm_restore_visible",
    "load_dpimigrate", "build_dpimigrate", "render_dpimigrate",
    "validate_dpimigrate", "metrics_dpimigrate", "audit_dpimigrate",
    "fallback_dpimigrate", "determinism_dpimigrate", "replay_dpimigrate",
]


@pytest.mark.parametrize("name", ENTRY_NAMES)
def test_all_entries_return_ok_dict(name):
    r = getattr(dpm, name)(1)
    assert isinstance(r, dict)
    assert r.get("ok", True) is True


# --- 1. 缩放比感知重排 -------------------------------------------------------

def test_dpi_relayout_recomputes_physical_size_from_new_scale():
    r = dpm.dpm_dpi_relayout(1)
    assert r["new_scale"] == 2.0
    assert r["logical_rect"] == [2040, 80, 1280, 780]  # 跨屏原点的相对映射
    assert r["render_pixel_size"] == [2560, 1560]      # 1280x780 @200%
    assert r["ui"]["font_px"] == 28 and r["ui"]["icon_px"] == 48
    # 旧的 100% 路径正好小一半
    assert r["buggy_stale_100pct"]["content_half_size"] is True
    assert r["regression"]["pixel_ratio_correct_vs_buggy"] == [2.0, 2.0]


def test_dpi_relayout_stateful_and_scale_change():
    w = dpm.make_world()
    r = dpm.relayout_window(w, "win_editor", dpm.MON_4K)
    assert r["render_pixel_size"] == [2560, 1560]
    dpm.apply_monitor_mode(w, dpm.MON_4K, physical_w=3840, physical_h=2160, scale=1.5)
    ed = w["windows"]["win_editor"]
    assert ed["scale"] == pytest.approx(1.5)
    assert ed["pixel_size"] == [1920, 1170]


# --- 2. 停靠按工作区重算 -----------------------------------------------------

def test_dock_stale_rect_is_offscreen_then_recompute_fits():
    r = dpm.dpm_dock_workarea(1)
    assert r["buggy_no_recompute"]["half_or_more_offscreen"] is True
    assert r["buggy_no_recompute"]["offscreen_fraction"] > 0.5
    fix = r["fixed_recompute"]
    assert fix["rect"] == [2560, 0, 640, 680]
    assert fix["inside_workarea"] is True and fix["offscreen_fraction"] == 0.0


@pytest.mark.parametrize("edge", dpm.EDGES)
def test_dock_all_edges_inside_workarea(edge):
    w = dpm.make_world()
    rep = dpm.dock_window(w, "win_terminal", edge, monitor_id=dpm.MON_LAP)
    assert rep["inside_workarea"]
    assert dpm.rect_inside(rep["rect"], rep["workarea"])


def test_mode_change_automatically_recomputes_docks():
    w = dpm.make_world()
    dpm.dock_window(w, "win_preview", dpm.EDGE_RIGHT, monitor_id=dpm.MON_4K)
    mode = dpm.apply_monitor_mode(w, dpm.MON_4K,
                                  physical_w=1280, physical_h=720, scale=1.0)
    assert mode["dock_recompute"]["all_inside_workarea"]
    assert any(e["type"] == "DOCK_RECOMPUTE" for e in w["events"])


def test_bad_dock_edge_rejected():
    with pytest.raises(dpm.DpmConfigError):
        dpm.dock_rect_for_edge([0, 0, 100, 100], "diagonal")


# --- 3. 相对锚点保存 ---------------------------------------------------------

def test_anchor_save_is_relative_and_survives_topology_swap():
    r = dpm.dpm_anchor_save(1)
    assert r["format"] == dpm.ANCHOR_FORMAT
    assert r["all_fractions_in_unit_interval"] is True
    prev = next(e for e in r["anchor_examples"] if e["window"] == "win_preview")
    assert prev["rel"][0] == pytest.approx(100 / 1920, abs=1e-5)  # 减去副屏原点
    assert r["survives_monitor_swap"]["all_visible"] is True
    assert len(r["survives_monitor_swap"]["remapped_windows"]) == 3
    # 旧物理像素文档对照
    assert r["legacy_physical_document"]["windows"][2]["physical_rect_on_panel"] \
        == [200, 160, 3000, 1560]


def test_anchor_json_roundtrip_and_load_path(tmp_path):
    w = dpm.make_world()
    dpm.save_anchors(w)
    p = tmp_path / "layout.json"
    dpm.save_anchors(w, path=p)
    loaded = dpm.load_dpimigrate(str(p))
    assert loaded["ok"] and loaded["windows"] == 3
    w2 = dpm.make_world()
    doc = dpm.save_anchors(w2)["document"]
    restored = dpm.restore_anchors(w2, doc)
    assert restored["all_visible"]


# --- 4. 字体缓存按缩放比失效 --------------------------------------------------

def test_font_cache_blur_with_stale_scale_then_rebuild():
    r = dpm.dpm_font_cache(1)
    assert r["buggy_shared_cache"]["text_blurry"] is True
    assert r["buggy_shared_cache"]["blur_metric"] == pytest.approx(0.5)
    fix = r["fixed_scale_keyed"]
    assert fix["editor_cache"]["raster_font_px"] == 28
    assert fix["editor_cache"]["sharp"] is True
    assert fix["terminal_cache_still_valid"]["raster_font_px"] == 14
    assert set(fix["caches_by_scale"]) == {"1", "2"}
    assert fix["all_text_sharp"] is True


def test_font_cache_invalidation_is_scale_keyed():
    w = dpm.make_world()
    dpm.ensure_font_cache(w, 2.0)
    inv = dpm.invalidate_font_caches(w, scales=[2.0])
    assert inv["invalidated"] == 1
    assert "2" not in w["render_ctx"]["font_caches"]
    with pytest.raises(dpm.DpmConfigError):
        dpm.build_font_cache(w, 0)


# --- 5. 交换链按屏幕复用 ------------------------------------------------------

def test_swapchain_pool_reuse_during_cross_screen_drag():
    r = dpm.dpm_swapchain_reuse(1)
    f = r["fixed"]; naive = r["naive_every_frame_rebuild"]
    assert r["frames"] == 90
    assert f["reuse_count"] == 88 and f["create_count"] == 2
    assert f["reuse_hit_rate"] == pytest.approx(88 / 90, abs=1e-6)
    assert f["second_drag_all_reused"] is True
    assert f["second_drag_reuse_count"] == 60
    assert set(f["pool_monitors"]) == {dpm.MON_LAP, dpm.MON_4K}
    # 朴素路径每帧重建 -> 90 次重建、90 帧超 16.67ms 预算
    assert naive["rebuild_count"] == 90
    assert naive["over_budget_frames"] == 90
    assert f["dropped_or_over_budget_frames"] == 2 < naive["over_budget_frames"]
    assert r["improvement"]["rebuild_like_reduction"] == 88


def test_swapchain_stateful_counts_self_consistent():
    w = dpm.make_world()
    drag = dpm.simulate_drag(w, "win_editor", frames=60)
    first = drag["first_drag"]
    assert first["reuse_count"] + first["create_count"] + first["rebuild_count"] == 60
    assert first["reuse_count"] == 58


# --- 6. 还原按可见性校正 ------------------------------------------------------

def test_restore_anchor_remaps_missing_monitors_and_legacy_physical_corrected():
    r = dpm.dpm_restore_visible(1)
    ar = r["anchor_restore"]
    assert ar["all_visible"] and len(ar["remapped_windows"]) == 3
    lr = r["legacy_physical_restore"]
    wp = next(x for x in lr["reports"] if x["window_id"] == "win_preview")
    assert wp["raw_visible_fraction"] < 0.5
    assert wp["fully_visible"] and wp["final_rect"] == [0, 0, 1920, 1040]
    assert lr["all_visible_after_correction"]
    assert r["all_windows_visible"] is True


def test_visibility_corrector_guarantees_containment():
    c = dpm.correct_visibility([9000, 9000, 1200, 900], [0, 0, 1920, 1040])
    assert c["fully_visible"]
    assert dpm.rect_inside(c["rect"], [0, 0, 1920, 1040])
    c2 = dpm.correct_visibility([-500, -500, 3000, 2000], [0, 0, 1280, 720])
    assert dpm.rect_inside(c2["rect"], [0, 0, 1280, 720])


# --- 7. 生命周期 --------------------------------------------------------------

def test_validate_canonical_pipeline_and_bad_config_rejection():
    r = dpm.validate_dpimigrate(1)
    assert r["valid"] is True and r["valid_config"] is True
    assert r["bad_config_rejected"] is True
    assert all(r["checks"].values())


def test_metrics_all_requirements_met():
    r = dpm.metrics_dpimigrate(1)
    assert r["all_requirements_met"] is True
    assert all(r["checks"].values())


def test_audit_covers_all_six_stages_with_monotonic_seq():
    r = dpm.audit_dpimigrate(1)
    assert r["all_stages_ran"] is True
    assert all(r["stage_coverage"].values())
    seqs = [e["seq"] for e in r["events"]]
    assert seqs == list(range(1, len(seqs) + 1))


def test_fallback_scenarios_all_recover_with_structured_errors():
    r = dpm.fallback_dpimigrate(1)
    assert r["all_safe"] is True and r["all_errors_structured"] is True
    assert len(r["scenarios"]) == 4
    for s in r["scenarios"]:
        assert s["recovered"] is True and s["error"]["code"] and s["error"]["message"]
    one = dpm.fallback_dpimigrate("MONITOR_DISCONNECTED")
    assert one["recovered"] is True
    with pytest.raises(dpm.DpmConfigError):
        dpm.fallback_dpimigrate("NOPE")


def test_determinism_two_pipelines_identical():
    r = dpm.determinism_dpimigrate(1)
    assert r["deterministic"] is True and r["diff"] == []
    assert r["event_count_a"] == r["event_count_b"]


def test_replay_canonical_script_matches_pipeline_snapshot():
    r = dpm.replay_dpimigrate(1)
    assert r["ok"] is True and r["replayed"] == len(dpm.CANONICAL_SCRIPT)
    assert all(s["ok"] for s in r["steps"])
    world, _ = dpm.run_canonical_pipeline()
    assert dpm.diff_snapshots(r["final_snapshot"], dpm.snapshot_world(world)) == []


def test_replay_custom_script_and_structured_failure():
    script = [
        {"op": "warm_fonts"},
        {"op": "relayout", "window": "win_editor", "monitor": dpm.MON_4K},
        {"op": "anchor_save"},
        {"op": "replace_topology", "topology": "single"},
        {"op": "restore"},
        {"op": "validate"},
    ]
    r = dpm.replay_dpimigrate(script)
    assert r["ok"] is True and r["validation"]["valid"] is True
    bad = dpm.replay_dpimigrate([{"op": "unknown_op"}])
    assert bad["ok"] is False and bad["steps"][0]["ok"] is False


def test_load_and_build_lifecycle():
    l1 = dpm.load_dpimigrate(1)
    assert l1["ok"] and l1["monitor_count"] == 2 and l1["window_count"] == 3
    l2 = dpm.load_dpimigrate(1)
    assert l2["already_loaded"] is True
    b = dpm.build_dpimigrate(1)
    assert b["topology_valid"] is True and b["scale_factors"] == [1.0, 2.0]
    rd = dpm.render_dpimigrate(1)
    assert rd["all_physical_dpi_correct"] is True
    assert rd["all_font_caches_ready"] is True
