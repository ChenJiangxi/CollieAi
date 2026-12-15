"""体检结果：每项的状态、名字和说明，边查边打印。"""

from dataclasses import dataclass

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARK = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}


@dataclass
class Item:
    status: str
    name: str
    detail: str = ""


class Report:
    def __init__(self) -> None:
        self.items: list[Item] = []

    @staticmethod
    def head(title: str) -> None:
        print(f"\n【{title}】", flush=True)

    def add(self, status: str, name: str, detail: str = "", fix: str = "") -> None:
        self.items.append(Item(status, name, detail))
        print(f"  {MARK[status]} {name}" + (f"：{detail}" if detail else ""), flush=True)
        if fix and status in (WARN, FAIL):
            for line in fix.splitlines():
                print(f"      → {line}", flush=True)

    def failed(self) -> bool:
        return any(i.status == FAIL for i in self.items)

    def summary(self) -> str:
        n = {k: sum(1 for i in self.items if i.status == k) for k in MARK}
        return (f"共 {len(self.items)} 项：{n[OK]} 项正常，{n[FAIL]} 项没配好，{n[WARN]} 项提醒，{n[SKIP]} 项跳过。"
                + ("先处理标 ✗ 的。" if n[FAIL] else ""))
