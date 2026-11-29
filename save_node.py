import logging

from comfy_api.latest import io, ui

from .collect import CATEGORIES, TARGET_MODELS, save_collection
from .routes import get_library, notify_collection

log = logging.getLogger(__name__)


def _preview_text(status, prompt_text, limit=360):
    text = prompt_text.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "…"
    return f"{status}\n\n{text}" if text else status


def _single_image(image):
    if image.ndim != 4 or image.shape[0] != 1:
        raise ValueError("请只传入一张图片")
    if image.shape[-1] not in (1, 3, 4):
        raise ValueError("图片必须为灰度、RGB 或 RGBA")

    import numpy as np
    from PIL import Image

    array = image[0].detach().cpu().float().numpy()
    pixels = np.rint(np.clip(array, 0, 1) * 255).astype(np.uint8)
    return Image.fromarray(pixels[..., 0] if pixels.shape[-1] == 1 else pixels)


class SodaSaveToLibrary(io.ComfyNode):
    @classmethod
    def define_schema(cls) -> io.Schema:
        return io.Schema(
            node_id="SodaSaveToLibrary",
            display_name="Soda 一键收藏入库",
            category="Soda/Prompt",
            description="运行时将一张图和原始提示词写入我的灵感收藏。",
            inputs=[
                io.Image.Input("image"),
                io.String.Input("prompt_text", default="", multiline=True, dynamic_prompts=False),
                io.String.Input("title", default=""),
                io.Combo.Input("category", options=list(CATEGORIES)),
                io.Combo.Input("target_model", options=list(TARGET_MODELS), default="all"),
                io.Boolean.Input("enable_save", default=True),
            ],
            outputs=[
                io.String.Output("prompt_text", display_name="提示词"),
                io.String.Output("status", display_name="入库状态"),
            ],
            is_output_node=True,
            not_idempotent=True,
        )

    @classmethod
    def fingerprint_inputs(cls, enable_save=True, **kwargs):
        return float("nan") if enable_save else False

    @classmethod
    def execute(cls, image, prompt_text, title, category, target_model, enable_save):
        if not enable_save:
            status = "已关闭收藏"
        else:
            try:
                entry_id, indexed, updated = save_collection(
                    get_library(), _single_image(image), prompt_text, title, category, target_model
                )
            except (OSError, RuntimeError, ValueError) as exc:
                status = f"收藏失败: {exc}"
            else:
                status = f"已更新现有收藏: {entry_id}" if updated else f"已收录: {entry_id}"
                if indexed:
                    try:
                        notify_collection(entry_id)
                    except RuntimeError:
                        log.exception("收藏已入库，发送前端更新通知失败")
                else:
                    status += "（索引刷新失败，请刷新库）"
        return io.NodeOutput(
            prompt_text, status, ui=ui.PreviewText(_preview_text(status, prompt_text))
        )
