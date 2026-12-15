"""体检结果：每项的状态、名字、说明和怎么改。命令行边查边打印；配置向导用 Report(echo=False) 收集起来按节返回。"""

from dataclasses import asdict, dataclass

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skip"
MARK = {OK: "✓", WARN: "!", FAIL: "✗", SKIP: "-"}


@dataclass
class Item:
    status: str
    name: str
    detail: str = ""
    fix: str = ""
    section: str = ""


class Report:
    def __init__(self, echo: bool = True) -> None:
        self.items: list[Item] = []
        self.echo = echo
        self.section = ""

    def head(self, title: str) -> None:
        self.section = title
        if self.echo:
            print(f"\n【{title}】", flush=True)

    def add(self, status: str, name: str, detail: str = "", fix: str = "") -> None:
        self.items.append(Item(status, name, detail, fix if status in (WARN, FAIL) else "", self.section))
        if not self.echo:
            return
        print(f"  {MARK[status]} {name}" + (f"：{detail}" if detail else ""), flush=True)
        if fix and status in (WARN, FAIL):
            for line in fix.splitlines():
                print(f"      → {line}", flush=True)

    def failed(self) -> bool:
        return any(i.status == FAIL for i in self.items)

    def sections(self) -> list[dict]:
        """按节分好：[{title, items: [{status, name, detail, fix}]}]，顺序和查的顺序一样。"""
        out: list[dict] = []
        for i in self.items:
            if not out or out[-1]["title"] != i.section:
                out.append({"title": i.section, "items": []})
            d = asdict(i)
            d.pop("section")
            out[-1]["items"].append(d)
        return out

    def summary(self) -> str:
        n = {k: sum(1 for i in self.items if i.status == k) for k in MARK}
        return (f"共 {len(self.items)} 项：{n[OK]} 项正常，{n[FAIL]} 项没配好，{n[WARN]} 项提醒，{n[SKIP]} 项跳过。"
                + ("先处理标 ✗ 的。" if n[FAIL] else ""))
