"""Motion: smooth scrolling, sliding tabs and panels, dialogs that glide in.

Everything here turns itself off when animations are off (Settings → Animations,
or TEXTUAL_ANIMATIONS=none).
"""

from __future__ import annotations

from textual import events
from textual.containers import VerticalScroll
from textual.css.scalar import ScalarOffset
from textual.geometry import Offset

EASE = "out_cubic"
SCROLL_TIME = 0.16  # seconds for one wheel notch to glide
WHEEL_LINES = 3


def enabled(app) -> bool:
    return getattr(app, "animation_level", "full") != "none"


class SmoothScroll:
    """Mixin for scrollable widgets: the wheel glides instead of jumping.

    Fast wheeling keeps adding to where the glide is heading, so nothing is lost,
    and each new notch continues from where the page currently is (no jumps).
    """

    _glide_target: float | None = None

    def _gliding(self) -> bool:
        return self.app.animator.is_being_animated(self, "scroll_y")  # type: ignore[attr-defined]

    def glide_to(self, y: float, duration: float = SCROLL_TIME) -> None:
        w = self  # type: ignore[assignment]
        y = max(0.0, min(float(y), float(w.max_scroll_y)))
        if not enabled(w.app):
            w.scroll_to(y=y, animate=False)
            return
        if abs(y - w.scroll_y) < 0.5 and not self._gliding():
            return
        self._glide_target = y
        w.scroll_target_y = y
        w.animate("scroll_y", y, duration=duration, easing=EASE, level="basic")

    def glide_by(self, dy: float, duration: float = SCROLL_TIME) -> None:
        w = self  # type: ignore[assignment]
        base = self._glide_target if (self._gliding() and self._glide_target is not None) else w.scroll_y
        self.glide_to(base + dy, duration)

    @property
    def scroll_destination(self) -> float:
        """Where the page is heading (or is), for code that keeps the cursor in view."""
        if self._gliding() and self._glide_target is not None:
            return self._glide_target
        return self.scroll_y  # type: ignore[attr-defined]

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if event.ctrl or event.shift or not self.allow_vertical_scroll:  # type: ignore[attr-defined]
            return
        event.prevent_default()
        event.stop()
        self.glide_by(WHEEL_LINES)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if event.ctrl or event.shift or not self.allow_vertical_scroll:  # type: ignore[attr-defined]
            return
        event.prevent_default()
        event.stop()
        self.glide_by(-WHEEL_LINES)


class SmoothVerticalScroll(SmoothScroll, VerticalScroll):
    pass


def slide_in(widget, dx: int = 0, dy: int = 0, duration: float = 0.18) -> None:
    """Move a widget a few cells away and let it glide back into place."""
    if not enabled(widget.app) or not (dx or dy):
        return
    home = widget.offset
    widget.app.animator.force_stop_animation(widget.styles, "offset")
    widget.styles.offset = ScalarOffset.from_offset((home.x + dx, home.y + dy))
    widget.styles.animate("offset", ScalarOffset.from_offset(home), duration=duration,
                          easing=EASE, level="basic")


def fade_background_in(widget, duration: float = 0.15) -> None:
    """Fade a (see-through) screen background in from fully clear."""
    if not enabled(widget.app):
        return
    target = widget.styles.background
    if target.a == 0:
        return
    widget.styles.background = target.with_alpha(0)
    widget.styles.animate("background", target, duration=duration, easing=EASE, level="basic")


def resize_width(widget, width: int, duration: float = 0.2, on_done=None) -> None:
    """Animate a panel's width (e.g. the sidebar opening and closing)."""
    if not enabled(widget.app):
        widget.styles.width = width
        if on_done:
            on_done()
        return
    widget.styles.animate("width", width, duration=duration, easing=EASE, level="basic",
                          on_complete=on_done)


class PopIn:
    """Mixin for dialogs: the backdrop fades in and the box glides up into place."""

    POP_FROM = Offset(0, 2)

    def on_mount(self) -> None:
        # Runs after the dialog's own on_mount (which may position the box), and
        # before the first paint, so there is no flash of the final frame.
        self._pop_in()

    def _pop_in(self) -> None:
        screen = self  # type: ignore[assignment]
        fade_background_in(screen)
        if screen.children:
            slide_in(screen.children[0], self.POP_FROM.x, self.POP_FROM.y, duration=0.16)
