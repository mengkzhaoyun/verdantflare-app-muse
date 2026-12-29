"""Run both local skill clients against authenticated in-process media MCPs.

Only the inventory and second price decision are fixtures. The first quote
must stay unknown. Drop the first successful creation reply, then require a
fresh process to recover solely via the two authenticated status reads.
"""
import asyncio
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import sys
from unittest.mock import patch


class LostReply(Exception):
    pass


async def exercise(client, headers, media, args, work, mode):
    root = Path(os.environ["MUSE_DOMAIN_CHECKOUT"]) / "verdantflare-skills/skills"
    scripts = root / ("verdantflare-atomic-" + media) / "scripts"
    assert scripts.is_dir()
    sys.path.insert(0, str(scripts))
    loop = asyncio.get_running_loop()
    seen = []
    task = None
    free = False
    tool = media + ".create"
    status = media + ".status"
    budget = media + ".budget"
    key = args["idempotency_key"]
    project = args["project_id"]
    query = dict(project_id=project, idempotency_key=key)
    business = {k: v for k, v in args.items() if k != "idempotency_key"}
    field = "video_task_id" if media == "video" else "task_id"

    async def post(name, payload):
        rpc = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=name, arguments=payload))
        response = await client.post("/mcp", json=rpc, headers=headers)
        assert response.status_code == 200, response.status_code
        result = response.json()["result"]
        assert not result.get("isError"), (name, result.get("structuredContent", {}).get("error", {}).get("code"))
        return result["structuredContent"]

    def bridge(_, __, name, payload, **kw):
        nonlocal task
        if name == "image.capabilities":
            assert media == "image" and mode == "skill-create" and not payload
            return dict(engines=[dict(engine="muse", enabled=True, aspect_ratios=["16:9"],
                        model_catalog=[dict(model_id="muse-image-2", available=True, operations=["image.generate"])])])
        if mode == "skill-read":
            assert name == status and payload == (query if not seen else {field: task})
        elif name == budget:
            assert payload == dict(tool=tool, arguments=business)
        else:
            assert name == tool and payload == args and free and seen == [budget, budget]
        seen.append(name)
        result = asyncio.run_coroutine_threadsafe(post(name, payload), loop).result(timeout=60)
        if name == budget:
            assert result["status"] == "unknown" and result["points"] is None
            if free:
                return dict(result, status="free", items=[], reason=None)
        else:
            assert result["project_id"] == project and result["task_id"]
            if task is not None:
                assert task == result["task_id"]
            task = result["task_id"]
            if name == tool:
                assert result["status"] == "queued"
                raise LostReply()
        return result

    def run():
        nonlocal free
        flags = ["generate", "--project-id", project, "--idempotency-key", key, "--prompt", args["prompt"]]
        if media == "image":
            import image_client as skill

            def submit():
                with patch.object(Path, "home", return_value=work), patch.object(
                        skill, "load_config", return_value=("https://studio.invalid/mcp", "fixture")), patch.object(
                        skill, "call_mcp_tool", side_effect=bridge), patch.object(
                        sys, "argv", ["image_client", *flags, "--engine", "muse"]):
                    assert skill.main() == 0
            error = skill.ImageClientError
        else:
            import video_client as skill
            flags.extend(["--route", "muse", "--ratio", "16:9", "--duration", "5"])
            if "references" in args:
                fixed = args["references"]["images"][0]["artifact_id"]
                flags.extend(["--image-ref", fixed + "=first_frame"])
            row = dict(route="muse", model="muse-video-2", can_submit=True, configured=True,
                       duration_seconds=[5], aspect_ratios=["16:9"], modes=["image_to_video", "text_to_video"])
            inventory = dict(tools=[budget, tool, status], create_tool=tool, capabilities=dict(routes=[row]),
                             schemas={tool: dict(properties=dict.fromkeys(args, {}))})

            def submit():
                with patch.object(skill, "check_mcp_tools", return_value=inventory), patch.object(
                        skill, "_call_inventory_tool", side_effect=bridge):
                    config = skill.MCPConfig("https://studio.invalid/mcp", "fixture", work)
                    result = skill.generate_mcp(config, skill.make_parser().parse_args(flags))
                    assert result["recovered"] and result["video_task_id"] == task
            error = skill.ClientError

        with redirect_stdout(io.StringIO()):
            if mode == "skill-read":
                submit()
                assert seen == [status, status]
            else:
                try:
                    submit()
                except error as exc:
                    assert "unknown" in str(exc) and seen == [budget]
                else:
                    raise AssertionError("unknown quote allowed creation")
                free = True
                try:
                    submit()
                except LostReply:
                    assert seen == [budget, budget, tool]
                else:
                    raise AssertionError("creation reply was not dropped")
        assert task
        return task

    return await asyncio.to_thread(run)
