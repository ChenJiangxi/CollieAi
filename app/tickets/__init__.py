"""工单：建单、确认、改派、记进展、处理完、验收（或会签）、退回、撤销。每一步记一条 ticket_events，谁做的、依据什么都留着。

actor 是飞书 open_id，机器人按群聊自动做的记 "bot"，在多维表里改了、定时拉回来的记 "bitable"（事件里另记是谁改的）。
派给请假的人照常派，同时 @ 代理人（delegations.on_assign）；提醒、验收找请假的人时改找代理人，代理人能替他验收。
每张单建的时候按类别、设备、件号、关键字归给一个岗位助手（tickets.agent，见 agents.py）；
卡片和关于这张单的话由它来说（agents.speaking），没有归属就是 Collie 自己说。
改了类别，归属跟着重算（agents.reroute），换了助手由新助手在单下说一句接手；也能点名交给某个助手（set_agent）。

拆成四个模块，依赖只朝一个方向：core（读单、记事件、刷卡片、在单下说话）← assign（工单上的人）
← edit（建单、改单、撤销）← flow（状态流转）。
外面一律用 tickets.xxx：这里把四个模块的名字都导出来，包括给 signoff、worker 用的 _close、_archive。
"""

from .core import (EDITABLE, ACTIVE, CATEGORIES, SYSTEM_ACTORS, RACE, REMIND_RESET, LABELS, get, collaborators_of,
                   at_collaborators, active_in_chat, person, local, actor_name, log_event, refresh, say, post_card,
                   _add_similar, _update_footer, update_card_for, _moved_text)  # noqa: F401
from .assign import (bring_in, _dm_stuck, _collab_clause, _proxy_clause, _bring_team, set_collaborators, _domain_tip,
                     _agent_takeover, set_agent)  # noqa: F401
from .edit import create, update, add_note, snooze, undo  # noqa: F401
from .flow import (confirm, drop, resolve, acceptors, _can_accept, accept, _close, _after_end, _archive, reject)  # noqa: F401
