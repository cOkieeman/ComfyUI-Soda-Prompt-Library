"""Three-node gallery workflows can caption one image with the local Qwen runtime."""

import asyncio
import hashlib
import io as byte_io
import json
import subprocess
import sys
import tempfile
from base64 import b64encode
from pathlib import Path

from comfy_api.latest import io, ui

from .reverse_worker import validate_prompt

GOLDEN_SYSTEM_PROMPT = (
    "Analyze this image as an editorial art director and output ONE clean English prompt "
    "(60-90 words) structured strictly in this order: [1. Layout/Composition & framing, "
    "e.g. magazine cover typography, minimalist negative space wallpaper, low-angle shot], "
    "[2. Subject appearance: hair color/style, eye color, expression], "
    "[3. Outfit fabric, tailoring, color palette, accessories], [4. Clean hand-safe pose], "
    "[5. Background environment + exact lighting direction & color contrast]. "
    "Focus on aesthetic design, textures, and lighting. Avoid mundane filler words, "
    "watermarks, or awkward finger descriptions. Output ONLY the prompt text."
)
TIMEOUT_SECONDS = 180


def config_path() -> Path:
    import folder_paths

    return Path(folder_paths.get_user_directory()) / "soda_prompt_workflow" / "local_vlm.json"


def load_config() -> dict:
    try:
        local = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RuntimeError(
            "无法读取本地 Qwen 配置，请先在 Soda 提示词工作流中设置本地反推。"
        ) from error
    if not isinstance(local, dict):
        raise ValueError("本地 Qwen 配置必须是 JSON 对象。")

    settings = {}
    for key, label in (("model_path", "主模型"), ("mmproj_path", "视觉投影")):
        value = local.get(key)
        path = Path(value) if isinstance(value, str) else Path()
        if not path.is_absolute() or path.suffix.lower() != ".gguf" or not path.is_file():
            raise ValueError(f"请在本地 Qwen 配置中选择已有的{label} GGUF 文件。")
        with path.open("rb") as stream:
            if stream.read(4) != b"GGUF":
                raise ValueError(f"本地 Qwen 的{label}文件缺少 GGUF 文件头。")
        settings[key] = str(path)

    value = local.get("runtime_directory")
    runtime = Path(value) if isinstance(value, str) else Path()
    if not runtime.is_absolute() or not (runtime / "llama_cpp" / "__init__.py").is_file():
        raise ValueError("请在本地 Qwen 配置中选择支持 Qwen3.5 的独立运行库。")
    settings["runtime_directory"] = str(runtime)
    settings["device"] = local.get("device", "auto")
    if settings["device"] not in ("auto", "cuda", "cpu"):
        raise ValueError("本地 Qwen 的设备设置应为 auto、cuda 或 cpu。")
    for key, default, minimum, maximum in (
        ("context_size", 4096, 2048, 16384),
        ("max_tokens", 1024, 128, 4096),
        ("seed", 42, 0, 2147483647),
    ):
        value = local.get(key, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"本地 Qwen 参数超出范围：{key}。")
        settings[key] = value
    if settings["max_tokens"] >= settings["context_size"]:
        raise ValueError("本地 Qwen 的输出 token 上限需要小于上下文长度。")
    return settings


def encode_image(image) -> str:
    shape = getattr(image, "shape", ())
    if len(shape) != 4 or shape[0] != 1 or not all(shape[1:3]) or shape[3] not in (1, 3, 4):
        raise ValueError("Soda 灵感反推一次只接收一张图片。")

    import numpy as np
    from PIL import Image

    pixels = image.detach().cpu().float().numpy()
    if not np.isfinite(pixels).all():
        raise ValueError("反推图片包含无效像素。")
    pixels = (np.clip(pixels[0], 0, 1) * 255).round().astype(np.uint8)
    if pixels.shape[-1] == 1:
        pixels = pixels[:, :, 0]
    thumbnail = Image.fromarray(pixels).convert("RGB")
    thumbnail.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    with byte_io.BytesIO() as encoded:
        thumbnail.save(encoded, format="PNG")
        return "data:image/png;base64," + b64encode(encoded.getvalue()).decode("ascii")


async def run_worker(request: dict) -> str:
    from comfy.model_management import throw_exception_if_processing_interrupted

    throw_exception_if_processing_interrupted()
    worker = Path(__file__).with_name("reverse_worker.py")
    with tempfile.TemporaryDirectory(prefix="soda-editorial-reverse-") as temporary:
        input_path = Path(temporary) / "request.json"
        result_path = Path(temporary) / "result.json"
        input_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        process = subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", str(worker), str(input_path), str(result_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                while process.poll() is None:
                    throw_exception_if_processing_interrupted()
                    await asyncio.sleep(0.1)
        except TimeoutError:
            raise TimeoutError("Soda 灵感反推超时，本地推理进程已停止。") from None
        finally:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)

        throw_exception_if_processing_interrupted()
        if process.returncode or not result_path.is_file():
            raise RuntimeError("Soda 灵感反推进程异常退出，请检查本地 Qwen 运行库和模型。")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if "error" in result:
            raise RuntimeError(f"Soda 灵感反推失败：{result['error']}")
        return validate_prompt(result.get("prompt"))


class SodaEditorialReversePrompt(io.ComfyNode):
    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id="SodaEditorialReversePrompt",
            display_name="Soda 黄金6槽位本地反推",
            category="Soda/Prompt",
            description="使用本地 Qwen3.5 反推单张灵感图片，输出 60–90 词的英文提示词。",
            inputs=[
                io.Image.Input("image"),
                io.String.Input(
                    "system_prompt",
                    default=GOLDEN_SYSTEM_PROMPT,
                    multiline=True,
                    dynamic_prompts=False,
                ),
            ],
            outputs=[io.String.Output("prompt_text", display_name="英文提示词")],
        )

    @classmethod
    def fingerprint_inputs(cls, **kwargs):
        try:
            return hashlib.sha256(config_path().read_bytes()).hexdigest()
        except OSError:
            return ""

    @classmethod
    async def execute(cls, image, system_prompt: str) -> io.NodeOutput:
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise ValueError("请填写 Soda 灵感反推的 System Prompt。")
        prompt = await run_worker(
            load_config() | {"image": encode_image(image), "system_prompt": system_prompt}
        )
        return io.NodeOutput(prompt, ui=ui.PreviewText(prompt))
