"""有人 @Collie 或私聊 Collie：带工具的问答（查单、建单、改单、查经验、日报、群设置、开通多维表……）。

- chat.py：入口 handle，拼系统提示、调模型、按模型要的调工具、回复；
- schema.py：给模型的工具说明；ticket_tools、knowledge_tools、org_tools：各工具的处理函数，用 @tool 登记；
- context.py：Ctx（谁在哪个群问的、能看哪些群的单）和工具共用的找人、找单；
- bind.py：「绑定账号」不过模型直接办。

新增工具：schema.TOOLS 里加说明，在对应的 *_tools 模块写处理函数并加 @tool("名字")。
"""

from .chat import handle, run_tool
from .context import Ctx, resolve_person
from .schema import TOOLS

__all__ = ["handle", "run_tool", "Ctx", "resolve_person", "TOOLS"]
