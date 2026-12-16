"""Regression coverage for Flow tools whose completed tasks can return files instead of pictures."""
from contextlib import closing
from io import BytesIO

import httpx
from fastapi.testclient import TestClient
from PIL import Image

from fake_gateway import FakeGateway, make_app, paid_user, png, wait_job


class ToolGateway(FakeGateway):
    tools = {
        "Flow Layered SVG": ("gemini-flow-svg", ["svg", "json"]),
        "Flow Image to Layers": ("gemini-flow-layers", ["png", "png", "json"]),
        "Flow Object Segmentation": ("gemini-flow-segments", ["json"]),
        "Flow Image Upsample": ("flow-image-upsample", ["png"]),
    }

    def models(self, kind):
        if kind != "image":
            return super().models(kind)
        return super().models(kind) + [
            {"id": f"flow:{name}", "provider": "flow", "name": name, "key": key,
             "info": {"ratios": ["16:9"], "resolutions": ["2K", "4K", "8K"] if key == "flow-image-upsample" else []}}
            for name, (key, _) in self.tools.items()
        ]

    def handle(self, request):
        path = request.url.path
        if path.startswith("/v1/tasks/") and request.method == "GET":
            tid = path.rsplit("/", 1)[-1]
            _, exts = self.tools[self.submitted[int(tid[1:]) - 1]["model"]]
            return httpx.Response(200, json={"id": tid, "status": "done", "outputs": [
                {"file": f"{tid}_{i}.{ext}", "type": "file" if ext == "json" else "image",
                 "url": f"/v1/files/{tid}_{i}.{ext}"} for i, ext in enumerate(exts)
            ]})
        if path.startswith("/v1/files/"):
            ext = path.rsplit(".", 1)[-1]
            if path.endswith("_1.png"):
                with Image.new("RGBA", (64, 48)) as layer, BytesIO() as output:
                    layer.putpixel((0, 0), (0, 0, 200, 128))
                    layer.save(output, format="PNG")
                    return httpx.Response(200, content=output.getvalue())
            data = {"svg": b'<svg xmlns="http://www.w3.org/2000/svg"/>',
                    "json": b'{"layers":[{"index":0,"output_index":0},{"index":1,"download_failed":true},{"index":2,"output_index":1}]}',
                    "png": png((200, 0, 0) if "_0." in path else (0, 0, 200))}[ext]
            return httpx.Response(200, content=data)
        return super().handle(request)


def test_flow_image_tools(tmp_path):
    app, gateway = make_app(tmp_path, ToolGateway())
    with closing(app.state.store._db), TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, paid=False)
        models = {m["name"]: m for m in client.get("/api/models").json()["models"]}
        with Image.new("RGBA", (500, 5000), (20, 40, 60, 96)) as transparent, BytesIO() as output:
            transparent.save(output, format="PNG")
            ref = client.post("/api/assets", content=output.getvalue()).json()["id"]
        for name, (_, exts) in gateway.tools.items():
            model = models[name]
            size = "8K" if model["tool"] == "upsample" else ""
            is_svg = model["tool"] == "svg"
            assert model["sizes"] == (["2K", "4K", "8K"] if size else [])
            body = {"model": model["key"], "prompt": "draw a leaf" if is_svg else "",
                    "refs": [] if is_svg else [ref], "size": size}
            result = client.post("/api/jobs", json=body)
            assert result.status_code == 200, result.text
            job = wait_job(client, result.json()["jobs"][0])
            assert job["status"] == "done", job
            assert bool(job["result_asset"]) == ("png" in exts)
            assert gateway.submitted[-1]["params"] == {"ratio": "16:9", "resolution": size, "count": 1}
            assert len(gateway.submitted[-1]["inputs"]["ref_images"]) == (0 if is_svg else 1)
            if not is_svg:
                ref_media = gateway.submitted[-1]["inputs"]["ref_images"][0]
                with Image.open(BytesIO(gateway.media[ref_media])) as optimized:
                    assert optimized.format == "WEBP" and optimized.size == (410, 4096)
                    assert optimized.getpixel((0, 0))[3] == 96
            if size:
                assert client.post("/api/jobs", json={**body, "size": "6K"}).status_code == 400
                continue
            for output, ext in zip(job["result_files"], exts, strict=True):
                response = client.get(f"/api/assets/{output['id']}?download=1")
                assert response.status_code == 200
                assert response.headers["content-disposition"].endswith(f'.{ext}"')
                if ext == "svg":
                    assert response.headers["content-security-policy"].startswith("sandbox;")
            if model["tool"] == "layers":
                bottom, top, _ = job["result_files"]
                assert [bottom["label"], top["label"]] == ["图层 1", "图层 3"]
                assert job["result_asset"] not in (bottom["id"], top["id"])
                composite = client.get(f"/api/assets/{job['result_asset']}").content
                with Image.open(BytesIO(composite)) as image:
                    assert image.size == (64, 48)
                    assert image.getpixel((0, 0)) == (100, 0, 100, 255)
                    assert image.getpixel((1, 1)) == (200, 0, 0, 255)
            if not is_svg:
                assert client.post("/api/jobs", json={**body, "refs": []}).status_code == 400
            assert client.post("/api/jobs", json={**body, "count": 2}).status_code == 400
