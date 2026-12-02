"""六项提示词模板缺陷修复的回归测试。

每个测试同时验证“缺陷路径确实坏、修复路径确实好”，防止实现退化成
两边都通过的空对照。运行：``python -m pytest -q``

本文件不替换仓库自带的 ``tests/test_prompttpl.py`` 契约测试，只追加
语义级回归。
"""

import pytest

import ai.prompttpl as pt

ENTRIES = [
    "ptp_single_replace",
    "ptp_draft_bind",
    "ptp_version_append",
    "ptp_precheck",
    "ptp_import_identity",
    "ptp_scope_isolate",
    "load_prompttpl",
    "build_prompttpl",
    "render_prompttpl",
    "validate_prompttpl",
    "metrics_prompttpl",
    "audit_prompttpl",
    "fallback_prompttpl",
    "determinism_prompttpl",
    "replay_prompttpl",
]


# ---------------------------------------------------------------------------
# 0. 契约入口：fn(1) 不返回 None、不抛异常，且都是结构化字典
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ENTRIES)
def test_every_entry_returns_structured_report_for_seed_one(name):
    result = getattr(pt, name)(1)
    assert result is not None
    assert isinstance(result, dict)


def test_entries_work_with_no_arguments_too():
    for name in ("ptp_single_replace", "ptp_draft_bind", "ptp_version_append",
                 "ptp_precheck", "ptp_import_identity", "ptp_scope_isolate",
                 "metrics_prompttpl", "audit_prompttpl", "fallback_prompttpl",
                 "determinism_prompttpl", "replay_prompttpl"):
        assert getattr(pt, name)()["ok"] is True


# ---------------------------------------------------------------------------
# 1. 渲染按一次替换：用户输入里的占位符不被二次替换
# ---------------------------------------------------------------------------
def test_single_replace_does_not_rescan_substituted_values():
    report = pt.ptp_single_replace(1)
    # 缺陷路径确实发生了二次替换：用户值 {{code}} 被后续变量展开。
    assert report["buggy_double_replaced"] is True
    assert report["buggy_output"] == "Hi X-9 / X-9"
    assert report["cascaded_placeholder_count"] == 1
    assert report["cascade_chains"][0] == {
        "input_variable": "user",
        "injected_placeholder": "{{code}}",
        "later_variable": "code",
        "expanded_value": "X-9",
    }
    # 修复路径只扫一遍：用户输入按字面量保留。
    assert report["fixed_correct"] is True
    assert report["fixed_output"] == "Hi {{code}} / X-9"
    assert report["replace_passes_fixed"] == 1
    assert report["fixed_rescan_count"] == 0
    # 三跳级联同样免疫。
    deep = report["deep_chain_case"]
    assert deep["buggy_collapses_all"] is True
    assert deep["buggy_output"] == "A=DONE B=DONE C=DONE"
    assert deep["fixed_preserves_literals"] is True
    assert deep["fixed_output"] == "A={{code}} B={{final}} C=DONE"


def test_render_once_is_single_pass_at_low_level():
    assert pt.render_once("{{user}}/{{code}}", {"user": "{{code}}", "code": "9"}) == "{{code}}/9"
    # 替换值里即便含有同名字符串也原样输出。
    assert pt.render_once("{{name}}", {"name": "{{name}}-x"}) == "{{name}}-x"
    # 模板中重复出现的占位符全部替换，但替换值不被二次扫描。
    assert pt.render_once("{{a}}-{{a}}", {"a": "{{b}}", "b": "B"}) == "{{b}}-{{b}}"


