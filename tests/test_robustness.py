"""Stale-tab saves, jobs surviving a restart, upload limits."""
from fastapi.testclient import TestClient

from fake_gateway import FakeGateway, make_app, paid_user, png, wait_job


def test_stale_tab_cannot_overwrite_a_newer_save(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        bid = client.post("/api/boards", json={"name": "b"}).json()["id"]
        rev0 = client.get(f"/api/boards/{bid}").json()["rev"]
        first = client.put(f"/api/boards/{bid}", json={"data": {"nodes": [{"id": "a"}]}, "base_rev": rev0}).json()
        assert first["rev"] == rev0 + 1
        # a second tab that still holds rev0 is refused and its data is not stored
        stale = client.put(f"/api/boards/{bid}", json={"data": {"nodes": [{"id": "b"}]}, "base_rev": rev0})
        assert stale.status_code == 409
        assert client.get(f"/api/boards/{bid}").json()["data"]["nodes"] == [{"id": "a"}]
        # renaming does not count as a data change; saving with the current revision works
        assert client.put(f"/api/boards/{bid}", json={"name": "新名字"}).status_code == 200
        ok = client.put(f"/api/boards/{bid}", json={"data": {"nodes": []}, "base_rev": first["rev"]})
        assert ok.status_code == 200 and ok.json()["rev"] == first["rev"] + 1
        assert client.put("/api/boards/nope", json={"data": {}, "base_rev": 0}).status_code == 404


def test_board_list_thumbs_follow_saved_images(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        asset = client.post("/api/assets", content=png()).json()["id"]
        bid = client.post("/api/boards", json={"name": "b"}).json()["id"]
        node = {"id": "i", "type": "image", "data": {"assetId": asset}}
        client.put(f"/api/boards/{bid}", json={"data": {"nodes": [node]}})
        assert client.get("/api/boards").json()["boards"][0]["thumbs"] == [asset]


def _unfinished_job(app, uid, with_task):
    cloud = {"kind": "image", "provider": "flow", "model": "Nano Banana 2.1", "ratio": "16:9", "resolution": "1K", "quality": "", "refs": []}
    extra = {"cloud": cloud, **({"cloud_task": "t1"} if with_task else {})}
    app.state.store.create_job({"id": "a" * 16, "user": uid, "model": "cloud:flow:Nano Banana 2.1", "prompt": "p", "extra": extra})
    app.state.store.update_job("a" * 16, status="running", started=1.0)


def test_job_with_a_gateway_task_resumes_after_restart(tmp_path):
    app, fake = make_app(tmp_path)
    uid = app.state.store.create_user("小明")["id"]
    fake.kinds["t1"] = "image"
    _unfinished_job(app, uid, True)
    with TestClient(app) as client:
        client.headers["X-User"] = uid
        job = wait_job(client, "a" * 16)
        assert job["status"] == "done" and job["result_asset"]
    assert fake.submitted == []          # nothing was submitted a second time


def test_job_that_never_reached_the_gateway_fails_after_restart(tmp_path):
    app, fake = make_app(tmp_path)
    uid = app.state.store.create_user("小明")["id"]
    _unfinished_job(app, uid, False)
    with TestClient(app):
        pass
    job = app.state.store.get_job("a" * 16)
    assert job["status"] == "failed" and "中断" in job["error"]


def test_shutdown_leaves_running_jobs_for_the_next_start(tmp_path):
    fake = FakeGateway()
    fake.hold = True
    app, _ = make_app(tmp_path, fake)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        job_id = client.post("/api/jobs", json={"model": "flow:Nano Banana 2.1", "prompt": "x"}).json()["jobs"][0]
        for _ in range(100):
            if app.state.store.get_job(job_id)["extra"].get("cloud_task"):
                break
            import time
            time.sleep(0.05)
    job = app.state.store.get_job(job_id)
    assert job["status"] == "running" and fake.cancelled == []      # not cancelled by the shutdown
    fake.hold = False
    app2, _ = make_app(tmp_path, fake)
    with TestClient(app2) as client:
        client.headers["X-User"] = job["user"]
        assert wait_job(client, job_id)["status"] == "done"


def test_oversized_upload_is_refused(tmp_path):
    app, _ = make_app(tmp_path, max_upload_bytes=1000)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        res = client.post("/api/assets", content=b"x" * 5000)
        assert res.status_code == 400 and "太大" in res.json()["error"]


def test_user_lock_first_writer_second_guest_and_takeover(tmp_path):
    app, _ = make_app(tmp_path)
    locks = app.state.user_locks
    # Different IPs: first IP owns write access, second IP is guest read-only until takeover or release
    r1 = locks.acquire("u1", "tab-a", "192.168.1.10")
    assert r1 == {"owner": True, "locked": False, "holder_ip": "192.168.1.10"}
    r2 = locks.acquire("u1", "tab-b", "192.168.1.20")
    assert r2 == {"owner": False, "locked": True, "holder_ip": "192.168.1.10"}
    assert locks.is_locked_by_other("u1", "tab-b", "192.168.1.20") is True
    # Another tab from the SAME IP shares ownership (even with a different client_id)
    r3 = locks.acquire("u1", "tab-c", "192.168.1.10")
    assert r3 == {"owner": True, "locked": False, "holder_ip": "192.168.1.10"}
    assert locks.is_locked_by_other("u1", "tab-c", "192.168.1.10") is False
    # Closing one tab on the owning IP keeps the lock while the second tab is still active
    rel1 = locks.release("u1", "tab-a", "192.168.1.10")
    assert rel1 == {"owner": True, "locked": False, "holder_ip": "192.168.1.10"}
    assert locks.is_locked_by_other("u1", "tab-b", "192.168.1.20") is True
    # Guest IP takes over
    tk = locks.acquire("u1", "tab-b", "192.168.1.20", force=True)
    assert tk == {"owner": True, "locked": False, "holder_ip": "192.168.1.20"}
    hb_old = locks.heartbeat("u1", "tab-c", "192.168.1.10")
    assert hb_old == {"owner": False, "locked": True, "holder_ip": "192.168.1.20"}
    # Last tab on new owning IP releases -> lock is free
    rel2 = locks.release("u1", "tab-b", "192.168.1.20")
    assert rel2 == {"owner": False, "locked": False, "holder_ip": ""}
    assert locks.online_map() == {}

    # HTTP API: two tabs from the same IP both stay writable and /api/users marks holder_is_self=True
    with TestClient(app) as client:
        uid = paid_user(app, client, "小明")
        client.headers["X-User"] = uid
        bid1 = client.post("/api/boards", json={"name": "b1"}).json()["id"]
        bid2 = client.post("/api/boards", json={"name": "b2"}).json()["id"]
        a1 = client.post("/api/user/lock", json={"client_id": "tab-1", "action": "acquire"}).json()
        assert a1["owner"] is True and a1["locked"] is False
        a2 = client.post("/api/user/lock", json={"client_id": "tab-2", "action": "acquire"}).json()
        assert a2["owner"] is True and a2["locked"] is False
        users = client.get("/api/users").json()["users"]
        assert any(u["id"] == uid and u["online"] is True and u["holder_is_self"] is True for u in users)
        assert client.put(f"/api/boards/{bid1}", json={"data": {"nodes": [{"id": "n1"}]}, "base_rev": 0, "client_id": "tab-1"}).status_code == 200
        assert client.put(f"/api/boards/{bid2}", json={"data": {"nodes": [{"id": "n2"}]}, "base_rev": 0, "client_id": "tab-2"}).status_code == 200
        # Heartbeat with board_id returns updated rev
        hb2 = client.post("/api/user/lock", json={"client_id": "tab-2", "action": "heartbeat", "board_id": bid1}).json()
        assert hb2["owner"] is True and hb2["rev"] == 1
        # Releasing tab-1 keeps lock alive for tab-2
        r_one = client.post("/api/user/lock", json={"client_id": "tab-1", "action": "release"}).json()
        assert r_one["owner"] is True and r_one["locked"] is False
        r_two = client.post("/api/user/lock", json={"client_id": "tab-2", "action": "release"}).json()
        assert r_two["owner"] is False and r_two["locked"] is False
        users = client.get("/api/users").json()["users"]
        assert any(u["id"] == uid and u["online"] is False for u in users)


def test_user_lock_never_expires_on_idle(tmp_path):
    app, _ = make_app(tmp_path)
    locks = app.state.user_locks
    r1 = locks.acquire("u1", "owner-tab", "192.168.1.10")
    assert r1["owner"] is True and r1["locked"] is False
    # even without heartbeats, another IP calling acquire cannot steal the lock
    r2 = locks.acquire("u1", "guest-tab", "192.168.1.99")
    assert r2["owner"] is False and r2["locked"] is True
    # owner IP still retains ownership on heartbeat
    hb1 = locks.heartbeat("u1", "owner-tab", "192.168.1.10")
    assert hb1["owner"] is True and hb1["locked"] is False


def test_library_returns_generation_params_and_refs(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        ref_id = client.post("/api/assets", content=png(size=(64, 48))).json()["id"]
        job_id = client.post("/api/jobs", json={
            "model": "flow:Nano Banana 2.1",
            "prompt": "a cat on a desk <Picture 1>",
            "ratio": "16:9",
            "size": "2K",
            "refs": [ref_id],
        }).json()["jobs"][0]
        job = wait_job(client, job_id)
        assert job["status"] == "done" and job["result_asset"]
        lib = client.get("/api/library").json()
        gen = [g for g in lib["generated"] if g["asset"] == job["result_asset"]]
        assert len(gen) == 1
        item = gen[0]
        assert item["prompt"] == "a cat on a desk <Picture 1>"
        assert item["ratio"] == "16:9"
        assert item["size"] == "2K"
        assert item["refs"] == [ref_id]
        assert item["ref_metas"] == [{"assetId": ref_id, "w": 64, "h": 48}]


def test_deleted_board_image_stays_in_library_and_bubbles_to_top(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        a1 = client.post("/api/assets", content=png(color=(10, 20, 30), size=(32, 32))).json()["id"]
        a2 = client.post("/api/assets", content=png(color=(40, 50, 60), size=(32, 32))).json()["id"]
        bid = client.post("/api/boards", json={"name": "b"}).json()["id"]
        # place both uploaded images on the board
        client.put(f"/api/boards/{bid}", json={"data": {"nodes": [
            {"id": "n1", "type": "image", "data": {"assetId": a1}},
            {"id": "n2", "type": "image", "data": {"assetId": a2}},
        ]}})
        # delete the older one (a1) from the board
        client.put(f"/api/boards/{bid}", json={"data": {"nodes": [
            {"id": "n2", "type": "image", "data": {"assetId": a2}},
        ]}})
        up = client.get("/api/library").json()["uploaded"]
        assert len(up) == 2
        assert up[0]["asset"] == a1 and up[0]["deleted_at"] is not None
        assert up[1]["asset"] == a2 and up[1]["deleted_at"] is None


def test_deleted_audio_appears_at_top_of_library(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        # upload a minimal WAV file and place it on a board, then delete it
        wav = b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
        aud = client.post("/api/audio/upload", content=wav, headers={"X-File-Name": "clip.wav"}).json()["id"]
        bid = client.post("/api/boards", json={"name": "b"}).json()["id"]
        client.put(f"/api/boards/{bid}", json={"data": {"nodes": [
            {"id": "aud_1", "type": "audio", "data": {"assetId": aud}},
        ]}})
        client.put(f"/api/boards/{bid}", json={"data": {"nodes": []}})
        up = client.get("/api/library").json()["uploaded"]
        assert len(up) == 1
        assert up[0]["asset"] == aud and up[0]["kind"] == "audio" and up[0]["deleted_at"] is not None


def test_library_batch_delete_skips_in_use_and_removes_unused(tmp_path):
    app, _ = make_app(tmp_path)
    with TestClient(app) as client:
        client.headers["X-User"] = paid_user(app, client, "小明")
        a_keep = client.post("/api/assets", content=png(color=(1, 2, 3), size=(32, 32))).json()["id"]
        a_del = client.post("/api/assets", content=png(color=(4, 5, 6), size=(32, 32))).json()["id"]
        bid = client.post("/api/boards", json={"name": "b"}).json()["id"]
        # put a_keep on the board, leave a_del off the board
        client.put(f"/api/boards/{bid}", json={"data": {"nodes": [
            {"id": "n1", "type": "image", "data": {"assetId": a_keep}},
        ]}})
        lib = client.get("/api/library").json()["uploaded"]
        by_id = {x["asset"]: x for x in lib}
        assert by_id[a_keep]["in_use"] is True
        assert by_id[a_del]["in_use"] is False
        # batch delete both: a_keep is safely skipped, a_del is deleted from library & disk
        res = client.post("/api/library/delete", json={"assets": [a_keep, a_del]}).json()
        assert res["deleted"] == 1 and res["skipped"] == 1 and res["skipped_ids"] == [a_keep]
        assert res["freed_bytes"] > 0
        lib2 = client.get("/api/library").json()["uploaded"]
        assert [x["asset"] for x in lib2] == [a_keep]
        assert not (app.state.settings.assets_dir / a_del).exists()
        assert (app.state.settings.assets_dir / a_keep).exists()
