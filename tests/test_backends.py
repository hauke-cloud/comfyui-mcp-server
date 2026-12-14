from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx2
import pytest
from mcp import Client

from comfyui_mcp_server.app import create_app
from comfyui_mcp_server.config import Settings, parse_overflow
from comfyui_mcp_server.mcp_server import create_mcp_server
from comfyui_mcp_server.services import Services


@pytest.fixture
def farm(make_farm):
    farm = make_farm(["comfyui.test", "gpu0.test", "gpu1.test"])
    for instance in farm.instances.values():
        instance.polls_until_done = 10_000  # busy until a test says otherwise
    return farm


@pytest.fixture
def multi_settings(settings: Settings) -> Settings:
    return replace(
        settings,
        comfyui_overflow=[
            ("gpu0", "http://gpu0.test/upstream/comfyui"),
            ("gpu1", "http://gpu1.test/upstream/comfyui"),
        ],
    )


@pytest.fixture
def services(farm, multi_settings: Settings):
    return Services.create(multi_settings, transport=farm.transport())


def _hosts_called(farm) -> set[str]:
    return {host for host, instance in farm.instances.items() if instance.requests}


async def test_single_job_stays_on_the_default_backend(services, farm) -> None:
    job_id, _ = await services.runner.submit(services.registry.get("txt2img"), {"prompt": "x"})
    assert "@" not in job_id, "default backend keeps bare job ids"
    assert job_id in farm.instances["comfyui.test"].prompts
    # The overflow instances were never contacted, so llama-swap never starts them.
    assert _hosts_called(farm) == {"comfyui.test"}
    await services.aclose()


async def test_queue_spreads_over_backends(services, farm) -> None:
    workflow = services.registry.get("txt2img")
    ids = [(await services.runner.submit(workflow, {"prompt": f"p{i}"}))[0] for i in range(4)]
    assert "@" not in ids[0]
    assert ids[1].endswith("@gpu0") and ids[2].endswith("@gpu1")
    assert "@" not in ids[3], "ties go back to the default backend"
    assert ids[1].removesuffix("@gpu0") in farm.instances["gpu0.test"].prompts
    assert len(farm.instances["comfyui.test"].prompts) == 2

    state = await services.runner.queues()
    assert set(state["running"]) == set(ids)
    assert state["backends"] == {
        "default": {"running": 2, "pending": 0},
        "gpu0": {"running": 1, "pending": 0},
        "gpu1": {"running": 1, "pending": 0},
    }
    await services.aclose()


async def test_concurrent_submissions_spread_over_backends(services, farm) -> None:
    # Agents start a batch with parallel tool calls, so reservations race
    # while each one waits for the default backend's queue.
    workflow = services.registry.get("txt2img")
    results = await asyncio.gather(*(services.runner.submit(workflow, {"prompt": f"p{i}"}) for i in range(3)))
    backends = sorted(job_id.partition("@")[2] or "default" for job_id, _ in results)
    assert backends == ["default", "gpu0", "gpu1"]
    await services.aclose()


async def test_overflow_job_results_point_at_their_backend(services, farm) -> None:
    farm.instances["gpu0.test"].polls_until_done = 1
    workflow = services.registry.get("txt2img")
    await services.runner.submit(workflow, {"prompt": "keeps the default busy"})
    job_id, _ = await services.runner.submit(workflow, {"prompt": "x"})
    assert job_id.endswith("@gpu0")

    result = await services.runner.wait(job_id, max_wait=5)
    assert result.status == "completed"
    output = result.outputs[0]
    assert output.backend == "gpu0"
    assert output.ref == "output@gpu0:mcp/txt2img_00001_.png"
    assert "backend=gpu0" in output.url
    assert result.to_dict()["outputs"][0]["backend"] == "gpu0"

    gpu0 = farm.instances["gpu0.test"]
    before = len(gpu0.requests)
    assert await services.runner.inline_images(result.outputs)
    assert gpu0.requests[before].url.path.endswith("/view")

    # Finished, so gpu0 is free again and takes the next overflow job.
    next_id, _ = await services.runner.submit(workflow, {"prompt": "y"})
    assert next_id.endswith("@gpu0")

    await services.runner.cancel(next_id)
    interrupt = next(r for r in gpu0.requests if r.url.path.endswith("/interrupt"))
    assert json.loads(interrupt.content) == {"prompt_id": next_id.removesuffix("@gpu0")}
    await services.aclose()