# ---------------------------------------------------------------------------
# 2. 草稿按模板绑定：切换模板不串稿
# ---------------------------------------------------------------------------
def test_drafts_are_bound_to_template_id():
    report = pt.ptp_draft_bind(1)
    # 缺陷路径：全局单槽，两次切换都读到别的模板的草稿。
    assert report["buggy_draft_isolation"] is False
    assert report["buggy_cross_template_leaks"] == 2
    assert {item["requested_template"] for item in report["buggy_switch_loads"]} == {
        "tpl_draft_a", "tpl_draft_b"
    }
    # 修复路径：往返切换零串稿，未知模板没有草稿可回退。
    assert report["draft_isolation"] is True
    assert report["fixed_cross_template_leaks"] == 0
    assert report["switch_roundtrip_ok"] is True
    assert report["unknown_template_draft"] is None
    assert all(b["bound"] for b in report["fixed_bindings"])
    assert {b["draft_key"] for b in report["fixed_bindings"]} == {"tpl_draft_a", "tpl_draft_b"}

    # 真实存储 API 的绑定语义。
    store = pt.PromptStore(clock=lambda seq: "2026-01-01T00:00:00Z")
    store.create_template(template_id="a", name="A", content="{{x}}",
                          variables=[{"name": "x", "required": True}])
    store.create_template(template_id="b", name="B", content="{{y}}",
                          variables=[{"name": "y", "required": True}])
    store.save_draft("a", "draft-A", {"x": "1"})
    store.save_draft("b", "draft-B", {"y": "2"})
    assert store.load_draft("a")["content"] == "draft-A"
    assert store.load_draft("b")["content"] == "draft-B"
    # 同模板再次自动保存只更新自己的绑定草稿，不产生跨模板影响。
    store.save_draft("a", "draft-A-updated")
    assert store.load_draft("a")["content"] == "draft-A-updated"
    assert store.load_draft("b")["content"] == "draft-B"
    assert set(store.drafts) == {"a", "b"}
    with pytest.raises(KeyError):
        store.save_draft("missing", "x")


# ---------------------------------------------------------------------------
# 3. 历史按版本追加：旧版本永不被覆盖，恢复也追加新版本
# ---------------------------------------------------------------------------
def test_history_is_append_only_and_old_versions_recoverable():
    report = pt.ptp_version_append(1)
    # 缺陷路径：唯一槽被覆盖，v1/v2 都找不回。
    assert report["buggy_retained_version_count"] == 1
    assert report["buggy_v1_recoverable"] is False
    assert report["buggy_v2_recoverable"] is False
    assert report["buggy_overwrite_count"] == 2
    # 修复路径：链 [1,2,3]，恢复 v1 后追加 v4。
    assert report["append_only"] is True
    assert report["fixed_version_chain"] == [1, 2, 3, 4]
    assert report["fixed_version_count_after_restore"] == 4
    assert report["fixed_v1_preserved"] is True
    assert report["fixed_v2_preserved"] is True
    assert report["fixed_v3_preserved"] is True
    assert report["v1_hash_stable_across_restore"] is True
    assert report["restored_version_content_equals_v1"] is True
    assert report["restored_version_marked"] is True
    assert report["old_versions_recoverable"] is True

    store = pt.PromptStore(clock=lambda seq: f"t{seq}")
    rec = store.create_template(template_id="h", name="H", content="v1",
                                variables=[])
    assert rec["version"] == 1
    h1_hash = store.get_version("h", 1)["hash"]
    store.update_template("h", content="v2")
    store.update_template("h", content="v3")
    assert [v["version"] for v in store.templates["h"]["versions"]] == [1, 2, 3]
    store.restore_version("h", 1)
    assert store.templates["h"]["version"] == 4
    assert store.get_version("h", 1)["content"] == "v1"
    assert store.get_version("h", 4)["content"] == "v1"
    assert store.get_version("h", 4)["restored_from"] == 1
    # 旧版本记录的哈希在整个过程中不变。
    assert store.get_version("h", 1)["hash"] == h1_hash
    with pytest.raises(KeyError):
        store.restore_version("h", 99)


