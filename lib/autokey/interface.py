# -*- coding: utf-8 -*-

# Copyright (C) 2011 Chris Dekter
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""
This file handles interactions with X, mainly grabbing hotkeys.
A better name might be "keyboard_interface.py".
"""

#__all__ = ["XRecordInterface", "AtSpiInterface"]

import logging
import typing
import threading
import select
import queue
import subprocess
import time
import copy
import re
import json

import autokey.model.phrase
if typing.TYPE_CHECKING:
    from autokey.iomediator.iomediator import IoMediator
import autokey.configmanager.configmanager_constants as cm_constants
from autokey.sys_interface.abstract_interface import AbstractSysInterface, AbstractMouseInterface, AbstractWindowInterface, WindowInfo, queue_method


# Imported to enable threading in Xlib. See module description. Not an unused import statement.
import Xlib.threaded as xlib_threaded

# Delete again, as the reference is not needed anymore after the import side-effect has done it's work.
# This (hopefully) also prevents automatic code cleanup software from deleting an "unused" import and re-introduce
# issues.
del xlib_threaded

from Xlib.error import ConnectionClosedError


from . import common
from autokey import x11_key_state
from autokey.model.button import Button

if common.USED_UI_TYPE == "GTK":
    import gi
    gi.require_version('Gtk', '3.0')
    try:
        gi.require_version('Atspi', '2.0')
        import pyatspi
        HAS_ATSPI = True
    except ImportError:
        HAS_ATSPI = False
    except ValueError:
        HAS_ATSPI = False
    except SyntaxError:  # pyatspi 2.26 fails when used with Python 3.7
        HAS_ATSPI = False

from Xlib import X, XK, display, error
try:
    from Xlib.ext import record, xtest
    HAS_RECORD = True
except ImportError:
    HAS_RECORD = False

from Xlib.protocol import rq, event

logger = __import__("autokey.logger").logger.get_logger(__name__)

MASK_INDEXES = [
               (X.ShiftMapIndex, X.ShiftMask),
               (X.ControlMapIndex, X.ControlMask),
               (X.LockMapIndex, X.LockMask),
               (X.Mod1MapIndex, X.Mod1Mask),
               (X.Mod2MapIndex, X.Mod2Mask),
               (X.Mod3MapIndex, X.Mod3Mask),
               (X.Mod4MapIndex, X.Mod4Mask),
               (X.Mod5MapIndex, X.Mod5Mask),
               ]

CAPSLOCK_LEDMASK = 1<<0
NUMLOCK_LEDMASK = 1<<1

WMCTRL_GEOM_REGEX = r"^(0x[0-9a-fA-F]{8})\s{1,}(\d*)\s{1,}(\d*)\s{1,}(\d{1,})\s{1,}(\d{1,})\s{1,}(\d{1,})\s{1,}(.*?)\s{1,}(.*?)$"

def str_or_bytes_to_bytes(x: typing.Union[str, bytes, memoryview]) -> bytes:
    if type(x) == bytes:
        # logger.info("using LiuLang's python3-xlib")
        return x
    if type(x) == str:
        logger.debug("using official python-xlib")
        return x.encode("utf8")
    if type(x) == memoryview:
        logger.debug("using official python-xlib")
        return x.tobytes()
    raise RuntimeError("x must be str or bytes or memoryview object, type(x)={}, repr(x)={}".format(type(x), repr(x)))




class XWindowInterface(AbstractWindowInterface):
    """
    Window Read interface for x11/xorg.

    Extends :class:`.AbstractWindowInterface`
    """

    def __init__(self):
        self.localDisplay = display.Display()
        self.xlib_lock = threading.Lock()
        # Window name atoms
        self.__NameAtom = self.localDisplay.intern_atom("_NET_WM_NAME", True)
        self.__VisibleNameAtom = self.localDisplay.intern_atom("_NET_WM_VISIBLE_NAME", True)

    def get_window_info(self, window=None, traverse: bool=True) -> WindowInfo:
        with self.xlib_lock:
            try:
                if window is None:
                    window = self.localDisplay.get_input_focus().focus
                if isinstance(window, int):
                    # X11's special None (0) or PointerRoot (1) focus sentinels have no
                    # window resource to query, e.g. during a focus-follows-mouse
                    # transition. There is no window to report, so return empty info.
                    return self._create_window_info(window, "", "")
                return self._get_window_info(window, traverse)
            except error.BadWindow:
                logger.warning("Got BadWindow error while requesting window information.")
                return self._create_window_info(window, "", "")

    #  Add missing get_window_list() method required by AbstractWindowInterface
    #
    #  Not sure if this ever gets called but this is a best guess, based off
    #  the gnome_autokey_extension List() function for the return data structure 
    #  and the autokey.scripting.window.get_window_list() method's use of wmctrl.
    def get_window_list(self, filter_desktop=-1):
        try:
            p = subprocess.run("wmctrl -lGp", shell=True, capture_output=True, check=True)
        except:
            logger.exception('Call to "wmctrl -lG" command failed with an exception')
        REGEX = r"^(0x[0-9a-fA-F]{8})\s{1,}(\d*)\s{1,}(\d*)\s{1,}(\d*)\s{1,}(\d{1,})\s{1,}(\d{1,})\s{1,}(\d{1,})\s{1,}(.*?)\s{1,}(.*?)$"
        matches = re.findall(REGEX, p.stdout.decode().strip(), re.MULTILINE)
        winjsonarr = []
        for match in matches:
            if filter_desktop == -1 or match[1] == filter_desktop:
                winjsonarr.append({
                    'wm_class': None,
                    'wm_class_instance': None,
                    'wm_title': match[8],
                    'workspace': None,
                    'desktop': match[1],
                    'pid': match[2],
                    'id': match[0],
                    'frame_type': None,
                    'window_type': None,
                    'width': match[5],
                    'height': match[6],
                    'x': match[3],
                    'y': match[4],
                    'focus': None,
                    'in_current_workspace': None
            })
        logger.debug('autokey.interface.get_window_list(filter_desktop={}) returned {}'.format(filter_desktop, json.dumps(winjsonarr, indent=4)))
        return winjsonarr

    def get_window_title(self, window=None, traverse=True) -> str:
        return self.get_window_info(window, traverse).wm_title

    def get_window_class(self, window=None, traverse=True) -> str:
        return self.get_window_info(window, traverse).wm_class
    
    def _get_window_info(self, window, traverse: bool, wm_title: str=None, wm_class: str=None) -> WindowInfo:
        new_wm_title = self._try_get_window_title(window)
        new_wm_class = self._try_get_window_class(window)

        if not wm_title and new_wm_title:  # Found title, update known information
            wm_title = new_wm_title
        if not wm_class and new_wm_class:  # Found class, update known information
            wm_class = new_wm_class

        if traverse:
            # Recursive operation on the parent window
            if wm_title and wm_class:  # Both known, abort walking the tree and return the data.
                return self._create_window_info(window, wm_title, wm_class)
            else:  # At least one property is still not known. So walk the window tree up.
                parent = window.query_tree().parent
                # Stop traversal, if the parent is not a window. When querying the parent, at some point, an integer
                # is returned. Then just stop following the tree.
                if isinstance(parent, int):
                    # At this point, wm_title or wm_class may still be None. The recursive call with traverse=False
                    # will replace any None with an empty string. See below.
                    return self._get_window_info(window, False, wm_title, wm_class)
                else:
                    return self._get_window_info(parent, traverse, wm_title, wm_class)

        else:
            # No recursion, so fill unknown values with empty strings.
            if wm_title is None:
                wm_title = ""
            if wm_class is None:
                wm_class = ""
            return self._create_window_info(window, wm_title, wm_class)

    def _create_window_info(self, window, wm_title: str, wm_class: str):
        """
        Creates a WindowInfo object from the window title and WM_CLASS.
        Also checks for the Java XFocusProxyWindow workaround and applies it if needed:

        Workaround for Java applications: Java AWT uses a XFocusProxyWindow class, so to get usable information,
        the parent window needs to be queried. Credits: https://github.com/mooz/xkeysnail/pull/32
        https://github.com/JetBrains/jdk8u_jdk/blob/master/src/solaris/classes/sun/awt/X11/XFocusProxyWindow.java#L35
        """
        if "FocusProxy" in wm_class:
            parent = window.query_tree().parent
            # Discard both the already known wm_class and window title, because both are known to be wrong.
            return self._get_window_info(parent, False)
        else:
            return WindowInfo(wm_title=wm_title, wm_class=wm_class)

    def _try_get_window_title(self, window) -> typing.Optional[str]:
        atom = self._try_read_property(window, self.__VisibleNameAtom)
        if atom is None:
            atom = self._try_read_property(window, self.__NameAtom)
        if atom:
            value = atom.value  # type: typing.Union[str, bytes]
            # based on python3-xlib version, atom.value may be a bytes object, then decoding is necessary.
            return value.decode("utf-8") if isinstance(value, bytes) else value
        else:
            return None

    @staticmethod
    def _try_read_property(window, property_name: str):
        """
        Try to read the given property of the given window.
        Returns the atom, if successful, None otherwise.
        """
        try:
            return window.get_property(property_name, 0, 0, 255)
        except error.BadAtom:
            return None

    @staticmethod
    def _try_get_window_class(window) -> typing.Optional[str]:
        wm_class = window.get_wm_class()
        if wm_class:
            return "{}.{}".format(wm_class[0], wm_class[1])
        else:
            return None


def query_lock_state(display, root_window):
    """
    Query the current lock state of CapsLock and NumLock.

    The core GetKeyboardControl led_mask is unreliable under XKB,
    which is the default on modern distributions. Query the modifier
    mapping and the current pointer state instead.

    @param display: The X display to query.
    @param root_window: The root window of the display.
    @return: A tuple (capslock_on, numlock_on) with the current states.
    """
    numlock_on = capslock_on = False
    numlock_keycode = display.keysym_to_keycode(XK.XK_Num_Lock)
    capslock_keycode = display.keysym_to_keycode(XK.XK_Caps_Lock)
    if numlock_keycode or capslock_keycode:
        modifier_keycodes = display.get_modifier_mapping()
        try:
            pointer_mask = root_window.query_pointer().mask
        except error.XError:
            pointer_mask = 0
        for index, keycodes in enumerate(modifier_keycodes):
            if numlock_keycode and numlock_keycode in keycodes:
                numlock_on = bool(pointer_mask & (1 << index))
            if capslock_keycode and capslock_keycode in keycodes:
                capslock_on = bool(pointer_mask & (1 << index))
    return capslock_on, numlock_on


class XInterfaceBase(threading.Thread, AbstractMouseInterface):
    """
    Encapsulates the common functionality for the two X interface classes.

    Extends :class:`.AbstractMouseInterface`
    """

    queue = queue.Queue()

    def __init__(self, mediator, app):
        threading.Thread.__init__(self)
        self.daemon = True
        self.name = "XInterface-thread"
        self.mediator = mediator  # type: IoMediator
        self.app = app
        self.lastChars = [] # QT4 Workaround
        self.__enableQT4Workaround = False # QT4 Workaround
        self.shutdown = False
        # Guards every round-trip request/reply exchange on self.localDisplay.
        # python-xlib's request/reply sequence-number bookkeeping is not
        # thread-safe, and this connection is shared by eventThread
        # (__eventLoop), listenerThread (__flush_events), and whichever
        # thread calls public methods like mouse_location() directly (e.g.
        # the scripting API). Must exist before either thread starts.
        self.xlib_lock = threading.Lock()

        # Event loop
        self.eventThread = threading.Thread(target=self.__eventLoop)

        # Event listener
        self.listenerThread = threading.Thread(target=self.__flush_events_loop)

        self.__initMappings()

        # Set initial lock state
        self.__set_lock_keys_state()

        #move detection of key map changes to X event thread in order to have QT and GTK detection
        # if not common.USING_QT:
            # self.keyMap = Gdk.Keymap.get_default()
            # self.keyMap.connect("keys-changed", self.on_keys_changed)

        self.__ignoreRemap = False
        self.__lastKeyboardMapping = None
        #  Modifiers pressed again by restore_modifiers() and not yet let go by the user.
        self.__restored_keycodes = set()

        self.eventThread.start()
        self.listenerThread.start()

    @queue_method(queue)
    def flush(self):
        """
        Flush the X interface.
        """
        self.localDisplay.flush()
        self.lastChars = []

    def on_keys_changed(self, data=None):
        """
        Update interface when keyboard layout changes.
        """
        # A MappingNotify does not mean the mapping actually differs. Other clients
        # re-apply the same keyboard mapping wholesale, which is common, and
        # regrabbing every hotkey in response costs thousands of XGrabKey
        # round-trips. Compare against what we last saw before doing any of it.
        current = self.__get_keyboard_mapping()
        if current is not None and current == self.__lastKeyboardMapping:
            logger.debug("Keymap change event with no actual change - not regrabbing")
            return
        self.__lastKeyboardMapping = current

        if not self.__ignoreRemap:
            logger.debug("Recorded keymap change event")
            self.__ignoreRemap = True
            time.sleep(0.2)
            self.__ungrab_all_hotkeys()
            self.__delayedInitMappings()
        else:
            logger.debug("Ignored keymap change event")

    @queue_method(queue)
    def press_key(self, keyName):
        """
        Press passed keyName. 

        :param keyName: 
        """
        self.__sendKeyPressEvent(self.__lookupKeyCode(keyName), 0)

    @queue_method(queue)
    def release_key(self, keyName):
        self.__sendKeyReleaseEvent(self.__lookupKeyCode(keyName), 0)

    @queue_method(queue)
    def restore_modifiers(self, modifiers):
        """
        Press again those of the released modifiers that the user is still holding,
        so that the hotkey can be used again without letting go (#1252). A modifier
        that has been let go must stay up, or it would stick (#1226).
        """
        restored = []
        for modifier in modifiers:
            keycode = self.__lookupKeyCode(modifier)
            if not x11_key_state.is_physically_held(self.localDisplay, keycode):
                continue
            logger.debug("Restoring held modifier %s", modifier)
            xtest.fake_input(self.rootWindow, X.KeyPress, keycode)
            self.localDisplay.sync()
            self.__restored_keycodes.add(keycode)
            #  The user may have let go between the query and the press.
            self.__release_if_let_go(keycode)
            if keycode in self.__restored_keycodes:
                restored.append(modifier)
        if MENU_MODIFIERS.intersection(restored):
            self.__tap_control()

    def __tap_control(self):
        """
        Stops the restored key counting as pressed on its own when the user lets
        go, which would open the desktop menu or an application's menu bar.
        """
        controls = [self.__lookupKeyCode(key) for key in (Key.LEFTCONTROL, Key.RIGHTCONTROL)]
        if any(x11_key_state.is_physically_held(self.localDisplay, keycode) for keycode in controls):
            #  Releasing Control here would let go of the user's own.
            return
        xtest.fake_input(self.rootWindow, X.KeyPress, controls[0])
        xtest.fake_input(self.rootWindow, X.KeyRelease, controls[0])
        self.localDisplay.sync()

    def __release_if_let_go(self, keycode):
        """
        The XTEST keyboard keeps a restored key down after the user lets go, and it
        would then ignore the next press of that key. Release it there.
        """
        if keycode in self.__restored_keycodes and \
                not x11_key_state.is_physically_held(self.localDisplay, keycode):
            xtest.fake_input(self.rootWindow, X.KeyRelease, keycode)
            self.localDisplay.sync()
            self.__restored_keycodes.discard(keycode)

    @queue_method(queue)
    def handle_keypress(self, keyCode):
        focus = self.localDisplay.get_input_focus().focus

        modifier = self.__decodeModifier(keyCode)
        if modifier is not None:
            self.mediator.handle_modifier_down(modifier)
        else:
            window_info = self.mediator.windowInterface.get_window_info(focus)
            self.mediator.handle_keypress(keyCode, window_info)

    @queue_method(queue)
    def handle_keyrelease(self, keyCode):
        modifier = self.__decodeModifier(keyCode)
        if modifier is not None:
            self.mediator.handle_modifier_up(modifier)
            self.__release_if_let_go(keyCode)

    @queue_method(queue)
    def grab_keyboard(self):
        focus = self.localDisplay.get_input_focus().focus
        focus.grab_keyboard(True, X.GrabModeAsync, X.GrabModeAsync, X.CurrentTime)
        self.localDisplay.flush()

    @queue_method(queue)
    def ungrab_keyboard(self):
        self.localDisplay.ungrab_keyboard(X.CurrentTime)
        self.localDisplay.flush()

    def grab_hotkey(self, item):
        self.__enqueue_hotkey_grab_ungrab(item, grab=True)

    def ungrab_hotkey(self, item):
        newItem = copy.copy(item)
        self.__enqueue_hotkey_grab_ungrab(newItem, grab=False)

    def lookup_string(self, keyCode, shifted, numlock, altGrid):
        if keyCode == 0:
            return "<unknown>"

        keySym = self.localDisplay.keycode_to_keysym(keyCode, 0)

        if keySym in XK_TO_AK_NUMLOCKED and numlock and not (numlock and shifted):
            return XK_TO_AK_NUMLOCKED[keySym]

        elif keySym in XK_TO_AK_MAP:
            return XK_TO_AK_MAP[keySym]
        else:
            index = 0
            if shifted: index += 1
            if altGrid: index += 4
            try:
                return chr(self.localDisplay.keycode_to_keysym(keyCode, index))
            except ValueError:
                return "<code%d>" % keyCode

    @queue_method(queue)
    def send_string(self, string):
        """
        Send a string of printable characters.
        """
        logger.debug("Sending string: %r", string)
        # Determine if workaround is needed
        if not cm.ConfigManager.SETTINGS[cm_constants.ENABLE_QT4_WORKAROUND]:
            self.__checkWorkaroundNeeded()

        # First find out if any chars need remapping
        remapNeeded = self.__chars_need_remapping(string)
        # Now we know chars need remapping, do it
        self.__remap_characters(remapNeeded, string)

        focus = self.localDisplay.get_input_focus().focus

        for char in string:
            try:
                self.__send_keycode_for_char(char, focus)
            except Exception as e:
                logger.exception("Error sending char %r: %s", char, str(e))

        self.__ignoreRemap = False

    @queue_method(queue)
    def send_key(self, keyName):
        """
        Send a specific non-printing key, eg <up>, <left>, etc

        :param keyName: Name of the key IE <up>, <left>
        """
        logger.debug("Send special key: [%r]", keyName)
        self.__sendKeyCode(self.__lookupKeyCode(keyName))

    @queue_method(queue)
    def send_modified_key(self, keyName, modifiers):
        """
        Send a modified key (e.g. when emulating a hotkey)
        """
        logger.debug("Send modified key: modifiers: %s key: %s", modifiers, keyName)
        try:
            keyCode = self.__lookupKeyCode(keyName)
            self.__send_keycode_with_modifiers_pressed(keyCode,
                                                       modifiers)
        except Exception as e:
            logger.warning("Error sending modified key %r %r: %s", modifiers, keyName, str(e))

    @queue_method(queue)
    def fake_keypress(self, keyName):
        keyCode = self.__lookupKeyCode(keyName)
        xtest.fake_input(self.rootWindow, X.KeyPress, keyCode)
        self.localDisplay.sync()
        xtest.fake_input(self.rootWindow, X.KeyRelease, keyCode)
        self.localDisplay.sync()


    @queue_method(queue)
    def fake_keydown(self, keyName):
        keyCode = self.__lookupKeyCode(keyName)
        xtest.fake_input(self.rootWindow, X.KeyPress, keyCode)
        self.localDisplay.sync()

    @queue_method(queue)
    def fake_keyup(self, keyName):
        keyCode = self.__lookupKeyCode(keyName)
        xtest.fake_input(self.rootWindow, X.KeyRelease, keyCode)
        self.localDisplay.sync()

    @queue_method(queue)
    def send_mouse_click(self, xCoord, yCoord, button, relative):
        self._send_mouse_click_now(xCoord, yCoord, button, relative)

    def _send_mouse_click_now(self, xCoord, yCoord, button, relative):
        # Not queue_method-decorated: callers that are themselves already
        # running on this queue's own consumer thread (__eventLoop) --
        # e.g. IoMediator._send_string_selection(), invoked synchronously
        # from within handle_keypress()'s processing of the triggering
        # hotkey -- must call this directly instead of send_mouse_click().
        # The queued version only enqueues and returns immediately; the
        # actual click can't run until the CURRENT __eventLoop iteration
        # (the one processing the keypress that triggered the phrase)
        # returns control to queue.get(). Confirmed live: this made
        # _send_string_selection()'s later restore step overwrite the
        # PRIMARY selection back to its backup value before the enqueued
        # click ever fired, so the paste always delivered the old/backup
        # content instead of the intended string -- no delay of any
        # length before the restore could fix this, since the enqueued
        # task was never given a chance to run at all until the whole
        # call chain (including the wait) unwound first. Same class of
        # bug as uinput_interface.py's move_cursor()/_move_cursor_now().
        #
        # Get current pointer position so we can return it there
        pos = self.rootWindow.query_pointer()

        if relative:
            focus = self.localDisplay.get_input_focus().focus
            focus.warp_pointer(xCoord, yCoord)
            xtest.fake_input(focus, X.ButtonPress, button, x=xCoord, y=yCoord)
            xtest.fake_input(focus, X.ButtonRelease, button, x=xCoord, y=yCoord)
        else:
            self.rootWindow.warp_pointer(xCoord, yCoord)
            xtest.fake_input(self.rootWindow, X.ButtonPress, button, x=xCoord, y=yCoord)
            xtest.fake_input(self.rootWindow, X.ButtonRelease, button, x=xCoord, y=yCoord)

        self.rootWindow.warp_pointer(pos.root_x, pos.root_y)

        self.__flush()

    def _click_at_pointer_now(self, button):
        #  Not queued, for the same reason as _send_mouse_click_now().
        x, y = self.mouse_location()
        self._send_mouse_click_now(x, y, button, False)

    @queue_method(queue)
    def mouse_press(self, xCoord, yCoord, button):
        focus = self.localDisplay.get_input_focus().focus
        xtest.fake_input(focus, X.ButtonPress, button, x=xCoord, y=yCoord)
        self.__flush()

    @queue_method(queue)
    def mouse_release(self, xCoord, yCoord, button):
        focus = self.localDisplay.get_input_focus().focus
        xtest.fake_input(focus, X.ButtonRelease, button, x=xCoord, y=yCoord)
        self.__flush()

    def mouse_location(self):
        """Returns the location of the Mouse as (x,y)

        :return: Tuple of the Mouse Location(x,y)
        :rtype: tuple
        """
        with self.xlib_lock:
            pos = self.rootWindow.query_pointer()
            return (pos.root_x, pos.root_y)

    def any_key_pressed(self):
        """
        Return True if any key is currently held down.
        """
        with self.xlib_lock:
            return any(self.localDisplay.query_keymap())

    def relative_mouse_location(self, window=None):
        #return relative mouse location within given window
        with self.xlib_lock:
            if window==None:
                window = self.localDisplay.get_input_focus().focus
            pos = window.query_pointer()
            return (pos.win_x, pos.win_y)

    def scroll_down(self, number):
        for i in range(0, number):
            self.__scroll(Button.SCROLL_DOWN)

    def scroll_up(self, number):
        for i in range(0, number):
            self.__scroll(Button.SCROLL_UP)

    @queue_method(queue)
    def move_cursor(self, xCoord, yCoord, relative=False, relative_self=False):
        if relative:
            focus = self.localDisplay.get_input_focus().focus
            focus.warp_pointer(xCoord, yCoord)
            self.__flush()
            return

        if relative_self:
            pos = self.rootWindow.query_pointer()
            xCoord += pos.root_x
            yCoord += pos.root_y

        self.rootWindow.warp_pointer(xCoord,yCoord)
        self.__flush()

    @queue_method(queue)
    def send_mouse_click_relative(self, xoff, yoff, button):
        # Get current pointer position
        pos = self.rootWindow.query_pointer()

        xCoord = pos.root_x + xoff
        yCoord = pos.root_y + yoff

        self.rootWindow.warp_pointer(xCoord, yCoord)
        xtest.fake_input(self.rootWindow, X.ButtonPress, button, x=xCoord, y=yCoord)
        xtest.fake_input(self.rootWindow, X.ButtonRelease, button, x=xCoord, y=yCoord)

        self.rootWindow.warp_pointer(pos.root_x, pos.root_y)

        self.__flush()

    @queue_method(queue)
    def handle_mouseclick(self, button, x, y):
        # Sleep a bit to timing issues. A mouse click might change the active application.
        # If so, the switch happens asynchronously somewhere during the execution of the first two queries below,
        # causing the queried window title (and maybe the window class or even none of those) to be invalid.
        time.sleep(0.005)  # TODO: may need some tweaking
        window_info = self.mediator.windowInterface.get_window_info()

        if x is None and y is None:
            ret = self.localDisplay.get_input_focus().focus.query_pointer()
            self.mediator.handle_mouse_click(ret.root_x, ret.root_y, ret.win_x, ret.win_y, button, window_info)
        else:
            focus = self.localDisplay.get_input_focus().focus
            try:
                rel = focus.translate_coords(self.rootWindow, x, y)
                self.mediator.handle_mouse_click(x, y, rel.x, rel.y, button, window_info)
            except:
                self.mediator.handle_mouse_click(x, y, 0, 0, button, window_info)


    def cancel(self):
        logger.debug("XInterfaceBase: Try to exit event thread.")
        self.queue.put_nowait((None, None))
        logger.debug("XInterfaceBase: Event thread exit marker enqueued.")
        self.shutdown = True
        logger.debug("XInterfaceBase: self.shutdown set to True. This should stop the listener thread.")
        self.listenerThread.join()
        self.eventThread.join()
        self.localDisplay.flush()
        self.localDisplay.close()
        self.join()

    def __set_lock_keys_state(self):
        try:
            capslock_on, numlock_on = query_lock_state(
                self.localDisplay, self.rootWindow)
        except Exception:
            logger.exception("Failed to query lock state; falling back to LED mask")
            ledMask = self.localDisplay.get_keyboard_control().led_mask
            capslock_on = (ledMask & CAPSLOCK_LEDMASK) != 0
            numlock_on = (ledMask & NUMLOCK_LEDMASK) != 0
        self.mediator.set_modifier_state(Key.CAPSLOCK, capslock_on)
        self.mediator.set_modifier_state(Key.NUMLOCK, numlock_on)

    def __eventLoop(self):
        while True:
            method, args = self.queue.get()

            if method is None and args is None:
                break
            elif method is not None and args is None:
                logger.debug("__eventLoop: Got method {} with None arguments!".format(method))
            try:
                # Every queued method eventually round-trips on
                # self.localDisplay; serialize against listenerThread and
                # any thread calling public methods (e.g. mouse_location())
                # directly. See the note on self.xlib_lock in __init__.
                with self.xlib_lock:
                    method(*args)
            except Exception as e:
                logger.exception("Error in X event loop thread: {}".format(e))

            self.queue.task_done()

    def __enqueue(self, method: typing.Callable, *args):
        self.queue.put_nowait((method, args))

    @queue_method(queue)
    def __delayedInitMappings(self):
        self.__initMappings()
        self.__ignoreRemap = False

    def __get_keyboard_mapping(self):
        """
        The current core keyboard mapping, or None if it cannot be read.

        Returned as a comparable value so on_keys_changed() can tell a real
        keymap change from a re-application of the same mapping.
        """
        try:
            return self.localDisplay.get_keyboard_mapping(8, 248)
        except Exception:
            logger.exception("Could not read the keyboard mapping")
            return None

    def __initMappings(self):
        # Only open the X connection once. This is also called on every
        # keymap-change event (via __delayedInitMappings()), and used to
        # unconditionally call display.Display() here, opening a brand new
        # connection each time and leaking the previous one -- nothing ever
        # closed it, and nothing needed a new connection in the first place,
        # since re-querying the keymap/grabbing hotkeys works fine on the
        # existing one. Over enough keymap-change events (which can fire
        # from something as ordinary as another client re-applying the same
        # mapping) this exhausted the X server's client limit. See #1088.
        if getattr(self, "localDisplay", None) is None:
            self.localDisplay = display.Display()
            self.rootWindow = self.localDisplay.screen().root
            self.rootWindow.change_attributes(event_mask=X.SubstructureNotifyMask|X.StructureNotifyMask)

        self.__lastKeyboardMapping = self.__get_keyboard_mapping()
        self.__build_usable_offsets()
        self.__build_modifier_mask_mapping()

        self.__grab_ungrab_all_hotkeys(grab=True)
        self.localDisplay.flush()

        self.__availableKeycodes = self.__get_unused_keycodes()
        self.remappedChars = {}

        if logger.getEffectiveLevel() == logging.DEBUG:
            self.__keymap_test()

    def __build_usable_offsets(self):
        altList = self.localDisplay.keysym_to_keycodes(XK.XK_ISO_Level3_Shift)
        self.__usableOffsets = self._usable_offsets(altList)
        if len(self.__usableOffsets) > 2:
            logger.debug("Enabling sending using Alt-Grid")

    def __build_modifier_mask_mapping(self):
        self.modMasks = {}
        mapping = self.localDisplay.get_modifier_mapping()

        for ak, keySym in AK_TO_XK_MAP.items():
            if ak in MODIFIERS:
                keyCodeList = self.localDisplay.keysym_to_keycodes(keySym)
                found = False

                for keyCode, lvl in keyCodeList:
                    for index, mask in MASK_INDEXES:
                        if keyCode in mapping[index]:
                            self.modMasks[ak] = mask
                            found = True
                            break

                    if found: break
        logger.debug("Modifier masks: %r", self.modMasks)


    def __get_unused_keycodes(self):
        # --- get list of keycodes that are unused in the current keyboard mapping
        keyCode = 8
        avail = []
        for keyCodeMapping in self.localDisplay.get_keyboard_mapping(keyCode, 200):
            codeAvail = True
            for offset in keyCodeMapping:
                if offset != 0:
                    codeAvail = False
                    break

            if codeAvail:
                avail.append(keyCode)

            keyCode += 1
        return avail

    def __keymap_test(self):
        code = self.localDisplay.keycode_to_keysym(108, 0)
        for attr in XK.__dict__.items():
            if attr[0].startswith("XK"):
                if attr[1] == code:
                    logger.debug("Alt-Grid: %s, %s", attr[0], attr[1])

        logger.debug("X Server Keymap, listing unmapped keys.")
        for char in "\\|`1234567890-=~!@#$%^&*()qwertyuiop[]asdfghjkl;'zxcvbnm,./QWERTYUIOP{}ASDFGHJKL:\"ZXCVBNM<>?":
            keyCodeList = list(self.localDisplay.keysym_to_keycodes(ord(char)))
            if not keyCodeList:
                logger.debug("No mapping for [%s]", char)

    def __needsMutterWorkaround(self, item):
        if not item.modifiers or Key.SUPER not in item.modifiers:
            return False

        try:
            output = subprocess.check_output(["ps", "-eo", "command"]).decode()
        except subprocess.CalledProcessError:
            pass # since this is just a nasty workaround, if anything goes wrong just disable it
        else:
            lines = output.splitlines()

            for line in lines:
                if "gnome-shell" in line or "cinnamon" in line or "unity" in line:
                    return True

        return False

    def __grab_ungrab_all_hotkeys(self, grab=True):
        c = self.app.configManager
        hotkeys = c.hotKeys + c.hotKeyFolders

        # (un)grab global hotkeys in root window
        for item in c.globalHotkeys:
            if item.enabled:
                if grab:
                    self.__enqueue_grab(item)
                else:
                    self.__recursive_ungrab(item)
        # Grab hotkeys without a filter in root window
        for item in hotkeys:
            if item.get_applicable_regex() is None:
                if grab:
                    self.__enqueue_grab(item)
                else:
                    self.__recursive_ungrab(item)
        if grab:
            self.recurseTree(self.rootWindow, hotkeys)
        else:
            self.__recurse_tree_grab_ungrab(self.rootWindow, hotkeys, grab=False)

    def __enqueue_grab(self, item):
        self.__enqueue(self.__grabHotkey, item.hotKey, item.modifiers, self.rootWindow)
        if self.__needsMutterWorkaround(item):
            self.__enqueue(self.__grabRecurse, item, self.rootWindow, False)

    @queue_method(queue)
    def recurseTree(self, parent, hotkeys):
        self.__recurse_tree_grab_ungrab(parent, hotkeys, grab=True)

    @queue_method(queue)
    def __ungrab_all_hotkeys(self):
        """
        Ungrab all hotkeys in preparation for keymap change
        """
        self.__grab_ungrab_all_hotkeys(grab=False)

    def __recursive_ungrab(self, item):
        self.__ungrabHotkey(item.hotKey, item.modifiers, self.rootWindow)
        if self.__needsMutterWorkaround(item):
            self.__ungrabRecurse(item, self.rootWindow, False)

    def __recurse_tree_grab_ungrab(self, parent, hotkeys, grab=True):
        """
        (Un)grab matching hotkeys in all open child windows
        """
        try:
            children = parent.query_tree().children
        except:
            return # window has been destroyed

        for window in children:
            try:
                window_info = self.mediator.windowInterface.get_window_info(window, False)

                if window_info.wm_title or window_info.wm_class:
                    for item in hotkeys:
                        if item.get_applicable_regex() is not None and item._should_grab_on_window(window_info):
                            if grab:
                                self.__grabHotkey(item.hotKey, item.modifiers, window)
                                self.__grabRecurse(item, window, False)
                            else:
                                self.__ungrabHotkey(item.hotKey, item.modifiers, window)
                                self.__ungrabRecurse(item, window, False)

                self.__enqueue(self.__recurse_tree_grab_ungrab, window, hotkeys, grab)
            except:
                ungrab = "" if grab else "un"
                logger.exception("{}grab on window failed".format(ungrab))

    @queue_method(queue)
    def __grabHotkeysForWindow(self, window):
        """
        Grab all hotkeys relevant to the window

        Used when a new window is created
        """
        c = self.app.configManager
        hotkeys = c.hotKeys + c.hotKeyFolders
        window_info = self.mediator.windowInterface.get_window_info(window)
        for item in hotkeys:
            if item.get_applicable_regex() is not None and item._should_trigger_window_title(window_info):
                self.__enqueue(self.__grabHotkey, item.hotKey, item.modifiers, window)
            elif self.__needsMutterWorkaround(item):
                self.__enqueue(self.__grabHotkey, item.hotKey, item.modifiers, window)

    def __grabHotkey(self, key, modifiers, window):
        """
        Grab a specific hotkey in the given window
        """
        self.__grab_ungrab_hotkey(key, modifiers, window, grab=True)

    def __grab_ungrab_hotkey(self, key, modifiers, window, grab=True):
        """
        (Un)Grab a specific hotkey in the given window
        """
        un = "" if grab else "un"
        if common.ARGS.grabkey_logging:
            logger.debug("%sgrabbing hotkey: %r %r",
                     un, modifiers, key)
        try:
            keycode = self.__lookupKeyCode(key)
            # dlk3 - autokey/autokey #1066
            if keycode == 0:
                return
            masks = self.__build_modifier_mask(modifiers)
            for mask in masks:
                if grab:
                    window.grab_key(keycode, mask, True, X.GrabModeAsync, X.GrabModeAsync)
                else:
                    window.ungrab_key(keycode, mask)
        except Exception as e:
            logger.warning("Failed to %sgrab hotkey %r %r: %s",
                           un, modifiers, key, str(e))

    def __build_modifier_mask(self, modifiers):
        masks = []
        basemask = 0
        for mod in modifiers:
            basemask |= self.modMasks[mod]

        masks.append(basemask)

        if Key.NUMLOCK in self.modMasks:
            masks.append(basemask|self.modMasks[Key.NUMLOCK])
        if Key.CAPSLOCK in self.modMasks:
            masks.append(basemask|self.modMasks[Key.CAPSLOCK])
        if Key.CAPSLOCK in self.modMasks and Key.NUMLOCK in self.modMasks:
            masks.append(basemask|self.modMasks[Key.CAPSLOCK]|self.modMasks[Key.NUMLOCK])
        return masks

    def __enqueue_hotkey_grab_ungrab(self, item, grab=True):
        """
        If the hotkey has no filter regex, it is global and is (un)/grabbed recursively from the root window
        If it has a filter regex, iterate over all children of the root and (un)grab from matching windows
        """
        if grab:
            grab_func = self.__grabHotkey
            grab_recurse_func = self.__grabRecurse
        else:
            grab_func = self.__ungrabHotkey
            grab_recurse_func = self.__ungrabRecurse

        if item.get_applicable_regex() is None:
            self.__enqueue(grab_func, item.hotKey, item.modifiers, self.rootWindow)
            if self.__needsMutterWorkaround(item):
                self.__enqueue(grab_recurse_func, item, self.rootWindow, False)
        else:
            # Filtered items, including inverted ("all windows except...") ones, must
            # take the per-window walk rather than a root grab. An inverted filter
            # looks global, but grabbing on the root would consume the key in the very
            # windows the user excluded: the grab happens, then the filter is
            # re-checked at trigger time and declines to fire, so the keystroke is
            # swallowed and never reaches the application.
            self.__enqueue(grab_recurse_func, item, self.rootWindow)
        return

    def __grab_ungrab_recurse(self, item, parent, checkWinInfo=True, grab=True):
        try:
            children = parent.query_tree().children
        except:
            return # window has been destroyed

        for window in children:
            shouldTrigger = False

            if checkWinInfo:
                window_info = self.mediator.windowInterface.get_window_info(window, False)
                shouldTrigger = item._should_grab_on_window(window_info)

            if shouldTrigger or not checkWinInfo:
                if grab:
                    self.__grabHotkey(item.hotKey, item.modifiers, window)
                else:
                    self.__ungrabHotkey(item.hotKey, item.modifiers, window)
                self.__grab_ungrab_recurse(item, window, False, grab=grab)
            else:
                self.__grab_ungrab_recurse(item, window, grab=grab)

    def __grabRecurse(self, item, parent, checkWinInfo=True):
        self.__grab_ungrab_recurse(item, parent, checkWinInfo, grab=True)

    def __ungrabRecurse(self, item, parent, checkWinInfo=True):
        self.__grab_ungrab_recurse(item, parent, checkWinInfo, grab=False)

    def __ungrabHotkey(self, key, modifiers, window):
        """
        Ungrab a specific hotkey in the given window
        """
        self.__grab_ungrab_hotkey(key, modifiers, window, grab=False)

    @staticmethod
    def _usable_offsets(alt_list):
        """
        Which keysym offsets AutoKey can reach when sending.

        Offsets 0 and 1 are always available. Offsets 4 and 5 are the AltGr
        levels, reachable only if the keyboard actually has an AltGr key, that is
        a keycode whose own symbol is ISO_Level3_Shift.

        This used to require that key to be keycode 108 specifically, which is only
        true of a stock layout. A keyboard that puts ISO_Level3_Shift anywhere else
        was silently left with offsets (0, 1), so every character living on an AltGr
        level was treated as unreachable -- and __sendString then rewrote the
        keyboard mapping to borrow a spare keycode for it, without ever restoring it.
        """
        offsets = (0, 1)
        for code, offset in alt_list:
            if offset == 0:
                offsets += (4, 5)
                break
        return offsets

    def __findUsableKeycode(self, codeList):
        for code, offset in codeList:
            if offset in self.__usableOffsets:
                return code, offset

        return None, None

    def __chars_need_remapping(self, string):
        remapNeeded = False
        for char in string:
            usableCode, _ = self.__get_usable_char_keycode_and_offset(char)
            if usableCode is None and char not in self.remappedChars:
                remapNeeded = True
                break
        return remapNeeded

    def __remap_characters(self, remapNeeded, string):
        if remapNeeded:
            self.__ignoreRemap = True
            self.remappedChars = {}
            remapChars = []

            for char in string:
                usableCode, _ = self.__get_usable_char_keycode_and_offset(char)
                if usableCode is None:
                    remapChars.append(char)

            logger.debug("Characters requiring remapping: %r", remapChars)
            availCodes = self.__availableKeycodes
            logger.debug("Remapping with keycodes in the range: %r", availCodes)
            mapping = self.localDisplay.get_keyboard_mapping(8, 200)
            firstCode = 8

            for i in range(len(availCodes) - 1):
                code = availCodes[i]
                sym1 = 0
                sym2 = 0

                if len(remapChars) > 0:
                    char = remapChars.pop(0)
                    self.remappedChars[char] = (code, 0)
                    sym1 = ord(char)
                if len(remapChars) > 0:
                    char = remapChars.pop(0)
                    self.remappedChars[char] = (code, 1)
                    sym2 = ord(char)

                if sym1 != 0:
                    mapping[code - firstCode][0] = sym1
                    mapping[code - firstCode][1] = sym2

            mapping = [tuple(l) for l in mapping]
            self.localDisplay.change_keyboard_mapping(firstCode, mapping)
            self.localDisplay.flush()
            # Record what we just wrote, so the MappingNotify the server sends back
            # compares equal in on_keys_changed() and does not provoke a regrab.
            #
            # __ignoreRemap cannot do this on its own. It is cleared once the string
            # has finished sending, but the event arrives asynchronously and has been
            # observed to arrive roughly half a second later, by which time the flag
            # is already False and AutoKey treats its own remap as somebody else's.
            self.__lastKeyboardMapping = self.__get_keyboard_mapping()

    def __get_usable_char_keycode_and_offset(self, char):
        keyCodeList = self.localDisplay.keysym_to_keycodes(ord(char))
        keyCode, offset = self.__findUsableKeycode(keyCodeList)
        return keyCode, offset

    def __send_keycode_for_char(self, char, focus):
        # Offset encodes the modifiers needed to convert the base key press
        # into the desired result symbol.
        keyCode, offset = self.__get_usable_char_keycode_and_offset(char)
        if keyCode is not None:
            if offset == 0:
                if self.localDisplay.lookup_string(ord(char)) is None:
                    # No reasonable translation of key to string found
                    self.__sendByTypingAsUnicodePoint(char, focus)
                else:
                    self.__sendKeyCode(keyCode, theWindow=focus)
            if offset == 1:
                self.__send_keycode_with_modifiers_pressed(
                    keyCode, [Key.SHIFT], focus)
            if offset == 4:
                self.__send_keycode_with_modifiers_pressed(
                    keyCode, [Key.ALT_GR], focus)
            if offset == 5:
                self.__send_keycode_with_modifiers_pressed(
                    keyCode, [Key.SHIFT, Key.ALT_GR], focus)
        elif char in self.remappedChars:
            # Symbols remapped to virtual keys.
            keyCode, offset = self.remappedChars[char]
            if offset == 0:
                self.__sendKeyCode(keyCode, theWindow=focus)
            if offset == 1:
                self.__send_keycode_with_modifiers_pressed(
                    keyCode, [Key.SHIFT], focus)
        else:
            logger.warning("Unable to send character %r", char)

    def __sendByTypingAsUnicodePoint(self, char, focus):
        # Try typing this as Unicode: <control><shift>u + hex
        ukeyCodeList = self.localDisplay.keysym_to_keycodes(ord('u'))
        ukeyCode, uOffset = self.__findUsableKeycode(ukeyCodeList)
        self.__send_keycode_with_modifiers_pressed(ukeyCode, [Key.CONTROL, Key.SHIFT], focus)
        self.__send_char_as_hex_string(char)
        self.__sendKeyPressEvent(self.__lookupKeyCode(Key.ENTER), 0)

    def __send_char_as_hex_string(self, char):
        char_as_hex_string = '{:X}'.format(ord(char))
        for hex_char in char_as_hex_string:
            hexKeyCodeList = self.localDisplay.keysym_to_keycodes(ord(hex_char))
            hexKeyCode, hexOffset = self.__findUsableKeycode(hexKeyCodeList)
            self.__sendKeyCode(hexKeyCode)

    def __send_keycode_with_modifiers_pressed(self, keyCode, modifier_keys, focus=None):
        logger.debug("Send modified key: modifiers: %s key: %s", modifier_keys, keyCode)
        mask = 0
        for modkey in modifier_keys: mask |= self.modMasks[modkey]

        for modkey in modifier_keys: self.__sendKeyPressEvent(self.__lookupKeyCode(modkey), 0)
        if focus:
            self.__sendKeyCode(keyCode, mask, focus)
        else:
            self.__sendKeyCode(keyCode, mask)
        for modkey in modifier_keys: self.__sendKeyReleaseEvent(self.__lookupKeyCode(modkey), 0)


    @queue_method(queue)
    def __scroll(self, button):
        focus = self.localDisplay.get_input_focus().focus
        x,y = self.mouse_location()
        xtest.fake_input(self=focus, event_type=X.ButtonPress, detail=button, x=x, y=y)
        xtest.fake_input(self=focus, event_type=X.ButtonRelease, detail=button, x=x, y=y)
        self.__flush()

    def __flush(self):
        self.localDisplay.flush()
        self.lastChars = []


    def __flush_events_loop(self):
        logger.debug("__flushEvents: Entering event loop.")
        while True:
            try:
                self.__flush_events()
                if self.shutdown:
                    break
            except ConnectionClosedError:
                # Autokey does not properly exit on logout. It causes an infinite exception loop, accumulating stack
                # traces along. This acts like a memory leak, filling the system RAM until it hits an OOM condition.
                # TODO: implement a proper exit mechanic that gracefully exits AutoKey in this case.
                # Maybe react to a dbus message that announces the session end, before the X server forcefully closes
                # the connection.
                # See https://github.com/autokey/autokey/issues/198 for details
                logger.exception("__flush_events_loop: Connection to the X server closed. Forcefully exiting Autokey now.")
                import os
                os._exit(1)
            except Exception as e:
                logger.exception(
                    "Some exception occurred in the flush events loop: {}".format(e))
                pass
        logger.debug("Left event loop.")

    def __flush_events(self):
        # select() just waits on the raw socket fd; it doesn't touch
        # python-xlib's request/reply bookkeeping, so it stays outside the
        # lock (holding it here would block eventThread/scripting calls for
        # up to the full 1s timeout on every idle iteration).
        readable, _, _ = select.select([self.localDisplay], [], [], 1)
        time.sleep(1)
        if self.localDisplay in readable:
            createdWindows = []
            destroyedWindows = []

            with self.xlib_lock:
                for _ in range(self.localDisplay.pending_events()):
                    event = self.localDisplay.next_event()
                    if event.type == X.CreateNotify:
                        createdWindows.append(event.window)
                    if event.type == X.DestroyNotify:
                        destroyedWindows.append(event.window)
                    if event.type == X.MappingNotify:
                        logger.debug("X Mapping Event Detected")
                        self.on_keys_changed()

            for window in createdWindows:
                if window not in destroyedWindows:
                    self.__grabHotkeysForWindow(window)

    def __decodeModifier(self, keyCode):
        """
        Checks if the given keyCode is a modifier key. If it is, returns the modifier name
        constant as defined in the iomediator module. If not, returns C{None}
        """
        keyName = self.lookup_string(keyCode, False, False, False)
        if keyName in MODIFIERS:
            return keyName

        return None

    def __sendKeyCode(self, keyCode, modifiers=0, theWindow=None):
        if cm.ConfigManager.SETTINGS[cm_constants.ENABLE_QT4_WORKAROUND] or self.__enableQT4Workaround:
            self.__doQT4Workaround(keyCode)
        self.__sendKeyPressEvent(keyCode, modifiers, theWindow)
        self.__sendKeyReleaseEvent(keyCode, modifiers, theWindow)

    def __checkWorkaroundNeeded(self):
        focus = self.localDisplay.get_input_focus().focus
        window_info = self.mediator.windowInterface.get_window_info(focus)
        w = self.app.configManager.workAroundApps
        if w.match(window_info.wm_title) or w.match(window_info.wm_class):
            self.__enableQT4Workaround = True
        else:
            self.__enableQT4Workaround = False

    def __doQT4Workaround(self, keyCode):
        if len(self.lastChars) > 0:
            if keyCode in self.lastChars:
                self.localDisplay.flush()
                time.sleep(0.0125)

        self.lastChars.append(keyCode)

        if len(self.lastChars) > 10:
            self.lastChars.pop(0)

    def __send_key_press_release_event(self, keyCode, modifiers, theWindow=None,
                       press=True):
        """
        Generate an Event object for the keypress/keyrelease and send it to X11.
        """
        # Send to the given window, if any is given, or to the current
        # window focus, if not.
        if theWindow is None:
            focus = self.localDisplay.get_input_focus().focus
        else:
            focus = theWindow
        if press:
            event_ = event.KeyPress
        else:
            event_ = event.KeyRelease
        keyEvent = event_(
                                  detail=keyCode,
                                  time=X.CurrentTime,
                                  root=self.rootWindow,
                                  window=focus,
                                  child=X.NONE,
                                  root_x=1,
                                  root_y=1,
                                  event_x=1,
                                  event_y=1,
                                  state=modifiers,
                                  same_screen=1
                                  )
        focus.send_event(keyEvent)

    def __sendKeyPressEvent(self, keyCode, modifiers, theWindow=None):
        self.__send_key_press_release_event(keyCode, modifiers, theWindow)

    def __sendKeyReleaseEvent(self, keyCode, modifiers, theWindow=None):
        self.__send_key_press_release_event(keyCode, modifiers, theWindow, press=False)

    def __lookupKeyCode(self, char: str) -> int:
        if char in AK_TO_XK_MAP:
            return self.localDisplay.keysym_to_keycode(AK_TO_XK_MAP[char])
        elif char.startswith("<code"):
            return int(char[5:-1])
        else:
            try:
                return self.localDisplay.keysym_to_keycode(ord(char))
            except Exception as e:
                logger.error("Unknown key name: %s", char)
                raise



class XRecordInterface(XInterfaceBase, AbstractSysInterface):

    def initialise(self):
        self.recordDisplay = display.Display()
        self.__locksChecked = False

        # Check for record extension
        if not self.recordDisplay.has_extension("RECORD"):
            raise Exception("Your X-Server does not have the RECORD extension available/enabled.")

    def run(self):
        # Create a recording context; we only want key and mouse events
        self.ctx = self.recordDisplay.record_create_context(
                0,
                [record.AllClients],
                [{
                        'core_requests': (0, 0),
                        'core_replies': (0, 0),
                        'ext_requests': (0, 0, 0, 0),
                        'ext_replies': (0, 0, 0, 0),
                        'delivered_events': (0, 0),
                        'device_events': (X.KeyPress, X.ButtonPress), #X.KeyRelease,
                        'errors': (0, 0),
                        'client_started': False,
                        'client_died': False,
                }])

        # Enable the context; this only returns after a call to record_disable_context,
        # while calling the callback function in the meantime
        logger.info("XRecord interface thread starting")
        try:
            self.recordDisplay.record_enable_context(self.ctx, self.__processEvent)
        except Exception:
            # cancel() force-closed recordDisplay because record_disable_context()
            # didn't unblock this call in time (see #1202) -- the resulting
            # connection error is expected in that case, not a real failure.
            logger.debug("XRecord interface: recordDisplay closed while enabling context", exc_info=True)
            return
        # Finally free the context
        self.recordDisplay.record_free_context(self.ctx)
        self.recordDisplay.close()
        logger.info("XRecord interface shutting down")

    def cancel(self):
        self.localDisplay.record_disable_context(self.ctx)
        self.localDisplay.flush()
        # record_enable_context() (in run(), on this thread) only returns
        # once the disable above is processed by the X server. This can
        # race under Xvfb (see #1202): if the disable arrives before the
        # enable has registered, it has no effect, and this thread blocks
        # in record_enable_context() forever. Give it a bounded window,
        # then force the issue by closing the dedicated record connection
        # out from under the blocked read.
        self.join(timeout=3)
        if self.is_alive():
            logger.warning(
                "XRecordInterface: listener thread still alive 3s after "
                "record_disable_context(); forcing recordDisplay closed "
                "to unblock it (see #1202)")
            try:
                self.recordDisplay.close()
            except Exception:
                logger.exception("Error force-closing recordDisplay to unblock listener thread")
        XInterfaceBase.cancel(self)

    def __processEvent(self, reply):
        if reply.category != record.FromServer:
            return
        if reply.client_swapped:
            return
        if not len(reply.data) or str_or_bytes_to_bytes(reply.data)[0] < 2:
            # not an event
            return

        data = reply.data
        while len(data):
            event, data = rq.EventField(None).parse_binary_value(data, self.recordDisplay.display, None, None)
            if event.type == X.KeyPress:
                self.handle_keypress(event.detail)
            elif event.type == X.KeyRelease:
                self.handle_keyrelease(event.detail)
            elif event.type == X.ButtonPress:
                self.handle_mouseclick(event.detail, event.root_x, event.root_y)


class AtSpiInterface(XInterfaceBase, AbstractSysInterface):

    def initialise(self):
        self.registry = pyatspi.Registry

    def start(self):
        logger.info("AT-SPI interface thread starting")
        self.registry.registerKeystrokeListener(self.__processKeyEvent, mask=pyatspi.allModifiers())
        self.registry.registerEventListener(self.__processMouseEvent, 'mouse:button')

    def cancel(self):
        self.registry.deregisterKeystrokeListener(self.__processKeyEvent, mask=pyatspi.allModifiers())
        self.registry.deregisterEventListener(self.__processMouseEvent, 'mouse:button')
        self.registry.stop()
        XInterfaceBase.cancel(self)

    def __processKeyEvent(self, event):
        if event.type == pyatspi.KEY_PRESSED_EVENT:
            self.handle_keypress(event.hw_code)
        else:
            self.handle_keyrelease(event.hw_code)

    def __processMouseEvent(self, event):
        if event.type[-1] == 'p':
            button = int(event.type[-2])
            self.handle_mouseclick(button, event.detail1, event.detail2)

    def __pumpEvents(self):
        pyatspi.Registry.pumpQueuedEvents()
        return True


from autokey.model.key import Key, MODIFIERS, MAPPED_UNIVERSAL_MODIFIERS

#  Modifiers that make the desktop or application open a menu when pressed and released on their own.
MENU_MODIFIERS = frozenset(
    modifier for universal in (Key.ALT, Key.SUPER, Key.HYPER, Key.META)
    for modifier in [universal] + MAPPED_UNIVERSAL_MODIFIERS[universal])
import autokey.configmanager.configmanager as cm

XK.load_keysym_group('xkb')

XK_TO_AK_MAP = {
    
    # XK.XK_Shift_L: Key.SHIFT,
    XK.XK_Shift_L: Key.LEFTSHIFT,
    XK.XK_Shift_R: Key.RIGHTSHIFT,

    # XK.XK_Control_L: Key.CONTROL,
    XK.XK_Control_L: Key.LEFTCONTROL,
    XK.XK_Control_R: Key.RIGHTCONTROL,

    # XK.XK_Alt_L: Key.ALT,
    XK.XK_Alt_L: Key.LEFTALT,
    XK.XK_Alt_R: Key.RIGHTALT,
    
    # XK.XK_Super_L: Key.SUPER,
    XK.XK_Super_L: Key.LEFTSUPER,
    XK.XK_Super_R: Key.RIGHTSUPER,

    # XK.XK_Hyper_L: Key.HYPER,
    XK.XK_Hyper_L: Key.LEFTHYPER,
    XK.XK_Hyper_R: Key.RIGHTHYPER,

    # XK.XK_Meta_L: Key.META,
    XK.XK_Meta_L: Key.LEFTMETA,
    XK.XK_Meta_R: Key.RIGHTMETA,

    XK.XK_Caps_Lock: Key.CAPSLOCK,
    XK.XK_Num_Lock: Key.NUMLOCK,

    #SPACE: Key.SPACE,
    XK.XK_Tab: Key.TAB,

    XK.XK_Left: Key.LEFT,
    XK.XK_Right: Key.RIGHT,
    XK.XK_Up: Key.UP,
    XK.XK_Down: Key.DOWN,

    XK.XK_Return: Key.ENTER,
    XK.XK_BackSpace: Key.BACKSPACE,
    XK.XK_Scroll_Lock: Key.SCROLL_LOCK,
    XK.XK_Print: Key.PRINT_SCREEN,
    XK.XK_Pause: Key.PAUSE,
    XK.XK_Menu: Key.MENU,

    XK.XK_F1: Key.F1,
    XK.XK_F2: Key.F2,
    XK.XK_F3: Key.F3,
    XK.XK_F4: Key.F4,
    XK.XK_F5: Key.F5,
    XK.XK_F6: Key.F6,
    XK.XK_F7: Key.F7,
    XK.XK_F8: Key.F8,
    XK.XK_F9: Key.F9,
    XK.XK_F10: Key.F10,
    XK.XK_F11: Key.F11,
    XK.XK_F12: Key.F12,
    XK.XK_F13: Key.F13,
    XK.XK_F14: Key.F14,
    XK.XK_F15: Key.F15,
    XK.XK_F16: Key.F16,
    XK.XK_F17: Key.F17,
    XK.XK_F18: Key.F18,
    XK.XK_F19: Key.F19,
    XK.XK_F20: Key.F20,
    XK.XK_F21: Key.F21,
    XK.XK_F22: Key.F22,
    XK.XK_F23: Key.F23,
    XK.XK_F24: Key.F24,
    XK.XK_F25: Key.F25,
    XK.XK_F26: Key.F26,
    XK.XK_F27: Key.F27,
    XK.XK_F28: Key.F28,
    XK.XK_F29: Key.F29,
    XK.XK_F30: Key.F30,
    XK.XK_F31: Key.F31,
    XK.XK_F32: Key.F32,
    XK.XK_F33: Key.F33,
    XK.XK_F34: Key.F34,
    XK.XK_F35: Key.F35,

    XK.XK_Escape: Key.ESCAPE,

    XK.XK_Insert: Key.INSERT,
    XK.XK_Delete: Key.DELETE,
    XK.XK_Home: Key.HOME,
    XK.XK_End: Key.END,
    XK.XK_Page_Up: Key.PAGE_UP,
    XK.XK_Page_Down: Key.PAGE_DOWN,

    XK.XK_KP_Insert: Key.NP_INSERT,
    XK.XK_KP_Delete: Key.NP_DELETE,
    XK.XK_KP_End: Key.NP_END,
    XK.XK_KP_Down: Key.NP_DOWN,
    XK.XK_KP_Page_Down: Key.NP_PAGE_DOWN,
    XK.XK_KP_Left: Key.NP_LEFT,
    XK.XK_KP_Begin: Key.NP_5,
    XK.XK_KP_Right: Key.NP_RIGHT,
    XK.XK_KP_Home: Key.NP_HOME,
    XK.XK_KP_Up: Key.NP_UP,
    XK.XK_KP_Page_Up: Key.NP_PAGE_UP,
    XK.XK_KP_Divide: Key.NP_DIVIDE,
    XK.XK_KP_Multiply: Key.NP_MULTIPLY,
    XK.XK_KP_Add: Key.NP_ADD,
    XK.XK_KP_Subtract: Key.NP_SUBTRACT,
    XK.XK_KP_Enter: Key.ENTER,
    XK.XK_space: ' ',
    XK.XK_ISO_Level3_Shift: Key.ALT_GR,
    }

AK_TO_XK_MAP = dict((v,k) for k, v in XK_TO_AK_MAP.items())

AK_TO_XK_MAP[Key.SHIFT] = XK.XK_Shift_L
AK_TO_XK_MAP[Key.CONTROL] = XK.XK_Control_L
AK_TO_XK_MAP[Key.ALT] = XK.XK_Alt_L
AK_TO_XK_MAP[Key.SUPER] = XK.XK_Super_L
AK_TO_XK_MAP[Key.HYPER] = XK.XK_Hyper_L
AK_TO_XK_MAP[Key.META] = XK.XK_Meta_L

XK_TO_AK_NUMLOCKED = {
           XK.XK_KP_Insert: "0",
           XK.XK_KP_Delete: ".",
           XK.XK_KP_End: "1",
           XK.XK_KP_Down: "2",
           XK.XK_KP_Page_Down: "3",
           XK.XK_KP_Left: "4",
           XK.XK_KP_Begin: "5",
           XK.XK_KP_Right: "6",
           XK.XK_KP_Home: "7",
           XK.XK_KP_Up: "8",
           XK.XK_KP_Page_Up: "9",
           XK.XK_KP_Divide: "/",
           XK.XK_KP_Multiply: "*",
           XK.XK_KP_Add: "+",
           XK.XK_KP_Subtract: "-",
           XK.XK_KP_Enter: Key.ENTER
           }
