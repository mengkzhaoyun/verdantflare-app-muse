"""Read local domain history with the actual MCP tool and skill clients."""
import asyncio
from contextlib import ExitStack
import json
import sys
from unittest.mock import patch


def check_skill_stop(root, server, domain, task, scope, phase):
    """Only the transport is local. The skill consumes the real MCP tool response."""
    scripts = root / "verdantflare-skills" / "skills" / ("verdantflare-atomic-" + domain) / "scripts"
    assert scripts.is_dir()
    sys.path.insert(0, str(scripts))
    calls = []

    def tool(name, args):
        assert not calls and name in ("image.wait", "video.status")
        assert args["task_id" if domain == "image" else "video_task_id"] == task
        calls.append(name)
        reply = asyncio.run(server.mcp.call_tool(name, args))
        assert not reply.is_error
        body = reply.structured_content
        assert body["task_id"] == task and body["project_id"] == scope.project_id
        assert body.get("phase" if domain == "image" else "stage") == phase
        assert not {"provider_job_id", "call_id", "artifact_id"} & {k for k, v in body.items() if v}
        return body

    try:
        if domain == "image":
            import image_client as skill
            with patch.object(skill, "call_mcp_tool", side_effect=lambda _, token, name, args, **kw: tool(name, args)):
                try:
                    skill.poll_task_completion("https://127.0.0.1/mcp", "fixture", task, scope.project_id, timeout=3)
                except skill.ImageClientError as exc:
                    assert task in str(exc) and phase in str(exc)
                else:
                    raise AssertionError("image skill did not stop")
            assert calls == ["image.wait"]
        else:
            import video_client as skill
            with (patch.object(skill, "check_mcp_tools", return_value={"tools": ["video.status"]}),
                  patch.object(skill, "_call_inventory_tool", side_effect=lambda _, inv, name, args: tool(name, args))):
                reply = skill.resume_mcp(None, task, 1, 3, route="muse")
            assert calls == ["video.status"] and reply["needs_attention"] is True and reply["task_id"] == task
    finally:
        sys.path.remove(str(scripts))


def check_local_history(root, server, store, domain, task, key, scope, phase="muse_queued"):
    """Read the same domain record through both MCP selectors after restart."""
    with ExitStack() as stack:
        owner = dict(user_id=scope.user_id, organization_id=scope.organization_id)
        auth = stack.enter_context(patch.object(server, "authorize", return_value=owner))
        stack.enter_context(patch.object(server, "_is_task_nsfw", return_value=False))
        if domain == "image":
            stack.enter_context(patch.object(server, "tasks", store))
        else:
            stack.enter_context(patch.object(server, "_active_tasks", return_value=store))
            stack.enter_context(patch.object(server, "_project_auth_enabled", return_value=False))
            stack.enter_context(patch.object(server.operator_forward, "lookup_h3",
                                            side_effect=AssertionError("unexpected H3 lookup")))
        if phase in ("muse_acceptance_unknown", "muse_collection_failed"):
            check_skill_stop(root, server, domain, task, scope, phase)
        for selector in (dict(task_id=task), dict(project_id=scope.project_id, idempotency_key=key)):
            auth.return_value = owner
            reply = asyncio.run(server.mcp.call_tool(domain + ".status", selector))
            assert not reply.is_error and reply.structured_content["task_id"] == task
            body = reply.structured_content
            assert body.get("phase" if domain == "image" else "stage") == phase, body
            assert body["status"] == ("queued" if phase == "muse_queued" else "running")
            assert not body.get("artifact_id")
            assert not {"call_id", "provider_job_id"} & body.keys()
            assert "private" not in json.dumps(body)
            auth.return_value = dict(owner, user_id="other")
            assert asyncio.run(server.mcp.call_tool(domain + ".status", selector)).is_error
