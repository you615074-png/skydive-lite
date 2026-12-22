"""Held-out and absent-target cases, written before the first run. Not product code."""
B="FontBook"; U="DiskUtility"; A="AudioMIDISetup"; C="Calculator"; K="Clock"; D="Dictionary"; F="Finder"; S="SystemSettings"
HELD=[(B,"zh","显示简体中文字体","Simplified Chinese"),(B,"en","Show only English fonts","English"),(B,"zh","打开我的字体","My Fonts"),(B,"zh","点固定宽度","固定宽度"),(B,"zh","看 PDF 那个分类","PDF"),(B,"zh","点 Andale Mono 这个字体","Andale Mono"),(B,"zh","打开表情符号字体","Apple Color Emoji"),(B,"desc","网页下面那个分类","趣味"),
(U,"zh","点急救","First Aid"),(U,"en","Click Partition","Partition"),(U,"zh","抹掉磁盘","Erase"),(U,"zh","显示磁盘简介","Info"),(U,"zh","改变显示方式","View"),(U,"desc","右上角的信息按钮","Info"),(U,"zh","加一个宗卷","add APFS volume"),(U,"en","Run First Aid","First Aid"),
(A,"zh","静音","Mute"),(A,"en","Mute the output","Mute"),(A,"zh","配置扬声器","Configure Speakers..."),(A,"desc","右上角的问号","Help"),(A,"zh","改音频格式","Format"),(A,"en","Open the format menu","Format")]
ABSENT=[(C,"点保存"),(C,"打开蓝牙"),(C,"发送邮件"),(C,"Click the Search button"),(C,"点登录"),(K,"点等号"),(K,"清空废纸篓"),(K,"点发送"),(K,"Click Download"),(D,"点付款"),(D,"点删除"),(D,"切到夜间模式"),(F,"点等号"),(F,"点登录按钮"),(F,"打开微信"),(S,"点播放"),(S,"点等号"),(S,"打开购物车"),(U,"Click Equals"),(B,"点发送")]
ABSENT=[(a,"absent",i,None) for a,i in ABSENT]
