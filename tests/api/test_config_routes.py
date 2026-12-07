"""配置 API 端点的集成测试"""

import asyncio
from typing import TYPE_CHECKING

import pytest

from amane.config import HotSettings
from amane.db.models import Metadata
from amane.organize import resolve_paths
from amane.parsing import Mosaic, parse_file_info
from tests.api.conftest import hot_for_tests

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI
    from httpx2 import AsyncClient


class TestConfigHttp:
    @pytest.mark.asyncio(loop_scope="function")
    async def test_filename_markers_hot_update(self, client: AsyncClient, app: FastAPI, safe_path: Path) -> None:
        repo = app.state.runtime.repo
        library = await repo.create_library(name="markers", path=str(safe_path))
        assert library.id is not None
        response = await client.patch(
            "config", json={"parsing": {"cracked_suffixes": ["-xyz"], "cracked_display_name": "破解"}}
        )
        assert response.status_code == 200
        assert response.json()["parsing"]["cracked_suffixes"] == ["XYZ"]
        media = await repo.create_media_file(library.id, path="MIDV-123-XYZ.mp4")
        assert media.mosaic is Mosaic.CRACKED
        library.video_template = "{number}[-{MOSAIC?}].{ext}"
        paths = resolve_paths(
            library,
            Metadata(number="MIDV-123"),
            ext="mp4",
            file_info=parse_file_info(media.path, marker_rules=repo.marker_rules()),
            marker_rules=repo.marker_rules(),
        )
        assert paths.video.name == "MIDV-123-破解.mp4"
        assert [item.id for item in await repo.list_media_files(mosaic=Mosaic.CRACKED)] == [media.id]
        before = (await client.get("config")).json()
        invalid = await client.patch("config", json={"parsing": {"cracked_suffixes": [".*"]}})
        assert invalid.status_code == 422
        assert "cracked_suffixes" in invalid.json()["detail"]
        assert (await client.get("config")).json() == before
        invalid = await client.patch("config", json={"parsing": {"cracked_display_name": []}})
        assert invalid.status_code == 422
        assert "cracked_display_name" in invalid.json()["detail"]
        response = await client.patch("config", json={"parsing": {"cracked_suffixes": []}})
        assert response.status_code == 200
        assert (await repo.create_media_file(library.id, path="MIDV-456-XYZ.mp4")).mosaic is None
        current = await repo.get_media_file(media.id)
        assert current is not None and current.mosaic is Mosaic.CRACKED

    @pytest.mark.asyncio(loop_scope="function")
    async def test_get_patch_schema(self, client: AsyncClient):
        resp = await client.get("config")
        assert resp.status_code == 200
        assert HotSettings.model_validate(resp.json()) == hot_for_tests()
        data = resp.json()
        assert isinstance(data["scraping"]["download_resources"], list)
        assert isinstance(data["worker"]["concurrency"], int)
        assert isinstance(data["worker"]["poll_interval"], float)

        schema = await client.get("config/schema")
        assert schema.status_code == 200
        assert schema.json()["type"] == "object"
        assert "properties" in schema.json()

        empty = await client.patch("config", json={})
        assert empty.status_code == 200
        assert HotSettings.model_validate(empty.json()) == hot_for_tests()
        assert (await client.patch("config", json={"worker": {"concurrency": 999}})).status_code == 422

        patched = await client.patch(
            "config",
            json={
                "network": {"proxy": "http://new"},
                "worker": {"concurrency": 8},
                "scraping": {
                    "crop_poster": False,
                    "field_priority": {"actors": ["javdb", "theporndb"]},
                    "field_blacklist": {"title": ["javbus"]},
                },
            },
        )
        assert patched.status_code == 200
        body = patched.json()
        assert body["worker"]["concurrency"] == 8
        assert body["scraping"]["crop_poster"] is False
        assert body["scraping"]["field_priority"]["actors"] == ["javdb", "theporndb"]
        assert body["scraping"]["field_blacklist"]["title"] == ["javbus"]

        await client.patch("config", json={"network": {"proxy": "socks5://test"}})
        got = await client.get("config")
        assert got.json()["network"]["proxy"] == "socks5://test"
        assert got.json()["worker"]["concurrency"] == 8

    @pytest.mark.asyncio(loop_scope="function")
    async def test_feature_tag_name_normalized(self, client: AsyncClient):
        """功能标签名去掉首尾空白; 空名不能表达「关闭」, 直接拒绝."""
        default = await client.get("config")
        assert default.json()["feature_tags"]["favorite"] == "收藏"

        patched = await client.patch("config", json={"feature_tags": {"favorite": "  红心 "}})
        assert patched.status_code == 200
        assert patched.json()["feature_tags"]["favorite"] == "红心"

        for bad in ("", "   ", "\t"):
            assert (await client.patch("config", json={"feature_tags": {"favorite": bad}})).status_code == 422


class TestConfigRebuild:
    """PUT /config 触发 runtime rebuild + event broadcast"""

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_triggers_worker_rebuild(self, client: AsyncClient, app):
        old_concurrency = app.state.runtime.worker._concurrency

        resp = await client.patch("config", json={"worker": {"concurrency": 3}})
        assert resp.status_code == 200
        assert resp.json()["worker"]["concurrency"] == 3

        new_concurrency = app.state.runtime.worker._concurrency
        assert new_concurrency == 3
        assert new_concurrency != old_concurrency

    @pytest.mark.asyncio(loop_scope="function")
    async def test_update_preserves_worker_functionality(self, client: AsyncClient, safe_path):
        scan_dir = safe_path / "after-rebuild"
        scan_dir.mkdir()

        await client.patch("config", json={"worker": {"concurrency": 5}})

        lib = (await client.post("libraries", json={"path": str(scan_dir)})).json()
        resp = await client.post("tasks", json={"type": "refresh", "library_id": lib["id"]})
        task_id = resp.json()["id"]

        for _ in range(40):
            check = await client.get(f"tasks/{task_id}")
            if check.json()["status"] in ("done", "failed"):
                break
            await asyncio.sleep(0.05)

        final = await client.get(f"tasks/{task_id}")
        assert final.json()["status"] == "done"

    @pytest.mark.asyncio(loop_scope="function")
    async def test_r18_dsn_change_rebuilds_read_engine(self, client: AsyncClient, app):
        runtime = app.state.runtime
        assert runtime.r18_db is None

        resp = await client.patch(
            "config", json={"r18": {"dsn": "postgresql://u:p@127.0.0.1:5432/postgres", "db_name": "r18dev"}}
        )
        assert resp.status_code == 200

        assert runtime.r18_db is not None
        assert runtime.r18_handle is not None
        assert runtime.r18_handle.engine is runtime.r18_db
        crawler = await runtime.factory.get("r18dev")
        assert crawler is not None
        assert crawler._db is runtime.r18_db

    @pytest.mark.asyncio(loop_scope="function")
    async def test_browser_change_rebuilds_pool_and_unrelated_change_keeps_it(self, client: AsyncClient, app):
        runtime = app.state.runtime
        pool = runtime.browser
        assert pool is not None

        resp = await client.patch("config", json={"network": {"browser": {"backend": "solver"}}})
        assert resp.status_code == 200

        rebuilt = runtime.browser
        assert rebuilt is not None
        assert rebuilt is not pool

        # 旧池随使用它的退役 worker 排空后关闭
        await asyncio.gather(*list(runtime._retire_tasks), return_exceptions=True)
        assert pool._closed is True

        resp = await client.patch("config", json={"worker": {"concurrency": 4}})
        assert resp.status_code == 200
        assert runtime.browser is rebuilt
        assert rebuilt._closed is False
