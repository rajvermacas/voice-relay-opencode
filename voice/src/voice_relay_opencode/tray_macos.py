"""The AppKit side of the menu-bar icon: a colored dot in the status bar and its menu. macOS only."""

from __future__ import annotations

from collections.abc import Callable

import objc
from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSAttributedString,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSMenu,
    NSMenuItem,
    NSStatusBar,
    NSVariableStatusItemLength,
)
from Foundation import NSObject, NSTimer

from voice_relay_opencode.tray import COLORS, Status, look, menu_lines

DOT = "●"
REDRAW_SECONDS = 1.0


class Icon(NSObject):  # type: ignore[misc]
    def initWithCurrent_actions_(  # noqa: N802 - Objective-C selector name
        self, current: Callable[[], Status | None], actions: dict[str, Callable[[], None]]
    ) -> Icon:
        self = objc.super(Icon, self).init()
        self.current, self.actions, self.drawn = current, actions, None
        self.item = NSStatusBar.systemStatusBar().statusItemWithLength_(NSVariableStatusItemLength)
        self.item.setMenu_(NSMenu.alloc().init())
        self.redraw_(None)
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            REDRAW_SECONDS, self, "redraw:", None, True
        )
        return self

    def redraw_(self, _timer: object) -> None:
        status = self.current()
        if status is None:  # the server is gone
            NSApplication.sharedApplication().terminate_(None)
            return
        shown = (look(status), tuple(menu_lines(status)))
        if shown == self.drawn:
            return
        self.drawn = shown
        (color, tip), lines = shown
        red, green, blue = COLORS[color]
        attributes = {
            NSForegroundColorAttributeName: NSColor.colorWithSRGBRed_green_blue_alpha_(red, green, blue, 1.0),
            NSFontAttributeName: NSFont.menuBarFontOfSize_(0),
        }
        self.item.button().setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(DOT, attributes))
        self.item.button().setToolTip_(f"Voice relay for OpenCode: {tip}")
        _fill(self.item.menu(), (tip, *lines), self)

    def choose_(self, item: NSMenuItem) -> None:
        try:
            self.actions[item.title()]()
        except OSError:
            pass  # the server went away; the next redraw notices and quits


def _fill(menu: NSMenu, lines: tuple[str, ...], icon: Icon) -> None:
    """The menu: what is going on (greyed out), then the actions. Not a method: PyObjC would make it a selector."""
    menu.removeAllItems()
    for text in lines:
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(text, None, "")
        item.setEnabled_(False)
        menu.addItem_(item)
    menu.addItem_(NSMenuItem.separatorItem())
    for title in icon.actions:
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, "choose:", "")
        item.setTarget_(icon)
        menu.addItem_(item)


def run(current: Callable[[], Status | None], actions: dict[str, Callable[[], None]]) -> None:
    app = NSApplication.sharedApplication()
    app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)  # no Dock icon, menu bar only
    icon = Icon.alloc().initWithCurrent_actions_(current, actions)
    app.run()
    del icon
