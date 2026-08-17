#!/usr/bin/env python3
"""マウスのサイドボタン(戻る/進む)が実際にどんなイベントとして届くかを調べる診断ツール。

使い方:
    python diagnose_mouse_buttons.py
このウィンドウを開いたまま、マウスの「戻る」「進む」ボタンを押してみてください。
コンソールに何か表示されればそれが手がかりになります。何も表示されない場合は
Tkinterではこのボタンを直接検知できない可能性があります。
"""

import tkinter as tk

root = tk.Tk()
root.title("マウスボタン診断ツール(このウィンドウをアクティブにしてサイドボタンを押してください)")
root.geometry("600x400")

log = tk.Text(root)
log.pack(fill="both", expand=True)


def report(text: str) -> None:
    log.insert("end", text + "\n")
    log.see("end")
    print(text)


def on_button_press(event: tk.Event) -> None:
    report(f"ButtonPress: num={event.num}")


def on_key_press(event: tk.Event) -> None:
    report(f"KeyPress: keysym={event.keysym!r} keycode={event.keycode}")


root.bind_all("<ButtonPress>", on_button_press, add="+")
root.bind_all("<KeyPress>", on_key_press, add="+")

report("待機中... マウスの「戻る」「進む」ボタンを押してみてください")
report("(このウィンドウがアクティブな状態で押してください)")

root.mainloop()
