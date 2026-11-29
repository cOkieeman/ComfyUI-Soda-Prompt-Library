import importlib
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType("soda_reverse_tested")
package.__path__ = [str(ROOT)]
api = types.ModuleType("comfy_api.latest")
api.io = types.SimpleNamespace(
    ComfyNode=object,
    NodeOutput=lambda text, ui=None: (text,),
    Schema=lambda **fields: fields,
    Image=types.SimpleNamespace(Input=lambda key: (key, {})),
    String=types.SimpleNamespace(
        Input=lambda key, **details: (key, details),
        Output=lambda key, **details: (key, details),
    ),
)
api.ui = types.SimpleNamespace(PreviewText=lambda text: text)
with patch.dict(sys.modules, {package.__name__: package, "comfy_api.latest": api}):
    node = importlib.import_module("soda_reverse_tested.reverse_node")
    worker = importlib.import_module("soda_reverse_tested.reverse_worker")

GOLDEN = (
    "Analyze this image as an editorial art director and output ONE clean English prompt (60-90 words) "
    "structured strictly in this order: [1. Layout/Composition & framing, e.g. magazine cover typography, "
    "minimalist negative space wallpaper, low-angle shot], [2. Subject appearance: hair color/style, eye "
    "color, expression], [3. Outfit fabric, tailoring, color palette, accessories], [4. Clean hand-safe pose], "
    "[5. Background environment + exact lighting direction & color contrast]. Focus on aesthetic design, "
    "textures, and lighting. Avoid mundane filler words, watermarks, or awkward finger descriptions. "
    "Output ONLY the prompt text."
)
BODY = (
    "A quiet editorial portrait uses generous negative space above the subject, framed from a low angle. "
    "Her hair is soft brown, with clear green eyes and a composed expression. A tailored wool coat in "
    "charcoal layers over a cream silk blouse. Her hands rest gently together at the waist. A pale studio "
    "wall catches warm sidelight, while the far edge falls into cool blue shadow."
)
IMAGE = "data:image/png;base64,example"


class WorkerTests(unittest.TestCase):
    def test_golden_text_keeps_system_role_after_retry(self):
        model = Mock()
        model.create_chat_completion.side_effect = [
            {
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "<think>private</think>"}}
                ]
            },
            {"choices": [{"finish_reason": "stop", "message": {"content": BODY}}]},
        ]

        result = worker.generate_prompt(
            model, {"system_prompt": GOLDEN, "image": IMAGE, "max_tokens": 1024, "seed": 42}
        )

        self.assertEqual(result, BODY)
        self.assertEqual(model.create_chat_completion.call_count, 2)
        for call in model.create_chat_completion.call_args_list:
            system, user = call.kwargs["messages"]
            self.assertEqual(system, {"role": "system", "content": GOLDEN})
            self.assertEqual(user["role"], "user")
            self.assertEqual(
                user["content"][-1], {"type": "image_url", "image_url": {"url": IMAGE}}
            )

    def test_rejects_short_long_and_non_prompt(self):
        for value in (
            " ".join(["editorial"] * 59),
            " ".join(["editorial"] * 91),
            "Prompt: " + BODY,
            "<think>private</think> " + BODY,
            "1. " + BODY,
            "反推结果 " + BODY,
            {"text": BODY},
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                worker.validate_prompt(value)

    def test_truncated_and_invalid_replies_cannot_be_saved(self):
        model = Mock()
        model.create_chat_completion.side_effect = [
            {"choices": [{"finish_reason": "length", "message": {"content": BODY}}]},
            {"choices": [{"finish_reason": "stop", "message": {"content": "Error: " + BODY}}]},
        ]
        with self.assertRaises(ValueError):
            worker.generate_prompt(
                model, {"system_prompt": GOLDEN, "image": IMAGE, "max_tokens": 1024, "seed": 42}
            )


class EditorialNodeTests(unittest.IsolatedAsyncioTestCase):
    def test_schema_is_two_inputs_and_exact_default(self):
        schema = node.SodaEditorialReversePrompt.define_schema()
        self.assertEqual([key for key, _ in schema["inputs"]], ["image", "system_prompt"])
        self.assertEqual(schema["inputs"][1][1]["default"], GOLDEN)
        self.assertFalse(schema["inputs"][1][1]["dynamic_prompts"])
        self.assertEqual(schema["outputs"][0][0], "prompt_text")

    async def test_only_a_valid_result_leaves_the_node(self):
        run = AsyncMock(return_value=BODY)
        with (
            patch.object(node, "load_config", return_value={"device": "cuda"}),
            patch.object(node, "encode_image", return_value=IMAGE),
            patch.object(node, "run_worker", run),
        ):
            result = await node.SodaEditorialReversePrompt.execute(object(), GOLDEN)
        self.assertEqual(result, (BODY,))
        run.assert_awaited_once_with({"device": "cuda", "image": IMAGE, "system_prompt": GOLDEN})

    def test_reads_existing_config_and_rejects_broken_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            model = root / "model.gguf"
            projection = root / "mmproj.gguf"
            model.write_bytes(b"GGUF")
            projection.write_bytes(b"GGUF")
            runtime = root / "runtime"
            (runtime / "llama_cpp").mkdir(parents=True)
            (runtime / "llama_cpp" / "__init__.py").touch()
            config = root / "local_vlm.json"
            config.write_text(
                json.dumps(
                    {
                        "model_path": str(model),
                        "mmproj_path": str(projection),
                        "runtime_directory": str(runtime),
                        "device": "cuda",
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(node, "config_path", return_value=config):
                self.assertEqual(node.load_config()["device"], "cuda")
                projection.write_bytes(b"invalid")
                with self.assertRaisesRegex(ValueError, "GGUF"):
                    node.load_config()

    def test_rejects_an_image_batch_without_loading_pixels(self):
        batch = types.SimpleNamespace(shape=(2, 8, 8, 3))
        with self.assertRaisesRegex(ValueError, "一张"):
            node.encode_image(batch)


if __name__ == "__main__":
    unittest.main()
