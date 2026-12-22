"""Grounding cases for the 2026-12-22 spike (system apps, English UI). Not product code."""
# (app, kind, instruction, accessibility label of the target)
C = "Calculator"; K = "Clock"; D = "Dictionary"; F = "Finder"; S = "SystemSettings"
CASES = [
 (C,"en","Click the Equals button","Equals"),(C,"en","Click 7","7"),(C,"en","Click the Multiply button","Multiply"),(C,"en","Click Percent","Percent"),
 (C,"zh","点等号","Equals"),(C,"zh","点数字 8","8"),(C,"zh","点乘号","Multiply"),(C,"zh","清空","All Clear"),(C,"zh","点减号","Subtract"),(C,"zh","点小数点","Point"),
 (C,"desc","橙色那一列最上面的按钮","Divide"),(C,"desc","右下角的橙色按钮","Equals"),(C,"desc","最左边一列最下面的按钮","Change Sign"),(C,"desc","右上角那个计算器图标","Mode"),(C,"desc","5 右边的那个数字","6"),
 (K,"en","Click Alarms","Alarms"),(K,"en","Open the Timers tab","Timers"),(K,"zh","打开闹钟","Alarms"),(K,"zh","切到秒表","Stopwatch"),(K,"zh","点计时器","Timers"),(K,"desc","右上角的加号","Add a clock"),(K,"zh","添加一个城市的时钟","Add a clock"),
 (D,"en","Click Thesaurus","Thesaurus"),(D,"en","Click Wikipedia","Wikipedia"),(D,"zh","切到维基百科","Wikipedia"),(D,"zh","把字调大","Bigger Text"),(D,"zh","把字调小","Smaller Text"),(D,"zh","点搜索","Search"),(D,"desc","最左边的那个标签","All"),
 (F,"en","Click the Safari icon","Safari"),(F,"en","Switch to list view","list view"),(F,"zh","点快捷指令这个应用","Shortcuts"),(F,"zh","选中便笺应用","Stickies"),(F,"zh","点股市图标","Stocks"),(F,"zh","切换成分栏显示","column view"),(F,"zh","点语音备忘录","Voice Memos"),(F,"zh","点搜索","Search"),(F,"desc","Safari 左边的那个应用","Reminders"),(F,"desc","右上角的放大镜","Search"),(F,"desc","蓝色的 VS Code 图标","Visual Studio Code"),
 (S,"en","Click Bluetooth","Bluetooth"),(S,"en","Open Date & Time","Date & Time"),(S,"zh","打开蓝牙设置","Bluetooth"),(S,"zh","打开通用里的存储空间","Storage"),(S,"zh","去改壁纸","Wallpaper"),(S,"zh","打开声音设置","Sound"),(S,"zh","检查软件更新","Software Update"),(S,"zh","改语言和地区","Language & Region"),(S,"zh","打开隐私与安全性","Privacy & Security"),(S,"zh","设置登录项","Login Items & Extensions"),(S,"desc","左侧列表里通知下面那一项","Sound"),(S,"desc","右边列表的第一行","About"),
]
