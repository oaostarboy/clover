"""Every charm is asked for a plain card title and a checklist, from the tool schema itself."""

from tools.delegate_tool import DELEGATE_TASK_SCHEMA, _build_dynamic_schema_overrides


def _items(schema):
    return schema["parameters"]["properties"]["tasks"]["items"]


def test_title_and_steps_are_asked_for_on_every_task():
    for schema in (DELEGATE_TASK_SCHEMA, _build_dynamic_schema_overrides()):
        items = _items(schema)
        assert {"goal", "title", "steps"} <= set(items["required"])
        assert "starting with a verb" in items["properties"]["title"]["description"]
        assert "Optional" not in items["properties"]["steps"]["description"]


def test_a_task_without_them_still_gets_a_title_and_a_step():
    from agent.ack_checklist import dispatch_steps
    from agent.delegation_activity import derive_task_title

    goal = "Check the relay logs for dropped phones."
    assert derive_task_title(goal, None, short=True).strip()
    assert dispatch_steps(goal, None)
