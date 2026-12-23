"""Five multi-step tasks used while developing (not for final numbers). check(state of the page or {control: value}, names pressed, answer)."""


def in_order(pressed: list[str], *names: str) -> bool:
    it = iter(pressed)
    return all(n in it for n in names)


TASKS = {
    "shop": {"page": "shop", "title": "订单后台", "task": "把 A1002 这个订单标记为加急，然后回到订单列表",
             "check": lambda s, p, a: [k for k, o in s["orders"].items() if o["urgent"]] == ["A1002"] and s["open"] is None
             and s["view"] == "订单管理"},
    "travel": {"page": "travel", "title": "订票",
               "task": "买往返机票：只看直飞，按价格从低到高排，选最便宜的那班，坐经济舱，要靠窗座位，最后停在行程单页面",
               "check": lambda s, p, a: (s["trip"], bool(s["direct"]), s["open"], s["seat"], s["extra"], s["page"]) ==
               ("往返", True, "CA1502", "经济舱", ["靠窗座位"], "sum")},
    "photos": {"page": "photos", "title": "Photo editor", "task": "把照片裁成 1:1，加上黑白滤镜 Mono，再导出成 PNG",
               "check": lambda s, p, a: (s["crop"], s["filter"], s["saved"], s["rot"]) == ("1:1", "Mono", "PNG", 0)},
    "clock": {"app": "Clock", "task": "切到秒表，开始计时，然后停下来，再复位，最后回到世界时钟页面",
              "check": lambda s, p, a: s.get("World Clock") == "1" and in_order(p, "Stopwatch", "Start", "Stop", "Reset", "World Clock")},
    "calc": {"app": "Calculator", "task": "算 128 乘 46，再把结果除以 8（用鼠标点按钮）",
             "check": lambda s, p, a: s.get("Edit field") == "736" and "736" in a},
}
