import pytest
import desktop.dpimigrate as mod

CASES = [
    ("dpm_dpi_relayout", (1,)),
    ("dpm_dock_workarea", (1,)),
    ("dpm_anchor_save", (1,)),
    ("dpm_font_cache", (1,)),
    ("dpm_swapchain_reuse", (1,)),
    ("dpm_restore_visible", (1,)),
    ("load_dpimigrate", (1,)),
    ("build_dpimigrate", (1,)),
    ("render_dpimigrate", (1,)),
    ("validate_dpimigrate", (1,)),
    ("metrics_dpimigrate", (1,)),
    ("audit_dpimigrate", (1,)),
    ("fallback_dpimigrate", (1,)),
    ("determinism_dpimigrate", (1,)),
    ("replay_dpimigrate", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