# ---------------------------------------------------------------------------
# 4. 校验按预检查：缺失/空白变量阻断提交，不发空值
# ---------------------------------------------------------------------------
def test_precheck_blocks_missing_and_empty_before_submit():
    report = pt.ptp_precheck(1)
    assert report["good_precheck_ok"] is True
    assert report["good_render_text"] == "请 张三 确认：订单 O-1001，金额 ¥99.00。"
    assert report["good_submitted"] is True

    assert report["error_codes"] == ["empty:user", "missing:amount"]
    assert report["missing_variables"] == ["amount"]
    assert report["empty_variables"] == ["user"]
    assert report["all_errors_structured"] is True
    # 缺陷路径：无校验，两个空槽直接发出。
    assert report["buggy_submitted_without_validation"] is True
    assert report["buggy_empty_slots_emitted"] == 2
    assert report["buggy_output"] == "请  确认：订单 O-1002，金额 。"
    # 修复路径：阻断且没有文本产出，并留下审计事件。
    assert report["fixed_blocks_submit"] is True
    assert report["fixed_emits_empty_value"] is False
    assert report["fixed_blocked_result"]["text"] is None
    assert report["fixed_blocked_result"]["submitted"] is False
    assert report["blocked_audit_events"] == 1

    store = pt.PromptStore(clock=lambda seq: "t")
    store.create_template(
        template_id="f", name="F", content="{{user}}/{{code}}",
        variables=[{"name": "user", "required": True}, {"name": "code", "required": True}],
    )
    blocked = store.render("f", {"user": "", "code": None})
    assert blocked["ok"] is False and blocked["blocked"] is True and blocked["text"] is None
    assert {e["code"] for e in blocked["errors"]} == {"empty", "missing"}
    ok = store.render("f", {"user": "u", "code": "c"})
    assert ok["ok"] is True and ok["text"] == "u/c" and ok["submitted"] is True
    # 默认值作用域：可选变量缺失时用模板声明默认值，不算缺失。
    pc = pt.check_variables(
        {"content": "渠道：{{channel}}", "variables": [
            {"name": "channel", "required": False, "default": "站内信"}]},
        {},
    )
    assert pc["ok"] is True and pc["resolved"]["channel"] == "站内信"


# ---------------------------------------------------------------------------
# 5. 导入按标识区分：同名不同标识共存，同标识更新/幂等，坏载荷拒绝
# ---------------------------------------------------------------------------
def test_import_distinguishes_identity_instead_of_name():
    report = pt.ptp_import_identity(1)
    # 缺陷路径：名称键被同名不同标识的导入覆盖。
    assert report["buggy_dedup_key"] == "name"
    assert report["buggy_final_template_count"] == 1
    assert report["buggy_surviving_identity"] == "share-bbb"
    assert report["buggy_overwrote_distinct_template"] is True
    assert report["buggy_lost_identity"] == "share-aaa"
    # 修复路径。
    assert report["same_name_distinct_identity_coexist"] is True
    assert report["fixed_template_count"] == 2
    assert report["fixed_same_name_template_ids"] == sorted(
        ["tpl_local_weekly", report["fixed_import_same_name_other"]["template_id"]]
    )
    assert report["identity_upsert_action"] == "updated"
    assert report["identity_upsert_version"] == 2
    assert report["same_identity_update_appends_version"] is True
    assert report["same_identity_reimport_action"] == "unchanged"
    assert report["reimport_idempotent"] is True
    assert report["malformed_rejected"] is True
    assert report["bad_import_does_not_mutate"] is True

    store = pt.PromptStore(clock=lambda seq: "t")
    first = store.import_payload({
        "identity": "x1", "name": "同名", "content": "c1 {{a}}",
        "variables": [{"name": "a", "required": True}],
    })
    assert first["action"] == "imported"
    second = store.import_payload({
        "identity": "x2", "name": "同名", "content": "c2 {{b}}",
        "variables": [{"name": "b", "required": True}],
    })
    assert second["action"] == "imported_new" and second["name_collision"] is True
    assert len(store.find_by_name("同名")) == 2
    # 同标识更新追加版本。
    upd = store.import_payload({
        "identity": "x1", "name": "同名", "content": "c1b {{a}}",
        "variables": [{"name": "a", "required": True}],
    })
    assert upd["action"] == "updated"
    assert store.templates[upd["template_id"]]["version"] == 2
    # 完全相同的重复导入幂等。
    assert store.import_payload({"identity": "x2", "name": "同名", "content": "c2 {{b}}",
                                 "variables": [{"name": "b", "required": True}]})["action"] == "unchanged"
    # 坏载荷结构化拒绝且不动状态。
    before = len(store.templates)
    for bad in (None, {}, {"name": "x"}, {"content": "y"}):
        result = store.import_payload(bad)
        assert result["ok"] is False and result["errors"]
    assert len(store.templates) == before