async def test_image_references_are_copied_between_backends(services, farm) -> None:
    img2img = services.registry.get("img2img")
    default, gpu0 = farm.instances["comfyui.test"], farm.instances["gpu0.test"]

    # Lands on the idle default backend; the source lives on gpu0.
    job_id, values = await services.runner.submit(img2img, {"image": "output@gpu0:mcp/a.png", "prompt": "x"})
    assert "@" not in job_id
    view = next(r for r in gpu0.requests if r.url.path.endswith("/view"))
    assert dict(view.url.params) == {"filename": "a.png", "subfolder": "mcp", "type": "output"}
    assert values["image"] in default.uploads

    # Lands on gpu0 now that the default is busy; uploads live on the default.
    job_id, values = await services.runner.submit(img2img, {"image": "input:photo.jpg", "prompt": "x"})
    assert job_id.endswith("@gpu0")
    view = next(r for r in default.requests if r.url.path.endswith("/view"))
    assert dict(view.url.params) == {"filename": "photo.jpg", "subfolder": "", "type": "input"}
    assert values["image"] in gpu0.uploads
    await services.aclose()


async def test_mcp_workflow_tools_can_start_jobs_without_waiting(services, farm) -> None:
    # An agent that waits on each call runs a batch on one GPU; wait=false
    # lets it start the whole batch first so the overflow backends share it.
    async with Client(create_mcp_server(services)) as client:
        assert "3 ComfyUI instances in parallel" in (client.instructions or "")
        tool = next(t for t in (await client.list_tools()).tools if t.name == "img2img")
        assert tool.input_schema["properties"]["wait"]["default"] is True
        assert "wait" not in tool.input_schema["required"]

        ids = []
        for i in range(3):
            result = await client.call_tool("img2img", {"image": "input:photo.jpg", "prompt": f"p{i}", "wait": False})
            assert not result.is_error
            assert result.structured_content["status"] in ("pending", "running")
            assert "wait" not in result.structured_content["parameters"]
            ids.append(result.structured_content["job_id"])
    assert "@" not in ids[0] and ids[1].endswith("@gpu0") and ids[2].endswith("@gpu1")
    await services.aclose()


async def test_single_backend_instructions_do_not_mention_parallelism(make_services) -> None:
    async with Client(create_mcp_server(make_services())) as client:
        assert "in parallel" not in (client.instructions or "")


async def test_failed_submission_frees_the_slot(services, farm) -> None:
    workflow = services.registry.get("txt2img")
    await services.runner.submit(workflow, {"prompt": "keeps the default busy"})
    farm.instances["gpu0.test"].reject_with = {"error": {"message": "Prompt outputs failed validation"}}
    with pytest.raises(Exception, match="failed validation"):
        await services.runner.submit(workflow, {"prompt": "x"})
    farm.instances["gpu0.test"].reject_with = None
    job_id, _ = await services.runner.submit(workflow, {"prompt": "x"})
    assert job_id.endswith("@gpu0"), "the rejected job no longer counts against gpu0"
    await services.aclose()


async def test_rest_view_and_unknown_backends(farm, multi_settings) -> None:
    app = create_app(multi_settings, Services.create(multi_settings, transport=farm.transport()))
    async with app.router.lifespan_context(app):
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://t") as http:
            image = await http.get("/api/view", params={"filename": "a.png", "backend": "gpu1"})
            assert image.status_code == 200
            assert farm.instances["gpu1.test"].requests[-1].url.path.endswith("/view")

            assert (await http.get("/api/view", params={"filename": "a.png", "backend": "nope"})).status_code == 404
            assert (await http.get("/api/jobs/abc@nope")).status_code == 404

            queue = (await http.get("/api/queue")).json()
            assert queue["backends"] == {"default": {"running": 0, "pending": 0}, "gpu0": "idle", "gpu1": "idle"}
            assert _hosts_called(farm) == {"comfyui.test", "gpu1.test"}


def test_parse_overflow() -> None:
    assert parse_overflow(["gpu0=http://a/", " gpu1 = http://b "]) == [("gpu0", "http://a"), ("gpu1", "http://b")]
    for bad in (["gpu0"], ["gpu0="], ["default=http://a"], ["bad name=http://a"], ["a=http://x", "a=http://y"]):
        with pytest.raises(ValueError):
            parse_overflow(bad)
