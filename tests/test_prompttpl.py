import pytest
import ai.prompttpl as mod

CASES = [
    ("ptp_single_replace", (1,)),
    ("ptp_draft_bind", (1,)),
    ("ptp_version_append", (1,)),
    ("ptp_precheck", (1,)),
    ("ptp_import_identity", (1,)),
    ("ptp_scope_isolate", (1,)),
    ("load_prompttpl", (1,)),
    ("build_prompttpl", (1,)),
    ("render_prompttpl", (1,)),
    ("validate_prompttpl", (1,)),
    ("metrics_prompttpl", (1,)),
    ("audit_prompttpl", (1,)),
    ("fallback_prompttpl", (1,)),
    ("determinism_prompttpl", (1,)),
    ("replay_prompttpl", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