# ---------------------------------------------------------------------------
# 6. 变量按作用域隔离：跨模板/跨请求不残留
# ---------------------------------------------------------------------------
def test_variable_scopes_are_isolated_per_template_and_request():
    report = pt.ptp_scope_isolate(1)
    # 缺陷路径：B 模板没传 tone，吃到 A 残留的全局值。
    assert report["buggy_shared_registry"] is True
    assert report["buggy_cross_scope_leaks"] == 1
    assert report["buggy_b_resolved_tone"] == "正式-A"
    assert "正式-A" in report["buggy_b_output"]
    # 修复路径：B 用自己的默认值“轻松”。
    assert report["roundtrip_stable"] is True
    assert report["fixed_cross_scope_leaks"] == 0
    assert report["fixed_b_resolved_tone"] == "轻松"
    assert report["fixed_b_output"] == "【轻松】CH7 提醒：B 的提醒"
    assert "【正式】" in report["fixed_a_default_output"]
    assert report["request_override_does_not_backflow"] is True
    assert "tone" in report["resolved_scope_keys_a"]
    assert "org" in report["resolved_scope_keys_a"]
    assert "channel" not in report["resolved_scope_keys_a"]
    assert "channel" in report["resolved_scope_keys_b"]
    assert "org" not in report["resolved_scope_keys_b"]
    assert report["scope_dicts_independent"] is True
    assert all(item["correct"] for item in report["fixed_alternating"])

    store = pt.build_canonical_store(1)
    ra = store.render("tpl_scope_a", {"org": "ACME", "message": "hi"})
    rb = store.render("tpl_scope_b", {"channel": "CH", "message": "yo"})
    assert ra["text"] == "【正式】ACME 通知：hi"
    assert rb["text"] == "【轻松】CH 提醒：yo"
    # 请求覆盖只影响当次渲染，不回写模板默认/后续请求。
    assert store.render("tpl_scope_b", {"channel": "CH", "message": "yo", "tone": "活泼"})["text"] == "【活泼】CH 提醒：yo"
    assert store.render("tpl_scope_b", {"channel": "CH", "message": "yo"})["text"] == "【轻松】CH 提醒：yo"


# ---------------------------------------------------------------------------
# 7. 生命周期串联：load -> build -> render -> validate -> metrics -> audit
# ---------------------------------------------------------------------------
def test_load_build_render_validate_pipeline():
    loaded = pt.load_prompttpl(1)
    assert loaded["loaded"] is True
    assert loaded["template_count"] >= 4
    assert all("name" in c and "content" in c for c in loaded["catalog"])

    built = pt.build_prompttpl(loaded["config"])
    assert built["ok"] is True
    assert isinstance(built["store"], pt.PromptStore)
    assert built["template_count"] >= 4

    # 直接把 build 结果喂给 validate。
    validation = pt.validate_prompttpl(built)
    assert validation["passed"] is True
    assert validation["valid_config"] is True
    assert validation["bad_config_rejected"] is True
    assert all(validation["checks"].values())

    # 字典模式渲染真实模板。
    rendered = pt.render_prompttpl({
        "template_id": "tpl_welcome",
        "values": {"user": "阿强", "count": "2"},
        "store": built["store"],
    })
    assert rendered["ok"] is True
    assert rendered["text"] == "您好 阿强，您有 2 条未读消息。阿强 请查收。"
    blocked = pt.render_prompttpl({
        "template_id": "tpl_welcome",
        "values": {"user": "阿强"},
        "store": built["store"],
    })
    assert blocked["ok"] is False and blocked["blocked"] is True and blocked["text"] is None

    demo_render = pt.render_prompttpl(1)
    assert demo_render["ok"] is True and demo_render["all_good"] is True


def test_load_rejects_invalid_catalog():
    with pytest.raises(ValueError):
        pt.load_prompttpl({"catalog": "not-a-list"})
    with pytest.raises(ValueError):
        pt.load_prompttpl({"catalog": [{"name": "缺内容"}]})


def test_metrics_and_audit_report_all_six_fixes_passing():
    metrics = pt.metrics_prompttpl(1)
    assert metrics["ok"] is True
    assert metrics["all_requirements_met"] is True
    assert metrics["passed_count"] == metrics["requirement_count"] == 6
    assert set(metrics["checks"]) == set(pt.AUDIT_ITEM_IDS)
    assert all(metrics["checks"].values())

    audit = pt.audit_prompttpl(1)
    assert audit["ok"] is True
    assert audit["passed"] is True
    assert audit["failure_ids"] == []
    assert audit["all_stages_ran"] is True
    assert {item["id"] for item in audit["items"]} == set(pt.AUDIT_ITEM_IDS)
    assert all(item["passed"] for item in audit["items"])
    assert audit["event_count"] > 0
    assert [e["type"] for e in audit["events"]]


