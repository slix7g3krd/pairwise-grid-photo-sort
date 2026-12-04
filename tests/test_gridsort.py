import pytest
import web.gridsort as mod

CASES = [
    ("gds_insert_index", (1,)),
    ("gds_viewport_drop", (1,)),
    ("gds_capacity_limit", (1,)),
    ("gds_group_move", (1,)),
    ("gds_server_order", (1,)),
    ("gds_pointer_capture", (1,)),
    ("load_gridsort", (1,)),
    ("build_gridsort", (1,)),
    ("render_gridsort", (1,)),
    ("validate_gridsort", (1,)),
    ("metrics_gridsort", (1,)),
    ("audit_gridsort", (1,)),
    ("fallback_gridsort", (1,)),
    ("determinism_gridsort", (1,)),
    ("replay_gridsort", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
