"""Isolated Qwen3.5 process for plain English editorial captions."""

import ctypes
import json
import os
import re
import sys
import unicodedata
from pathlib import Path

WORD = re.compile(r"[^\W\d_]+(?:[’'\-][^\W\d_]+)*")
MARKUP = re.compile(r"[`{}<>_]|\[/?(?:think|analysis|final|response)\]", re.IGNORECASE)
PREFACE = re.compile(
    r"^(?:here(?:'s| is)\b|sure\b|of course\b|i (?:can(?:not|'t)|am unable|apologize)\b"
    r"|(?:error|prompt|analysis|answer|response|output|caption|description|reasoning)\s*:)",
    re.IGNORECASE,
)
STRUCTURE = re.compile(r"^\s*(?:#{1,6}\s|>\s|[-*•]\s|\[?\d+[.)]\s)", re.MULTILINE)


def validate_prompt(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("模型没有返回提示词正文。")
    text = value.strip()
    if MARKUP.search(text) or STRUCTURE.search(text) or PREFACE.search(text):
        raise ValueError("模型输出含思考、标题、列表或错误说明。")
    if any(ch.isalpha() and "LATIN" not in unicodedata.name(ch, "") for ch in text):
        raise ValueError("模型输出含非拉丁文字，请用英文正文。")
    if not 60 <= len(WORD.findall(text)) <= 90:
        raise ValueError("提示词长度须为 60–90 个英文单词。")
    return " ".join(text.split())


def generate_prompt(model, request: dict) -> str:
    base_instruction = "Analyze the attached image and return only the English prompt text."
    for attempt in range(2):
        instruction = base_instruction
        if attempt:
            instruction += (
                " The answer must be one plain English prompt of 60–90 words. "
                "Omit headings, numbering, markdown, and reasoning."
            )
        messages = [
            {"role": "system", "content": request["system_prompt"]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": instruction},
                    {"type": "image_url", "image_url": {"url": request["image"]}},
                ],
            },
        ]
        reply = model.create_chat_completion(
            messages=messages,
            max_tokens=min(request["max_tokens"], 384),
            temperature=0.2,
            top_p=0.9,
            seed=(request["seed"] + attempt) % (2**31),
        )
        choice = reply["choices"][0]
        try:
            if choice["finish_reason"] != "stop":
                raise ValueError("模型未完整输出提示词。")
            return validate_prompt(choice["message"].get("content"))
        except ValueError:
            if attempt:
                raise
    raise AssertionError("generation attempts exhausted")


def execute_request(request: dict) -> str:
    if not request["image"].startswith("data:image/png;base64,"):
        raise ValueError("本地反推只接收工作流的 PNG 图片数据。")

    sys.path.insert(0, request["runtime_directory"])
    # Torch supplies CUDA DLL paths before the isolated runtime loads on Windows.
    import torch

    # isort: split
    import llama_cpp
    from llama_cpp._ggml import ggml_backend_load_all_from_path
    from llama_cpp.llama_chat_format import Qwen35ChatHandler

    llama_cpp.llama_backend_init()
    library = Path(llama_cpp.__file__).resolve().parent / "lib"
    ggml_backend_load_all_from_path(ctypes.c_char_p(str(library).encode("utf-8")))
    device = request["device"]
    available = torch.cuda.is_available() and llama_cpp.llama_supports_gpu_offload()
    if device == "cuda" and not available:
        raise RuntimeError("本地 Qwen 的 CUDA 不可用，请检查独立运行库或设备设置。")
    if device == "auto":
        minimum = (
            Path(request["model_path"]).stat().st_size * 1.05
            + Path(request["mmproj_path"]).stat().st_size * 1.15
            + 1024**3
        )
        device = "cuda" if available and torch.cuda.mem_get_info()[0] >= minimum else "cpu"

    handler = Qwen35ChatHandler(
        mmproj_path=request["mmproj_path"],
        enable_thinking=False,
        use_gpu=device == "cuda",
        image_min_tokens=1024,
        image_max_tokens=1024,
        verbose=False,
    )
    model = llama_cpp.Llama(
        model_path=request["model_path"],
        chat_handler=handler,
        n_gpu_layers="all" if device == "cuda" else 0,
        n_ctx=request["context_size"],
        n_batch=512,
        n_ubatch=256,
        n_threads=os.cpu_count() or 4,
        seed=request["seed"],
        use_mmap=True,
        verbose=False,
    )
    try:
        return generate_prompt(model, request)
    finally:
        model.close()


def main():
    input_path, result_path = map(Path, sys.argv[1:])
    try:
        data = json.loads(input_path.read_text(encoding="utf-8"))
        result = {"prompt": execute_request(data)}
    except Exception as error:
        result = {"error": f"{type(error).__name__}: {error}"}
    result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    main()
