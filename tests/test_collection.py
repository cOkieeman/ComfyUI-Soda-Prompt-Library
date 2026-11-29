import importlib
import json
import math
import sys
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

try:
    from PIL import Image, features
except ImportError:
    Image = features = None

ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType("soda_collection_tested")
package.__path__ = [str(ROOT)]
sys.modules[package.__name__] = package
collect = importlib.import_module("soda_collection_tested.collect")
routes = importlib.import_module("soda_collection_tested.routes")
Library = importlib.import_module("soda_collection_tested.library").Library

api = types.ModuleType("comfy_api.latest")
widget = types.SimpleNamespace(
    Input=lambda name, **options: (name, options),
    Output=lambda name, **options: (name, options),
)
api.io = types.SimpleNamespace(
    ComfyNode=object,
    Schema=lambda **schema: schema,
    NodeOutput=lambda *outputs, ui: (outputs, ui),
    Image=widget,
    String=widget,
    Combo=widget,
    Boolean=widget,
)
api.ui = types.SimpleNamespace(PreviewText=lambda text: text)
with patch.dict(sys.modules, {"comfy_api.latest": api}):
    node_module = importlib.import_module("soda_collection_tested.save_node")

Node = node_module.SodaSaveToLibrary
CATEGORY = next(iter(collect.CATEGORIES))
TEXT = "   Editorial photograph\n\nsoft light with café signage.  \n"


class NodeTests(unittest.TestCase):
    def test_node_schema_and_cache_contract(self):
        schema = Node.define_schema()
        self.assertEqual(
            [name for name, _ in schema["inputs"]],
            ["image", "prompt_text", "title", "category", "target_model", "enable_save"],
        )
        self.assertEqual(
            schema["inputs"][1][1], {"default": "", "multiline": True, "dynamic_prompts": False}
        )
        self.assertEqual(schema["inputs"][4][1]["default"], "all")
        self.assertTrue(schema["inputs"][5][1]["default"])
        self.assertEqual([name for name, _ in schema["outputs"]], ["prompt_text", "status"])
        self.assertTrue(schema["is_output_node"])
        self.assertTrue(schema["not_idempotent"])
        self.assertTrue(math.isnan(Node.fingerprint_inputs()))
        self.assertIs(Node.fingerprint_inputs(enable_save=False), False)

    def test_disabled_node_does_not_touch_library_or_image(self):
        with patch.object(node_module, "get_library") as get_library:
            outputs, ui = Node.execute(None, TEXT, "", CATEGORY, "all", False)
        get_library.assert_not_called()
        self.assertEqual(outputs, (TEXT, "已关闭收藏"))
        self.assertEqual(ui, "已关闭收藏\n\nEditorial photograph\n\nsoft light with café signage.")

    def test_multiple_images_are_rejected_before_saving(self):
        batch = types.SimpleNamespace(ndim=4, shape=(2, 64, 64, 3))
        with (
            patch.object(node_module, "get_library"),
            patch.object(node_module, "save_collection") as save,
        ):
            outputs, status = Node.execute(batch, TEXT, "", CATEGORY, "all", True)
        save.assert_not_called()
        self.assertEqual(outputs[0], TEXT)
        self.assertIn("请只传入一张图片", status)

    def test_node_notifies_only_after_indexing_success(self):
        with (
            patch.object(node_module, "get_library"),
            patch.object(node_module, "_single_image"),
            patch.object(
                node_module,
                "save_collection",
                side_effect=[("abc", True, False), ("def", False, False)],
            ),
            patch.object(node_module, "notify_collection") as notify,
        ):
            first, _ = Node.execute(object(), TEXT, "", CATEGORY, "all", True)
            second, _ = Node.execute(object(), TEXT, "", CATEGORY, "all", True)
        notify.assert_called_once_with("abc")
        self.assertEqual(first, (TEXT, "已收录: abc"))
        self.assertIn("索引刷新失败", second[1])

    def test_updated_collection_status_and_preview(self):
        with (
            patch.object(node_module, "get_library"),
            patch.object(node_module, "_single_image"),
            patch.object(node_module, "save_collection", return_value=("abc", True, True)),
            patch.object(node_module, "notify_collection"),
        ):
            outputs, preview = Node.execute(object(), TEXT, "标题", CATEGORY, "all", True)
        self.assertEqual(outputs[1], "已更新现有收藏: abc")
        self.assertIn("已更新现有收藏: abc", preview)
        self.assertIn("Editorial photograph", preview)


class CollectionFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old_path = self.root / "old" / "old.json"
        self.old_path.parent.mkdir()
        self.write_family(self.old_path, "old", "old", "旧素材", "old prompt")
        self.collection_path = self.root / "collection" / "library"
        self.previews = self.root / "collection" / "previews"
        self.source = {
            "id": "user_collected",
            "label": "我的灵感收藏",
            "kind": "content",
            "directory": str(self.collection_path),
            "preview_directory": str(self.previews),
        }
        self.config = {
            "aaalice_db": "",
            "json_sources": [{"id": "old", "directory": str(self.old_path.parent)}, self.source],
        }
        self.write_config()
        self.library = Library(self.root, self.root)

    def write_config(self):
        (self.root / "config.json").write_text(json.dumps(self.config), encoding="utf-8")

    @staticmethod
    def write_family(path, entry_id, family, category, text):
        path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "family": family,
                    "label": category,
                    "entries": [
                        {
                            "id": entry_id,
                            "text": text,
                            "preview": f"{entry_id}.webp",
                            "models": {"anima": "verified"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )


class CollectionIndexTests(CollectionFixture):
    def test_source_only_refresh_preserves_old_pool_and_revision(self):
        old = self.library.query({})
        self.assertEqual(old["sources"][-1]["status"], "unavailable")
        self.collection_path.mkdir(parents=True)
        self.previews.mkdir()
        (self.previews / "new.webp").write_bytes(b"preview")
        self.write_family(
            self.collection_path / "editorial.json", "new", "collected/editorial", CATEGORY, TEXT
        )
        with patch.object(self.library, "load_json", wraps=self.library.load_json) as load:
            self.assertTrue(self.library.refresh_collection(self.source, "user_collected:new"))
            self.library._checked = 0
            new = self.library.query({})
            scoped = self.library.query({"source": "user_collected", "target_model": "anima"})
        load.assert_called_once()
        self.assertEqual(load.call_args.args[0]["id"], "user_collected")
        self.assertEqual(new["entries"], old["entries"])
        self.assertEqual(new["facets"], old["facets"])
        self.assertEqual(new["revision"], old["revision"])
        self.assertEqual(new["sources"][-1]["count"], 1)
        self.assertFalse(
            self.library.query({"source": "user_collected", "target_model": "moss"})["entries"]
        )
        self.assertEqual(scoped["facets"]["category"], {CATEGORY: 1})
        self.assertTrue(scoped["entries"][0]["has_preview"])
        self.assertEqual(self.library.entry("user_collected:new")["text"], TEXT)
        self.assertEqual(self.library.image("user_collected:new")[1], "image/webp")

    def test_collection_refresh_does_not_hide_pending_legacy_update(self):
        self.library.query({})
        self.write_family(self.old_path, "old", "old", "旧素材", "a changed legacy prompt")
        self.collection_path.mkdir(parents=True)
        self.write_family(
            self.collection_path / "editorial.json", "new", "collected/editorial", CATEGORY, TEXT
        )
        self.library.refresh_collection(self.source, "user_collected:new")
        self.library._checked = 0
        self.assertEqual(self.library.entry("old:old")["text"], "a changed legacy prompt")
        self.assertTrue(self.library.query({"source": "user_collected"})["entries"])


@unittest.skipUnless(features and features.check("webp"), "requires ComfyUI's Pillow with WebP")
class CollectionWriteTests(CollectionFixture):
    def save(self, text=TEXT, title="", target="all"):
        return collect.save_collection(
            self.library,
            Image.new("RGBA", (256, 384), (32, 91, 80, 130)),
            text,
            title,
            CATEGORY,
            target,
        )

    def test_cold_save_writes_real_webp_and_preserves_exact_prompt(self):
        old_bytes = self.old_path.read_bytes()
        entry_id, indexed, updated = self.save()
        self.assertRegex(entry_id, r"^collected_\d{8}_\d{6}_\d{6}_[0-9a-f]{8}$")
        self.assertTrue(indexed)
        self.assertFalse(updated)
        self.assertIsNone(self.library._signature)
        key = f"user_collected:{entry_id}"
        data = json.loads((self.collection_path / "editorial.json").read_text(encoding="utf-8"))
        self.assertEqual(
            (data["schema"], data["family"], data["label"]), (1, "collected/editorial", CATEGORY)
        )
        row = data["entries"][0]
        self.assertTrue(row["title"].startswith(CATEGORY + " "))
        self.assertEqual(row["text"], TEXT)
        self.assertEqual(row["models"], dict.fromkeys(["anima", "moss", "krea2"], "verified"))
        self.assertEqual(self.library.entry(key)["text"], TEXT)
        image_path, _ = self.library.image(key)
        with Image.open(image_path) as image:
            self.assertEqual((image.format, image.mode, image.size), ("WEBP", "RGB", (512, 768)))
        self.assertEqual(self.old_path.read_bytes(), old_bytes)

    def test_json_commit_failure_preserves_existing_family_and_cleans_preview(self):
        existing_id, _, _ = self.save(title="旧标题", target="anima")
        path = self.collection_path / "editorial.json"
        previous_bytes = path.read_bytes()
        original_replace = collect.os.replace

        def replace(source, destination):
            if destination == path:
                raise OSError("test JSON replacement failure")
            return original_replace(source, destination)

        with patch.object(collect.os, "replace", side_effect=replace), self.assertRaises(OSError):
            self.save(title="失败条目")
        self.assertEqual(path.read_bytes(), previous_bytes)
        self.assertEqual(list(self.previews.iterdir()), [self.previews / f"{existing_id}.webp"])
        self.assertEqual(list(self.collection_path.iterdir()), [path])
        self.assertEqual(
            self.library.entry(f"user_collected:{existing_id}")["models"], {"anima": "verified"}
        )

    def test_duplicate_updates_metadata_without_new_preview(self):
        first_id, _, first_updated = self.save(title="旧标题", target="anima")
        second_id, indexed, second_updated = self.save(title="新标题", target="moss")
        self.assertEqual(second_id, first_id)
        self.assertTrue(indexed)
        self.assertFalse(first_updated)
        self.assertTrue(second_updated)
        self.assertEqual([path.name for path in self.previews.iterdir()], [f"{first_id}.webp"])
        data = json.loads((self.collection_path / "editorial.json").read_text(encoding="utf-8"))
        self.assertEqual(data["entries"][0]["title"], "新标题")
        self.assertEqual(data["entries"][0]["models"], {"moss": "verified"})

    def test_duplicate_can_move_to_another_category(self):
        entry_id, _, _ = self.save(title="旧标题", target="anima")
        moved_id, indexed, updated = collect.save_collection(
            self.library,
            Image.new("RGBA", (256, 384), (32, 91, 80, 130)),
            TEXT,
            "移动后",
            "极简壁纸/留白",
            "all",
        )
        self.assertEqual(moved_id, entry_id)
        self.assertTrue(indexed)
        self.assertTrue(updated)
        old = json.loads((self.collection_path / "editorial.json").read_text(encoding="utf-8"))
        new = json.loads((self.collection_path / "wallpaper.json").read_text(encoding="utf-8"))
        self.assertFalse(old["entries"])
        self.assertEqual(new["family"], "collected/wallpaper")
        self.assertEqual(new["entries"][0]["title"], "移动后")
        self.assertEqual(new["entries"][0]["preview"], f"{entry_id}.webp")

    def test_concurrent_runs_keep_all_entries_and_newest_first(self):
        with ThreadPoolExecutor(max_workers=3) as workers:
            results = list(
                workers.map(
                    lambda title: self.save(text=f"{TEXT}{title}", title=title), ("A", "B", "C")
                )
            )
        self.assertTrue(all(indexed for _, indexed, _ in results))
        ids = [entry_id for entry_id, _, _ in results]
        self.assertEqual(len(set(ids)), 3)
        result = self.library.query({"source": "user_collected"})
        self.assertEqual([e["id"] for e in result["entries"]], sorted(ids, reverse=True))

    def test_blank_and_overlapping_source_never_create_a_collection(self):
        with self.assertRaisesRegex(ValueError, "为空"):
            self.save(text=" \n ")
        self.config["json_sources"][0]["directory"] = str(self.collection_path.parent)
        self.write_config()
        with self.assertRaisesRegex(ValueError, "重叠"):
            self.save()
        self.assertFalse(self.collection_path.parent.exists())