def test_fallback_is_safe_and_structured():
    fb = pt.fallback_prompttpl(1)
    assert fb["ok"] is True
    assert fb["degraded"] is True
    assert fb["all_safe"] is True
    assert fb["all_errors_structured"] is True
    # 兜底模板用默认值渲染，绝不发空。
    assert fb["fallback_render"]["ok"] is True
    assert "通用帮助" in fb["fallback_render"]["text"]
    assert fb["fallback_render_with_topic"]["text"].endswith("密码重置指引")
    cases = {c["case"]: c for c in fb["error_cases"]}
    assert cases["unknown_template"]["safe"] is True
    assert cases["malformed_import"]["safe"] is True
    assert cases["missing_variables_submit"]["safe"] is True


# ---------------------------------------------------------------------------
# 8. 确定性与事件重放
# ---------------------------------------------------------------------------
def test_full_pipeline_is_deterministic():
    det = pt.determinism_prompttpl(1)
    assert det["ok"] is True
    assert det["deterministic"] is True
    assert det["all_stages_match"] is True
    assert det["replay_matches_workflow"] is True
    # 换种子参数同样确定性（种子只影响报告标注，不引入随机/墙钟）。
    assert pt.determinism_prompttpl(7)["deterministic"] is True


def test_replay_reconstructs_identical_state():
    replay = pt.replay_prompttpl(1)
    assert replay["ok"] is True and replay["replayed"] is True
    assert replay["state_match"] is True
    assert replay["replay_verified"] is True
    assert replay["events_total"] >= 10
    assert replay["template_count"] == replay["replayed_template_count"]
    assert replay["draft_count"] == replay["replayed_draft_count"]
    assert replay["drafts_bound"] is True
    # 版本链在重放后完整保留。
    assert replay["version_chains"]["tpl_weekly"] == [1, 2, 3]


def test_event_replay_roundtrip_on_fresh_store():
    store = pt.build_canonical_workflow(2)
    replayed = pt.replay_events(store.events)
    assert replayed.state_hash() == store.state_hash()
    assert replayed.template_summaries() == store.template_summaries()
    # 重放存储上继续追加版本，链仍然连续。
    replayed.update_template("tpl_weekly", content="重放后的新内容 {{week}}",
                             variables=[{"name": "week", "required": True}], note="after replay")
    assert replayed.get_version("tpl_weekly", 4)["content"] == "重放后的新内容 {{week}}"


# ---------------------------------------------------------------------------
# 9. JSON 持久化往返
# ---------------------------------------------------------------------------
def test_store_json_dump_and_load_roundtrip(tmp_path):
    store = pt.build_canonical_workflow(1)
    path = tmp_path / "prompttpl-store.json"
    store.dump_json(str(path))
    assert path.exists()
    loaded = pt.PromptStore.load_json(str(path))
    assert loaded.state_hash() == store.state_hash()
    assert len(loaded.templates) == len(store.templates)
    assert loaded.load_draft("tpl_welcome")["content"].startswith("欢迎语草稿")

    loaded_entry = pt.load_prompttpl({"path": str(path)})
    assert loaded_entry["loaded"] is True
    assert isinstance(loaded_entry["store"], pt.PromptStore)
    assert loaded_entry["store"].state_hash() == store.state_hash()
    rebuilt = pt.build_prompttpl(loaded_entry)
    assert rebuilt["state_hash"] == store.state_hash()


# ---------------------------------------------------------------------------
# 10. 所有入口重复调用结果逐位一致（无全局可变状态污染）
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", ENTRIES)
def test_repeated_calls_are_canonically_identical(name):
    first = pt.canonical_hash(getattr(pt, name)(1))
    second = pt.canonical_hash(getattr(pt, name)(1))
    assert first == second, f"{name} is not deterministic across calls"


def test_module_has_no_global_mutable_variable_registry():
    # 两次独立的作用域场景互不影响：连续调用 scope 报告，B 的 tone 永远是默认值对照。
    a = pt.ptp_scope_isolate(1)
    b = pt.ptp_scope_isolate(1)
    assert a["fixed_b_resolved_tone"] == b["fixed_b_resolved_tone"] == "轻松"
    # 模块的 __all__ 中 15 个契约名全部可解析。
    for name in ENTRIES:
        assert callable(getattr(pt, name))
