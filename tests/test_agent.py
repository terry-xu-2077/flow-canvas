"""Tests for Agent high-level REST API (/api/agent/*), server-side job writeback, and Streamable HTTP MCP (/mcp)."""
import base64
import json
import time

from fastapi.testclient import TestClient

from fake_gateway import make_app, paid_user, png


def _make_client(tmp_path):
    app, fake = make_app(tmp_path)
    return app, fake


def test_agent_rest_create_board_batch_cards_and_auto_writeback(tmp_path):
    app, fake = _make_client(tmp_path)
    with TestClient(app) as client:
        uid = paid_user(app, client, "小明")
        client.headers["X-User"] = uid

        # 1. Overview & models
        ov = client.get("/api/agent/overview").json()
        assert ov["user"]["name"] == "小明"
        assert len(ov["models"]["image"]) >= 1

        # 2. Upload reference image via base64
        b64 = "data:image/png;base64," + base64.b64encode(png((10, 20, 30), (640, 480))).decode("ascii")
        up = client.post("/api/agent/assets/from_base64", json={"data_base64": b64})
        assert up.status_code == 200, up.text
        ref_id = up.json()["id"]

        # 3. Create board with a ref image + 2 gen cards (one with inline ref_assets, one wired via edge) + auto_run
        res = client.post("/api/agent/boards", json={
            "name": "分镜测试",
            "auto_run": True,
            "cards": [
                {"id": "ref_a", "type": "image", "asset_id": ref_id, "label": "角色设定"},
                {"id": "shot_1", "type": "gen", "prompt": "<Picture 1> 站在海边日落", "ratio": "16:9", "size": "1K", "count": 1},
                {"id": "shot_2", "type": "gen", "prompt": "赛博朋克雨夜街道", "ratio": "16:9", "size": "1K", "ref_assets": [ref_id]},
            ],
            "edges": [{"source": "ref_a", "target": "shot_1"}],
        })
        assert res.status_code == 200, res.text
        body = res.json()
        board_id = body["board"]["id"]
        assert len(body["runs"]) == 2
        job_ids = [jid for r in body["runs"] for jid in r["jobs"]]
        assert len(job_ids) == 2

        # 4. Long-poll jobs via /api/agent/jobs until done
        jobs_res = client.get("/api/agent/jobs", params={"ids": ",".join(job_ids), "wait_seconds": 10}).json()
        assert jobs_res["all_finished"] is True
        assert all(j["status"] == "done" and j["result_asset"] for j in jobs_res["jobs"])

        # 5. Verify server automatically wrote finished result nodes back into the board!
        board = client.get(f"/api/agent/boards/{board_id}").json()
        result_nodes = [n for n in board["nodes"] if n["type"] == "image" and n["id"].startswith("img_")]
        assert len(result_nodes) == 2
        for rn in result_nodes:
            assert rn["pending"] is False
            assert rn["asset_id"]
            assert rn["w"] and rn["h"]

        # 6. Verify update_node and delete_nodes
        upd = client.patch(f"/api/agent/boards/{board_id}/nodes/shot_1", json={"prompt": "更新后的提示词", "x": 300})
        assert upd.status_code == 200
        board2 = client.get(f"/api/agent/boards/{board_id}").json()
        shot1 = next(n for n in board2["nodes"] if n["id"] == "shot_1")
        assert shot1["prompt"] == "更新后的提示词" and shot1["position"]["x"] == 300

        del_res = client.request("DELETE", f"/api/agent/boards/{board_id}/nodes", json={"node_ids": ["shot_2"]})
        assert del_res.status_code == 200 and del_res.json()["deleted"] == 1

        # Verify ref image was sent to gateway for shot_1
        assert any(s.get("ref_images") for s in fake.submitted)


