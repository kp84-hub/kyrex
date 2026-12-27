"""One-use native review for a specific Kbot action, plan or image."""
from screen_review import Review


class Prompt(Review):
    def __init__(self, text, button, image, stopped, valid):
        super().__init__(image, '', stopped, valid)
        self.text = text
        self.button = button
        self.boxes = None
        self.choice = None

    def show(self, root):
        import tkinter as tk
        from tkinter import ttk
        if not self.active():
            self.finish()
            return
        win = tk.Toplevel(root)
        win.title('Kbot Control')
        win.attributes('-topmost', True)
        win.bind('<Map>', lambda event: self.shown.set() if event.widget == win else None)
        def finish(allowed=False, choice=None):
            self.finish(allowed, choice=choice)
            win.destroy()
        try:
            if self.raw:
                from PIL import Image, ImageTk
                import io
                img = Image.open(io.BytesIO(self.raw))
                width, height = img.size
                img.thumbnail((min(1350 if self.boxes else 700, root.winfo_screenwidth()-60),
                               max(100, root.winfo_screenheight()-340)))
                win.preview = ImageTk.PhotoImage(img)
                panel = tk.Label(win, image=win.preview, bd=0, highlightthickness=0, padx=0, pady=0)
                panel.pack(padx=12, pady=8)
                if self.boxes:
                    def select(event):
                        index = hit(self.boxes, event.x*width/img.width, event.y*height/img.height)
                        if index:
                            finish(True, index)
                        else:
                            win.bell()
                    panel.configure(cursor='crosshair')
                    panel.bind('<ButtonRelease-1>', select)
            ttk.Label(win, text=self.text, wraplength=490).pack(padx=18, pady=14)
            hint = ('Say a number or “cancel”' if not self.button else 'Say a number, “share once” or “cancel”') if self.boxes else 'Say “approve” or “deny”'
            ttk.Label(win, text=hint).pack(pady=4)
            ttk.Button(win, text='Deny', command=finish).pack(side='left', padx=12, pady=12)
            if self.button:
                ttk.Button(win, text=self.button if self.boxes else "Approve", command=lambda: finish(True)).pack(side='right', padx=12, pady=12)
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


def hit(boxes, x, y):
    matches = [((r-l)*(b-t), i) for i, (l, t, r, b) in enumerate(boxes, 1)
               if l <= x < r and t <= y < b]
    matches.sort()
    if matches and (len(matches) == 1 or matches[0][0] < matches[1][0]):
        return matches[0][1]


def pick(text, image, boxes, allow_share, stopped, valid, update):
    review = Prompt(text, 'Analyze window once' if allow_share else None, image, stopped, valid)
    review.boxes = boxes
    update('Review the window on your PC.', review=review)
    while review.active() and not review.done.wait(.1):
        pass
    if review.done.is_set() and review.active() and review.approved:
        return review.choice or ('analyze' if allow_share else None)
