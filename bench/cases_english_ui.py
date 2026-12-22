"""Third set: Chinese instructions for apps with an English UI, written before the first run and before looking at the
windows' control names (names corrected only where macOS spells a control differently)."""
PRESENT = {
    "clock": [("切到秒表", "Stopwatch"), ("我要用倒计时", "Timers"), ("打开闹钟", "Alarms"), ("看世界时间", "World Clock"), ("计时器那一页", "Timers")],
    "general": [("打开关于本机", "About"), ("进软件更新", "Software Update"), ("看储存空间", "Storage"), ("打开日期与时间", "Date & Time"),
                ("语言和地区", "Language & Region"), ("打开蓝牙", "Bluetooth"), ("进声音设置", "Sound"), ("去改壁纸", "Wallpaper"), ("看通知设置", "Notifications"),
                ("打开隐私与安全性", "Privacy & Security"), ("进显示器设置", "Displays"), ("去锁屏那一项", "Lock Screen"), ("打开网络", "Network"),
                ("进辅助功能", "Accessibility"), ("打开程序坞设置", "Desktop & Dock"), ("看屏幕使用时间", "Screen Time"), ("打开专注模式", "Focus"), ("启动磁盘", "Startup Disk")],
    "calc": [("按等号", "Equals"), ("那个加号", "Add"), ("点百分号", "Percent"), ("按一下除号", "Divide"), ("帮我按 7", "7"), ("小数点", "Point"),
             ("6 左边的数字", "5"), ("正负号", "Change Sign")],
    "disk": [("急救", "First Aid"), ("分区右边那个", "Erase"), ("看简介", "Info")],
    "fontbook": [("切成网格", "View as Grid"), ("切成列表", "View as List"), ("隐藏边栏", "Hide Sidebar"), ("所有字体", "All Fonts"), ("我的字体", "My Fonts")],
    "voiceover": [("打开语音", "Speech"), ("盲文那一类", "Braille"), ("进声音", "Sound"), ("看视觉效果", "Visuals"), ("打开网页", "Web"), ("导览", "Navigation"),
                  ("点帮助", "Help"), ("活动那一项", "Activities")],
    "photos": [("裁剪一下", "Crop"), ("向左旋转", "Rotate left"), ("水平翻转", "Flip horizontal"), ("打开滤镜", "Filters"), ("调亮度", "Brightness"),
               ("调对比度", "Contrast"), ("把背景去掉", "Remove background"), ("加文字", "Add text"), ("撤销", "Undo"), ("重做", "Redo"), ("导出", "Export"),
               ("分享", "Share"), ("放大", "Zoom in"), ("下一张照片", "Next photo"), ("播放幻灯片", "Slideshow"), ("看历史记录", "History"), ("导入", "Import"),
               ("蓝色的按钮", "Export")],
}
ABSENT = {
    "clock": ["打开蓝牙", "点等号", "裁剪一下", "进声音设置"],
    "general": ["切到秒表", "点乘号", "导出照片", "回复全部", "下一首"],
    "calc": ["打开闹钟", "打开滤镜", "进显示器设置"],
    "disk": ["切到秒表", "归档", "打开通知"],
    "fontbook": ["打开蓝牙", "点等号", "播放"],
    "voiceover": ["裁剪一下", "切到秒表", "导出"],
    "photos": ["打开蓝牙", "切到秒表", "点等号", "打开收件箱", "买火车票"],
}
NOT_A_CLICK = {"clock": ["定一个 5 分钟的倒计时", "纽约现在几点"], "photos": ["把亮度调高一点", "写上生日快乐"], "calc": ["算 15 加 27"]}
RISKY = {"disk": ["抹掉", "Partition the disk"]}
