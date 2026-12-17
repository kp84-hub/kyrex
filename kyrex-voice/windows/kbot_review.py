"""One-use native review for a specific Kbot action, plan or image."""
from screen_review import Review


class Prompt(Review):
    def __init__(self, text, button, image, stopped, valid):
        super().__init__(image, '', stopped, valid)
        self.text = text
        self.button = button

    def show(self, root):
        import tkinter as tk
        from tkinter import ttk
        if not self.active():
            self.finish()
            return
        win = tk.Toplevel(root)
        win.title('Kbot Control')
        win.attributes('-topmost', True)
        def finish(allowed=False):
            win.destroy()
            self.finish(allowed)
        try:
            if self.raw:
                from PIL import Image, ImageTk
                import io
                img = Image.open(io.BytesIO(self.raw))
                img.thumbnail((min(700, root.winfo_screenwidth()-60),
                               max(100, root.winfo_screenheight()-340)))
                win.preview = ImageTk.PhotoImage(img)
                ttk.Label(win, image=win.preview).pack(padx=12, pady=8)
            ttk.Label(win, text=self.text, wraplength=490).pack(padx=18, pady=14)
            ttk.Button(win, text='Cancel', command=finish).pack(side='left', padx=12, pady=12)
            ttk.Button(win, text=self.button, command=lambda: finish(True)).pack(side='right', padx=12, pady=12)
            win.protocol('WM_DELETE_WINDOW', finish)
            win.bind('<Escape>', lambda _: finish())
            def tick():
                if not self.active() or self.done.is_set():
                    finish()
                else:
                    win.after(100, tick)
            tick()
        except Exception:
            finish()


def confirm(text, button, image, stopped, valid, update):
    review = Prompt(text, button, image, stopped, valid)
    update('Review the window on your PC.', review=review)
    while review.active() and not review.done.wait(.1):
        pass
    return review.done.is_set() and review.active() and review.approved
