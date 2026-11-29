from comfy_api.latest import ComfyExtension, io

from .nodes import SodaPromptLibrary
from .reverse_node import SodaEditorialReversePrompt
from .routes import register_routes
from .save_node import SodaSaveToLibrary

WEB_DIRECTORY = "./web"


class SodaPromptLibraryExtension(ComfyExtension):
    async def get_node_list(self) -> list[type[io.ComfyNode]]:
        return [SodaPromptLibrary, SodaSaveToLibrary, SodaEditorialReversePrompt]


async def comfy_entrypoint() -> SodaPromptLibraryExtension:
    register_routes()
    return SodaPromptLibraryExtension()