def test_mcp_streamable_http_end_to_end(tmp_path):
    app, _fake = _make_client(tmp_path)
    with TestClient(app) as client:
        uid = paid_user(app, client, "小明")

        # GET /mcp discovery
        info = client.get("/mcp")
        assert info.status_code == 200 and "create_board" in info.json()["tools"]

        # initialize
        init = client.post("/mcp", json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "0.1"}},
        })
        assert init.status_code == 200
        assert init.headers.get("mcp-session-id")
        assert init.json()["result"]["serverInfo"]["name"] == "flow-canvas"

        # notifications/initialized -> 202
        notif = client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert notif.status_code == 202

        # tools/list
        tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()
        names = {t["name"] for t in tools["result"]["tools"]}
        assert {"list_users", "list_models", "create_board", "add_cards", "run_cards", "get_jobs", "get_board"}.issubset(names)

        # tools/call: list_users (no user required)
        u_call = client.post("/mcp", json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_users", "arguments": {}},
        }).json()
        assert u_call["result"]["isError"] is False
        assert u_call["result"]["structuredContent"]["users"][0]["id"] == uid

        # tools/call: create_board with auto_run (auto-resolves sole user, or via ?user=)
        c_call = client.post("/mcp?user=小明", json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "create_board",
                "arguments": {
                    "name": "MCP画布",
                    "auto_run": True,
                    "cards": [
                        {"type": "gen", "prompt": "一只戴墨镜的橘猫", "ratio": "1:1", "size": "1K"},
                    ],
                },
            },
        }).json()
        assert c_call["result"]["isError"] is False
        sc = c_call["result"]["structuredContent"]
        board_id = sc["board"]["id"]
        job_id = sc["runs"][0]["jobs"][0]

        # tools/call: get_jobs with wait_seconds
        j_call = client.post("/mcp", headers={"X-User": uid}, json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "get_jobs", "arguments": {"job_ids": [job_id], "wait_seconds": 10}},
        }).json()
        j_sc = j_call["result"]["structuredContent"]
        assert j_sc["all_finished"] is True
        assert j_sc["jobs"][0]["status"] == "done"

        # tools/call: get_board confirms image node is written back
        b_call = client.post("/mcp", headers={"X-User": uid}, json={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "get_board", "arguments": {"board_id": board_id}},
        }).json()
        b_sc = b_call["result"]["structuredContent"]
        img_nodes = [n for n in b_sc["nodes"] if n["type"] == "image"]
        assert len(img_nodes) == 1 and img_nodes[0]["pending"] is False and img_nodes[0]["asset_id"]


def test_human_edit_merges_with_concurrent_agent_edit_without_409(tmp_path):
    app, _fake = _make_client(tmp_path)
    with TestClient(app) as client:
        uid = paid_user(app, client, "小明")
        client.headers["X-User"] = uid

        # Browser tab acquires write lock and creates a board with 1 node (rev=1)
        tab_id = "tab-owner-1"
        assert client.post("/api/user/lock", json={"client_id": tab_id, "action": "acquire"}).json()["owner"] is True
        bid = client.post("/api/boards", json={"name": "协同测试", "client_id": tab_id}).json()["id"]
        initial_node = {"id": "n_user", "type": "gen", "position": {"x": 100, "y": 100}, "data": {"prompt": "旧", "model": "", "ratio": "16:9", "size": "1K", "count": 1, "jobs": [], "handled": []}}
        r1 = client.put(f"/api/boards/{bid}", json={"data": {"nodes": [initial_node], "edges": []}, "base_rev": 0, "client_id": tab_id}).json()
        assert r1["rev"] == 1

        # Agent adds a new card concurrently (bumps rev to 2)
        a_res = client.post(f"/api/agent/boards/{bid}/cards", json={
            "cards": [{"id": "n_agent", "type": "gen", "prompt": "Agent新卡", "ratio": "16:9", "size": "1K"}]
        })
        assert a_res.status_code == 200 and a_res.json()["rev"] == 2

        # Browser tab (still at stale base_rev=1!) drags n_user to x=500 and saves -> MUST merge instead of 409!
        moved_node = {**initial_node, "position": {"x": 500, "y": 120}}
        r2 = client.put(f"/api/boards/{bid}", json={"data": {"nodes": [moved_node], "edges": []}, "base_rev": 1, "client_id": tab_id})
        assert r2.status_code == 200, r2.text
        assert r2.json()["merged"] is True and r2.json()["rev"] == 3

        # Verify BOTH user's moved position AND Agent's new card are preserved
        final_board = client.get(f"/api/boards/{bid}").json()["data"]
        by_id = {n["id"]: n for n in final_board["nodes"]}
        assert set(by_id.keys()) == {"n_user", "n_agent"}
        assert by_id["n_user"]["position"]["x"] == 500
        assert by_id["n_agent"]["data"]["prompt"] == "Agent新卡"

        # Genuine conflict from a stale human revision (when another human save happened at rev=3) still returns 409
        r3 = client.put(f"/api/boards/{bid}", json={"data": {"nodes": [moved_node], "edges": []}, "base_rev": 2, "client_id": tab_id})
        assert r3.status_code == 409
