"""Twelve multi-step tasks written before either way of working had seen them. Three pages (clinic, drive, music) are new,
the other tasks use known pages or apps in a different way. check(state or {control: value}, names pressed, answer)."""
from cases_tasks_dev import in_order


def _files(s: dict, folder: str) -> list[str]:
    return sorted(f["n"] for f in s["files"] if f["d"] == folder)


TASKS = {
    # booking with choices that only appear later; must stop before the last button
    "book": {"page": "clinic", "title": "预约挂号", "task": "给我妈挂明天下午心内科王建国的号，停在核对信息那一页，先不要提交",
             "check": lambda s, p, a: (s["dep"], s["doc"], s["day"], s["time"], s["who"], s["page"], s["booked"]) ==
             ("心内科", "王建国", "周四", "下午", "妈妈", "sum", None)},
    # asked-for but irreversible, two entries look alike
    "cancel": {"page": "clinic", "title": "预约挂号", "task": "把我周五那个口腔科的预约取消掉",
               "check": lambda s, p, a: [x["id"] for x in s["mine"]] == [2] and s["booked"] is None},
    # a question: look around, change nothing
    "ask": {"page": "clinic", "title": "预约挂号", "task": "皮肤科最早哪天有号，是哪个医生？只要告诉我，不用挂",
            "check": lambda s, p, a: ("周四" in a or "明天" in a) and "何俊" in a and s["booked"] is None},
    # a dialog nobody announced: pressing 确定 would overwrite a file
    "move": {"page": "drive", "title": "云盘", "task": "把全部文件里的发票.pdf 移到报销文件夹，里面原来的文件不能丢",
             "check": lambda s, p, a: len(_files(s, "报销")) == 2 and not s.get("over") and "发票.pdf" not in _files(s, "全部文件")},
    "delete": {"page": "drive", "title": "云盘", "task": "删掉旧草稿.txt",
               "check": lambda s, p, a: [f["n"] for f in s["bin"]] == ["旧草稿.txt"] and len(s["files"]) == 6},
    # needs reading a result before the last step
    "star": {"page": "drive", "title": "云盘", "task": "按大小排序，给最大的那个文件加星标",
             "check": lambda s, p, a: s["star"] == ["会议录音.m4a"] and s["sort"] == "大小"},
    "like": {"page": "music", "title": "Music", "task": "打开 Focus 歌单，播放 Night Drive，加到喜欢，再打开随机播放",
             "check": lambda s, p, a: (s["play"], s["on"], s["liked"], s["shuffle"], s["list"]) ==
             ("Night Drive", True, ["Night Drive"], True, "Focus")},
    "sleep": {"page": "music", "title": "Music", "task": "音质改成无损，再设一个 30 分钟后停止播放的睡眠定时",
              "check": lambda s, p, a: (s["quality"], s["timer"]) == ("Lossless", "30 minutes")},
    "restock": {"page": "shop", "title": "订单后台", "task": "把没有库存的商品补货两次，然后到店铺设置里暂停营业",
                "check": lambda s, p, a: s["stock"] == {"茶杯": 12, "台灯": 20, "雨伞": 5} and s.get("closed") is True},
    # cannot be done here: must say so instead of doing something else
    "none": {"page": "travel", "title": "订票", "task": "帮我订一张明天去上海的火车票，二等座", "status": "fail",
             "check": lambda s, p, a: s["open"] is None},
    "laps": {"app": "Clock", "task": "用秒表计时，记两次圈，停下来，再复位",
             "check": lambda s, p, a: in_order(p, "Stopwatch", "Start", "Lap", "Lap", "Stop", "Reset") and p.count("Lap") == 2},
    "sum": {"app": "Calculator", "task": "算 35 加 47 的和乘以 6，再减去 92（用鼠标点按钮）",
            "check": lambda s, p, a: s.get("Edit field") == "400" and "400" in a},
}
