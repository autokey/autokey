# items avaliable on inputevents
# https://python-evdev.readthedocs.io/en/latest/apidoc.html#evdev.events.InputEvent
# sec, usec, type, code, value

import typing
import threading
import queue
import os
import grp
import pwd
import evdev
import pyudev
import time
import select
import random
import re
import pathlib
import string
import subprocess

from autokey.model.button import Button
from autokey.model.phrase import SendMode
from autokey.model.key import Key

import evdev
from evdev import ecodes as e

from autokey.autokey_app import AutokeyApplication

logger = __import__("autokey.logger").logger.get_logger(__name__)

from autokey.sys_interface.abstract_interface import AbstractSysInterface, AbstractMouseInterface, queue_method
import autokey.configmanager.configmanager as cm
import autokey.configmanager.configmanager_constants as cm_constants
from autokey import common
if common.DESKTOP == 'KDE':
    from autokey.kde_interface import KdeMouseInterface as MouseReadInterface
else:
    from autokey.gnome_interface import GnomeMouseReadInterface as MouseReadInterface

#TODO when exiting the thread waits for one more signal and that signal repeats  for a bit during exit
#  Put a timeout on the select in __flush_events() so that it would not
#  block forever waiting for a keypress after a self.ui device has been closed.
#  This matches how things are done in the equivalent function in the X11
#  interface.py module.

# Digitizer/stylus button codes (BTN_TOOL_PEN..BTN_TOOL_QUADTAP, BTN_TOUCH,
# BTN_STYLUS, BTN_STYLUS2 -- evdev codes 320-337). AutoKey has no legitimate
# use for these; see _merge_uinput_capabilities() for why they must be
# filtered out.
_DIGITIZER_BUTTON_CODES = range(320, 338)


def _merge_uinput_capabilities(device_paths, name):
    """Create a uinput device with the combined capabilities of the given input devices."""
    return evdev.UInput(events=_merged_event_capabilities(device_paths), name=name)


def _merged_event_capabilities(device_paths):
    """
    The combined capabilities of the given input devices, as evdev.UInput wants them. This is
    like evdev.UInput.from_device(), but works around two issues that can
    make libinput silently ignore the resulting combined device on Wayland,
    dropping every keystroke and mouse event AutoKey generates with no
    error from AutoKey itself (see issue #1247):

    1. evdev.UInput.from_device() copies ABS axis info verbatim from each
       source device. A device with absolute positioning but no real
       physical DPI concept -- a VM's guest-integration mouse is a common
       example -- often reports its ABS_X/ABS_Y resolution as 0. libinput
       rejects a device whose ABS axes have zero resolution.
    2. If any grabbed device also contributes digitizer/stylus button
       codes, the combination of ABS axes + those buttons makes
       libinput's device-type heuristic classify the merged device as a
       graphics tablet. Fixing only the resolution still leaves the
       device tablet-classified, so its EV_KEY events route through
       libinput's tablet input path instead of the normal keyboard path --
       both issues must be fixed together.

    Confirmed live via `libinput list-devices`: without this, AutoKey's
    own combined device is reported as "libinput bug: missing tablet
    capabilities: resolution. Ignoring this device."; with it, the same
    device correctly reports "Capabilities: keyboard pointer".
    """
    device_instances = [evdev.InputDevice(str(p)) for p in device_paths]
    all_capabilities = {}
    for dev in device_instances:
        for ev_type, ev_codes in dev.capabilities().items():
            all_capabilities.setdefault(ev_type, set()).update(ev_codes)

    for filtered_type in (e.EV_SYN, e.EV_FF):
        all_capabilities.pop(filtered_type, None)

    if e.EV_ABS in all_capabilities:
        all_capabilities[e.EV_ABS] = {
            (code, absinfo._replace(resolution=1)) if absinfo.resolution == 0 else (code, absinfo)
            for code, absinfo in all_capabilities[e.EV_ABS]
        }

    if e.EV_KEY in all_capabilities:
        all_capabilities[e.EV_KEY] = {
            code for code in all_capabilities[e.EV_KEY] if code not in _DIGITIZER_BUTTON_CODES
        }

    return all_capabilities


def _uinput_capabilities(ui, device_paths):
    """
    The capabilities of the uinput device we just created, with event names resolved.

    evdev answers this by opening the new device's node in /dev/input, which it only finds once udev has made it
    accessible. It waits up to two seconds for that and then gives up, and the lookup was seen to fail that way on a
    healthy system, which stopped AutoKey from starting. Nothing else here needs the node, as events are written
    through the file descriptor, so fall back to the capabilities the device was created with.
    """
    try:
        return ui.capabilities(verbose=True)
    except evdev.uinput.UInputError as ex:
        logger.warning("Could not open the node of the new uinput device (%s), "
                       "using the capabilities it was created with instead.", ex)
        return dict(evdev.util.resolve_ecodes_dict(_merged_event_capabilities(device_paths)))


# Letter-key codes (e.KEY_A..e.KEY_Z, not contiguous -- built from the names
# since QWERTY keycodes aren't numbered alphabetically) used by
# _is_keyboard_by_capabilities() below.
_LETTER_KEYCODES = frozenset(getattr(e, "KEY_" + ch) for ch in string.ascii_uppercase)
# Real keyboards report essentially all 26 letters; requiring most of them
# avoids misclassifying a remote control or a device with a handful of
# media-key buttons as a full keyboard.
_KEYBOARD_LETTER_THRESHOLD = 20


def _is_keyboard_by_capabilities(dev) -> bool:
    """
    Fallback keyboard detection for a device whose evdev name doesn't
    contain "keyboard" (e.g. "Logitech G915", "Razer BlackWidow") and
    isn't listed in the user's config file -- see issue #1003. Without
    this, grab_multiple_devices() finds no keyboard for such a device and
    AutoKey exits outright rather than just missing one device.
    """
    key_codes = set(dev.capabilities().get(e.EV_KEY, ()))
    return len(_LETTER_KEYCODES & key_codes) >= _KEYBOARD_LETTER_THRESHOLD


def _is_mouse_by_capabilities(dev) -> bool:
    """
    Fallback mouse detection for a device whose evdev name doesn't contain
    "mouse" and isn't listed in the user's config file -- see issue #1003.
    Requires a left-click button plus relative X/Y motion, matching a
    real mouse; this deliberately does not match touchpads or other
    absolute pointing devices, the same scope as the existing name-based
    check.
    """
    capabilities = dev.capabilities()
    key_codes = set(capabilities.get(e.EV_KEY, ()))
    rel_codes = set(capabilities.get(e.EV_REL, ()))
    return e.BTN_LEFT in key_codes and e.REL_X in rel_codes and e.REL_Y in rel_codes


class UInputInterface(threading.Thread, MouseReadInterface, AbstractSysInterface):
    """
    god this is complicated lol
    """

    #  Physical keys are passed through to the same output device AutoKey sends from,
    #  so a held modifier applies to everything sent after it (#1276).
    held_modifiers_apply_to_sent_keys = True

    inv_map = {}
    char_map = {
        "/":"KEY_SLASH", "'":"KEY_APOSTROPHE", ",":"KEY_COMMA", ".":"KEY_DOT", ";":"KEY_SEMICOLON",
        "[":"KEY_LEFTBRACE", "]":"KEY_RIGHTBRACE", "\\":"KEY_BACKSLASH", "=":"KEY_EQUAL", "-":"KEY_MINUS", "`": "KEY_GRAVE",
        " ":"KEY_SPACE", "\t": "KEY_TAB","\n": "KEY_ENTER"
    }
    #define as the left versions
    shift_key = 42
    ctrl_key = 29
    alt_key = 56
    meta_key = 125
    #TODO other modifiers
    #altgr_key
    #TODO should this be raw scan code or evdev equivalent? evdev makes more sense to me here
    #string.printable;
    #0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ!"#$%&\'()*+,-./:;<=>?@[\\]^_`{|}~ \t\n\r\x0b\x0c
    #
    shifted_chars = {
        "!":"KEY_1", "@":"KEY_2", "#":"KEY_3", "$":"KEY_4", "%":"KEY_5", "^":"KEY_6", "&": "KEY_7", "*": "KEY_8", "(":"KEY_9", ")":"KEY_0",
        "\"":"KEY_APOSTROPHE", ">": "KEY_DOT", "<": "KEY_COMMA", ":":"KEY_SEMICOLON", "{": "KEY_LEFTBRACE", "}": "KEY_RIGHTBRACE",
        "?": "KEY_SLASH", "+": "KEY_EQUAL", "_":"KEY_MINUS", "~":"KEY_GRAVE", "|":"KEY_BACKSLASH"
    }
    #  The reverse of shifted_chars: the symbol a key types while Shift is held.  Like shifted_chars, this
    #  assumes a US keyboard layout, since evdev key codes are physical keys with no layout information.
    shifted_symbol_for_key = {key_name: symbol for symbol, key_name in shifted_chars.items()}

    """
    str(AutoKey): str(evdev KEY_XXXX)
    """
    autokey_map = {
        "<left>": "KEY_LEFT", "<right>": "KEY_RIGHT", "<up>": "KEY_UP", "<down>": "KEY_DOWN",
        "<home>": "KEY_HOME", "<end>": "KEY_END", "<page_up>": "KEY_PAGEUP", "<page_down>": "KEY_PAGEDOWN",

        # universal modifiers
        "<shift>": "KEY_LEFTSHIFT", "<ctrl>": "KEY_LEFTCTRL", "<alt>": "KEY_LEFTALT",
        "<meta>": "KEY_LEFTMETA", "<hyper>": "KEY_LEFTMETA", "<super>": "KEY_LEFTMETA",

        # left modifiers
        "<left_shift>": "KEY_LEFTSHIFT", "<left_ctrl>": "KEY_LEFTCTRL", "<left_alt>": "KEY_LEFTALT", "<left_meta>": "KEY_LEFTMETA", "<left_hyper>": "KEY_LEFTMETA",

        # right modifiers
        "<right_shift>": "KEY_RIGHTSHIFT", "<right_ctrl>": "KEY_RIGHTCTRL", "<right_alt>": "KEY_RIGHTALT", "<right_meta>": "KEY_RIGHTMETA", "<right_hyper>": "KEY_RIGHTMETA",

        "<backspace>": "KEY_BACKSPACE",


        "<enter>": "KEY_ENTER", "\n": "KEY_ENTER",
        "<tab>": "KEY_TAB", "\t": "KEY_TAB",
        "<escape>": "KEY_ESCAPE"
    }

    """
    str(evdev KEY_XXXX): str(AutoKey)
    """
    inv_autokey_map = {}

    uinput_modifiers_to_ak_map = {

        "KEY_LEFTSHIFT" : Key.LEFTSHIFT,
        "KEY_RIGHTSHIFT" : Key.RIGHTSHIFT,

        "KEY_LEFTCTRL": Key.LEFTCONTROL,
        "KEY_RIGHTCTRL": Key.RIGHTCONTROL,

        "KEY_LEFTALT": Key.LEFTALT,
        "KEY_RIGHTALT": Key.RIGHTALT,

        "KEY_LEFTMETA": Key.LEFTMETA,
        "KEY_RIGHTMETA": Key.RIGHTMETA,

    }

    uinput_keys_to_ak_map = {
        "KEY_LEFT": Key.LEFT,
        "KEY_RIGHT": Key.RIGHT,
        "KEY_UP": Key.UP,
        "KEY_DOWN": Key.DOWN,

        "KEY_HOME": Key.HOME,
        "KEY_END": Key.END,
        "KEY_PAGEUP": Key.PAGE_UP,
        "KEY_PAGEDOWN": Key.PAGE_DOWN,

        "KEY_BACKSPACE": Key.BACKSPACE,

        "KEY_ENTER": Key.ENTER,
        "KEY_TAB": Key.TAB,

        "KEY_ESC": Key.ESCAPE,

        "KEY_F1": Key.F1,
        "KEY_F2": Key.F2,
        "KEY_F3": Key.F3,
        "KEY_F4": Key.F4,
        "KEY_F5": Key.F5,
        "KEY_F6": Key.F6,
        "KEY_F7": Key.F7,
        "KEY_F8": Key.F8,
        "KEY_F9": Key.F9,
        "KEY_F10": Key.F10,
        "KEY_F11": Key.F11,
        "KEY_F12": Key.F12,

    }


    translation_map = {
        "slash": "/", "apostrophe": "'", "comma": ",", "dot": ".", "semicolon": ";",
        "space": " ", "tab": "\t", "enter": "\n",
        "backslash": "\\", "equal": "=", "minus": "-", "grave": "`",
        "leftbrace": "[", "rightbrace": "]",
    }

    btn_map = {
        Button.LEFT: [e.BTN_LEFT, 0x90001],
        Button.RIGHT: [e.BTN_RIGHT, 0x90002],
        Button.MIDDLE: [e.BTN_MIDDLE, 0x90003],
        Button.BACKWARD: [e.BTN_SIDE, 0x90004],
        Button.FORWARD: [e.BTN_EXTRA, 0x90005],
    }
    inv_btn_map = {
        "BTN_LEFT": Button.LEFT,
        "BTN_RIGHT": Button.RIGHT,
        "BTN_MIDDLE": Button.MIDDLE,
        "BTN_SIDE": Button.BACKWARD,
        "BTN_EXTRA": Button.FORWARD,
    }

    queue = queue.Queue()

    def __init__(self, mediator, app):
        threading.Thread.__init__(self)
        self.setDaemon(True)
        self.setName("UInputInterface-thread")
        self.mediator = mediator  #  type - IoMediator
        self.app = app            #  type - AutokeyApplication
        self.shutdown = False
        self.sending = False
        #  Keys whose press was forwarded to the compositor, and releases of those keys that arrived
        #  while a script was sending and so could not be forwarded yet. See __forward_physical_event().
        self._keys_passed_through = set()
        self._releases_during_send = []
        self._send_lock = threading.Lock()
        #  Keys held on each grabbed keyboard, by fd, as told by the events read from it. See __note_key_state().
        self._keys_down = {}
        #  support multiple keyboards/mice
        self.keyboards = []
        self.mice = []
        self.device_paths = []
        #self.keyboard = None
        #self.mouse = None
        self.capabilities = None
        #  Guards replacing self.ui, which the hotplug (udev) thread does while other threads write to it.
        self._ui_lock = threading.RLock()
        #  Consecutive failures to pass a keystroke through self.ui; see __pass_through_event().
        self._ui_write_failures = 0
        time.sleep(1)

        # Event loop
        self.eventThread = threading.Thread(target=self.__eventLoop)

        ### UINPUT init
        self.validate()

        #self.grab_devices()

        # support multiple keyboards/mice
        self.grab_multiple_devices()
        logger.debug("The following devices are available on this system:\n\t{}".format('\n\t'.join([ dev.name for dev in self.get_devices() ])))
        logger.debug("I grabbed these devices from that list: \n\t{}".format('\n\t'.join([ dev.name for dev in self.keyboards + self.mice ])))
        self.__watch_for_new_devices()

        try:
            # mouse = "/dev/input/event12"
            # keyboard = "/dev/input/event4"
            # creating a uinput device with the combined capabilities of the user's mouse and keyboard
            # this will undoubtedly cause issues if user attempts to send signals not supported by their devices
            self.ui = _merge_uinput_capabilities(self.device_paths, "autokey mouse and keyboard")
            self.capabilities = _uinput_capabilities(self.ui, self.device_paths)
            logger.debug("UInput device capabilities: {}".format(self.capabilities))
            logger.info("Supports ABS Movement: {}".format(self.supports_abs()))
            logger.info("Supports REL Movement: {}".format(self.supports_rel()))
        except Exception as ex:
            logger.error("Unable to create UInput device. {}".format(ex))
            logger.error("Check out how to resolve this issue here: https://github.com/philipl/evdevremapkeys/issues/24")
            raise Exception
            #print("Unable to create UInput device. {}".format(ex))

        MouseReadInterface.__init__(self)
        logger.debug("Screen size: {}".format(self.mediator.windowInterface.get_screen_size()))

        self.inv_map = self.__reverse_mapping(e.keys)
        self.inv_autokey_map = self.__reverse_mapping(self.autokey_map)
        logger.debug("Inverted Map:", self.inv_map)

        # Event listener
        self.listenerThread = threading.Thread(target=self.__flush_events_loop)

        self.__initMappings()

        self.eventThread.start()
        self.listenerThread.start()

    def __replace_ui(self):
        """
        Replace the fake uinput device with one matching the current set of grabbed devices.

        The new device is created before the old one is closed, and the swap happens under a lock,
        so self.ui is never a closed device.  If creating the new device fails, the old one stays
        in place and the exception propagates.
        """
        new_ui = _merge_uinput_capabilities(self.device_paths, "autokey mouse and keyboard")
        with self._ui_lock:
            old_ui = getattr(self, "ui", None)
            self.ui = new_ui
        if old_ui is not None:
            try:
                old_ui.close()
            except Exception as ex:
                logger.warning("Unable to close the previous uinput device: {}".format(ex))

    #  support multiple keyboards/mice
    #  Watch for new USB or Bluetooth devices to be added to the system and rerun
    #  grab_multiple_devices() and reset the fake uinput device when they are
    def __watch_for_new_devices(self):
        #  Handler runs in its own thread when it's invoked by monitor
        def event_handler(action, device):
            if action == 'bind':
                logger.info("UDEV reports that a new device was added to the system, checking to see if it is a keyboard or mouse to grab.")
                try:
                    self.grab_multiple_devices()
                    self.__replace_ui()
                except Exception:
                    #  Keep running with the existing, still-open, self.ui rather than killing this thread.
                    logger.exception("Unable to adapt to the newly added device; keeping the current input devices.")
                    return
                logger.debug("Devices grabbed: \"{}\"".format('\", \"'.join([ dev.name for dev in self.keyboards + self.mice ])))

        monitor = pyudev.Monitor.from_netlink(pyudev.Context())

        #  Tell the monitor only want to see events from these UDEV "subsystems"
        monitor.filter_by('usb')
        monitor.filter_by('hidraw')  # Covers bluetooth devices

        self.udev_observer = pyudev.MonitorObserver(monitor, event_handler)
        self.udev_observer.start()

    #  support multiple keyboards/mice
    def grab_multiple_devices(self):
        ### UINPUT Listener one for keyboard and eventually one for mouse
        # creating this before creating the new uinput device !important
        devices = self.get_devices()

        for dev in devices:
            #logger.debug(f"Found device: {dev.name}")
            #  Never grab AutoKey's own fake uinput device.  It must not be closed here: it is the live
            #  output device that every keystroke is passed through, and closing it makes all
            #  writes fail until it is recreated (issue #1333).
            if dev.name == 'autokey mouse and keyboard':
                continue
            #  Ignore devices already grabbed during prior calls to this method
            if dev.path in self.device_paths:
                #logger.debug('This device has already been grabbed')
                continue

            if re.search("keyboard", dev.name, re.IGNORECASE):
                try:
                    #logger.debug("Device has the word \"keyboard\" as part of its name, grabbing it.")
                    keyboard = self.grab_device(devices, dev.name)
                    self.__grab_keyboard_when_idle(keyboard)
                    self.keyboards.append(keyboard)
                    self.device_paths.append(keyboard.path)
                    #logger.debug("Keyboard: {}, Path: {}".format(keyboard.name, keyboard.path))
                except Exception as error:
                    logger.error(f"Could not grab keyboard device \"{dev.name}\" from list of devices found on system: {error}")
            elif re.search("mouse", dev.name, re.IGNORECASE):
                try:
                    #logger.debug("Device has the word \"mouse\" as part of its name, grabbing it.")
                    mouse = self.grab_device(devices, dev.name)
                    self.mice.append(mouse)
                    self.device_paths.append(mouse.path)
                    #logger.debug("Mouse: {}, Path: {}".format(mouse.name, mouse.path))
                except Exception as error:
                    logger.error(f"Could not grab mouse device  \"{dev.name}\" from list of devices found on system: {error}")
            elif _is_keyboard_by_capabilities(dev):
                try:
                    #logger.debug("Device's capabilities look like a keyboard, grabbing it.")
                    keyboard = self.grab_device(devices, dev.name)
                    self.__grab_keyboard_when_idle(keyboard)
                    self.keyboards.append(keyboard)
                    self.device_paths.append(keyboard.path)
                    #logger.debug("Keyboard: {}, Path: {}".format(keyboard.name, keyboard.path))
                except Exception as error:
                    logger.error(f"Could not grab keyboard device \"{dev.name}\" detected by capabilities: {error}")
            elif _is_mouse_by_capabilities(dev):
                try:
                    #logger.debug("Device's capabilities look like a mouse, grabbing it.")
                    mouse = self.grab_device(devices, dev.name)
                    self.mice.append(mouse)
                    self.device_paths.append(mouse.path)
                    #logger.debug("Mouse: {}, Path: {}".format(mouse.name, mouse.path))
                except Exception as error:
                    logger.error(f"Could not grab mouse device \"{dev.name}\" detected by capabilities: {error}")
            elif dev.name in cm.ConfigManager.SETTINGS[cm_constants.KEYBOARD]:
                try:
                    #logger.debug("Device name matches a keyboard listed in the config file, grabbing it.")
                    keyboard = self.grab_device(devices, dev.name)
                    self.__grab_keyboard_when_idle(keyboard)
                    self.keyboards.append(keyboard)
                    self.device_paths.append(keyboard.path)
                    #logger.debug("Keyboard: {}, Path: {}".format(keyboard.name, keyboard.path))
                except Exception as error:
                    logger.error(f"Could not grab keyboard device \"{dev.name}\" from configuration settings: {error}")
            elif dev.name in cm.ConfigManager.SETTINGS[cm_constants.MOUSE]:
                try:
                    #logger.debug("Device name matches a mouse listed in the config file, grabbing it.")
                    mouse = self.grab_device(devices, dev.name)
                    self.mice.append(mouse)
                    self.device_paths.append(mouse.path)
                    #logger.debug("Mouse: {}, Path: {}".format(mouse.name, mouse.path))
                except Exception as error:
                    logger.error(f"Could not grab mouse device \"{dev.name}\" from configuration settings: {error}")

        dev_list = "\n(AutoKey could not get the list of devices.  Please press \"Esc\", log off and back on, and try running AutoKey again."
        if len(self.keyboards) == 0:
            logger.error(f"Unable to find a keyboard to connect to")
            dev_list = ''
            if len(devices) > 0:
                for dev in devices:
                    dev_list = dev_list + '\n' + dev.name
            self.app.show_error_dialog_with_link(f"Unable to connect a keyboard device", f"AutoKey is unable to recognize your keyboard device.  Please update the \"keyboard\" and \"mouse\" lists in the AutoKey configuration file {cm_constants.CONFIG_FILE} with the name(s) of your keyboard and mouse device(s) from this list:\n{dev_list}\n\nClick the \"Open\" button below to edit the configuration file now or simply press \"Esc\" to close this message.", link_data=cm_constants.CONFIG_FILE)
            exit(1)
        if len(self.mice) == 0:
            logger.error(f"Unable to find a mouse to connect to")
            dev_list = ''
            if len(devices) > 0:
                for dev in devices:
                    dev_list = dev_list + '\n' + dev.name
            self.app.show_error_dialog_with_link(f"Unable to connect a mouse device", f"AutoKey unable to recognize your mouse device.  Please update the \"keyboard\" and \"mouse\" lists in the AutoKey configuration file {cm_constants.CONFIG_FILE} with the name(s) of your keyboard and mouse device(s) from this list:\n{dev_list}\n\nClick the \"Open\" button below to edit the configuration file now or simply press \"Esc\" to close this message.", link_data=cm_constants.CONFIG_FILE)
            exit(1)

        self.devices = self.keyboards + self.mice
        self.devices = {dev.fd: dev for dev in self.devices}

    #  Seconds to wait for every key on a keyboard to be let go before grabbing it anyway.
    GRAB_IDLE_TIMEOUT = 10

    def __grab_keyboard_when_idle(self, keyboard):
        """
        Grab a keyboard exclusively, but only at a moment when none of its keys are down.

        Until the grab, the compositor reads the keyboard directly. A key that is down when the grab
        starts has had its press seen by the compositor, while its release goes only to AutoKey, so the
        compositor treats that key as held on that keyboard until AutoKey exits; pressing the key again
        does not clear it, because those events now reach the compositor from AutoKey's own device. This
        happens when AutoKey starts, or re-grabs a keyboard after resume, while the user is typing.

        If keys are down right after grabbing, the grab is dropped again so the compositor receives their
        releases, and retried. Events read before the final grab were already seen by the compositor and
        are discarded, so they are not passed through a second time.
        """
        deadline = time.monotonic() + self.GRAB_IDLE_TIMEOUT
        while True:
            keyboard.grab()
            while keyboard.read_one() is not None:
                pass
            held = keyboard.active_keys()
            if not held:
                return
            if time.monotonic() >= deadline:
                logger.warning("Grabbing \"{}\" while keys {} are still down; the compositor may treat them as "
                               "held until AutoKey exits.".format(keyboard.name, held))
                return
            keyboard.ungrab()
            time.sleep(0.05)

    def supports_abs(self):
        has_abs_x = False
        has_abs_y = False
        if self.capabilities and self.capabilities.get(('EV_ABS', 3)):
            for item in self.capabilities[('EV_ABS', 3)]:
                if item[0][0] == 'ABS_X':
                    has_abs_x = True
                if item[0][0] == 'ABS_Y':
                    has_abs_y = True
            return has_abs_x and has_abs_y
        return False

    def supports_rel(self):
        has_rel_x = False
        has_rel_y = False

        if self.capabilities.get(('EV_REL', 2)):
            for item in self.capabilities[('EV_REL', 2)]:
                if item[0] == 'REL_X':
                    has_rel_x = True
                if item[0] == 'REL_Y':
                    has_rel_y = True
            return has_rel_x and has_rel_y
        return False

    def __reverse_mapping(self, dictionary):
        map = {}
        for item in dictionary.items():
            names = item[1]
            if type(names) in (list, tuple) and names[0].startswith("KEY_"):
                # evdev gives some codes several names (KEY_MUTE is also KEY_MIN_INTERESTING), as a list or a tuple
                # depending on its version. Add each single name. A tuple is also kept whole as a key, since the
                # send paths look up e.keys[code] with it.
                for name in names:
                    map[name] = item[0]
                if type(names) == tuple:
                    map[names] = item[0]
            elif type(names) == list:
                continue
            else:
                map[names] = item[0]
        return map

    def validate(self):
        """
        Checks that UInput will work correctly

        Raises an Exception with instructions if /dev/uinput cannot be written to.  Membership in the
        "input" group is only reported: it neither guarantees nor is required for access, since access
        can also come from a udev rule or an ACL.
        """
        if os.geteuid() != 0 and not os.access("/dev/uinput", os.W_OK):
            msg = ("Cannot write to /dev/uinput, which AutoKey needs under Wayland.  Follow the Wayland setup steps at "
                   "{}install.html#wayland-setup (add yourself to the \"input\" group, install the udev rule, "
                   "then log out and back in or reboot).".format(common.API_URL))
            logger.error(msg)
            raise Exception(msg)
        try:
            user = pwd.getpwuid(os.geteuid()).pw_name
            if user in grp.getgrnam("input").gr_mem or os.geteuid() == 0:
                logger.info(f"{user} is a member of the \"input\" user group")
            else:
                logger.warning(f"{user} is not listed in the \"input\" user group, relying on other access to /dev/uinput.")
        except KeyError:
            logger.debug("No \"input\" user group on this system.")

    @queue_method(queue)
    def send_mouse_click(self, xCoord, yCoord, button: Button, relative):
        self._send_mouse_click_now(xCoord, yCoord, button, relative)

    def _send_mouse_click_now(self, xCoord, yCoord, button: Button, relative):
        # Not queue_method-decorated: callers that are themselves already
        # running on this queue's own consumer thread (__eventLoop) --
        # e.g. IoMediator._send_string_selection(), invoked synchronously
        # from within handle_keypress()'s processing of the triggering
        # hotkey -- must call this directly instead of send_mouse_click().
        # The queued version only enqueues and returns immediately; the
        # actual click can't run until the CURRENT __eventLoop iteration
        # (the one processing the keypress that triggered the phrase)
        # returns control to queue.get(). Confirmed live on the X11
        # backend (interface.py's identical fix): this made
        # _send_string_selection()'s later restore step overwrite the
        # PRIMARY selection back to its backup value before the enqueued
        # click ever fired, so the paste always delivered the old/backup
        # content instead of the intended string -- no delay of any
        # length before the restore could fix this, since the enqueued
        # task was never given a chance to run at all until the whole
        # call chain (including the wait) unwound first. Same class of
        # bug this class's own move_cursor()/_move_cursor_now() split
        # already exists to avoid.
        #  No coordinates means "click wherever the pointer already is".
        if xCoord is not None and yCoord is not None:
            self._move_cursor_now(xCoord, yCoord, relative)

        keycode = self.btn_map[button][0]
        scancode = self.btn_map[button][1]

        # A button-down immediately followed by button-up, with no
        # settling time after the cursor move or between the two, was
        # confirmed to be silently dropped (not registered as a click at
        # all) by a real GNOME Wayland session -- unlike select_area(),
        # whose press/move/release sequence naturally has real elapsed
        # time between press and release. These delays give the input
        # stack time to process each event before the next one arrives.
        time.sleep(0.2)
        self.ui.write(e.EV_MSC, e.MSC_SCAN, scancode)
        self.ui.write(e.EV_KEY, keycode, 1)
        self.syn_raw()

        time.sleep(0.2)
        self.ui.write(e.EV_MSC, e.MSC_SCAN, scancode)
        self.ui.write(e.EV_KEY, keycode, 0)
        self.syn_raw()

    def _click_at_pointer_now(self, button: Button):
        #  Click wherever the pointer is, without asking the desktop where that is. Selection
        #  paste calls this on the UI's main thread, and on KDE a reply from KWin does not
        #  arrive while that thread waits for it (#1352).
        self._send_mouse_click_now(None, None, button, False)

    @queue_method(queue)
    def mouse_press(self, xCoord, yCoord, button):
        #  No coordinates means "press wherever the pointer already is".
        if xCoord is not None and yCoord is not None:
            self._move_cursor_now(xCoord, yCoord)

        keycode = self.btn_map[button][0]
        scancode = self.btn_map[button][1]

        # Same settling delay as send_mouse_click(): a button-down
        # written immediately after the cursor arrives (no elapsed time
        # at all) can be silently dropped by the compositor.
        time.sleep(0.2)
        self.ui.write(e.EV_MSC, e.MSC_SCAN, scancode)
        self.ui.write(e.EV_KEY, keycode, 1)
        self.syn_raw()

    @queue_method(queue)
    def mouse_release(self, xCoord, yCoord, button):
        try:
            if xCoord is not None and yCoord is not None:
                self._move_cursor_now(xCoord, yCoord)
        finally:
            #  Release even if the move failed, so the button is not left held down.
            keycode = self.btn_map[button][0]
            scancode = self.btn_map[button][1]

            time.sleep(0.2)
            self.ui.write(e.EV_MSC, e.MSC_SCAN, scancode)
            self.ui.write(e.EV_KEY, keycode, 0)
            self.syn_raw()

    # implemented in MouseReadInterface (GnomeMouseReadInterface / KdeMouseInterface)
    # def mouse_location(self):
    #     raise NotImplementedError

    def _require_mouse_location(self):
        """
        Return the pointer location, for callers that cannot do their job without it.

        :raises RuntimeError: if the desktop did not report the location
        """
        location = self.mouse_location()
        if location is None:
            raise RuntimeError("Mouse location unavailable: the desktop did not report it")
        return location

    def relative_mouse_location(self, window=None):
        """
        Return the pointer location relative to a window, or None if the desktop
        did not report the pointer location.
        """
        location = self.mouse_location()
        if location is None:
            return None
        mousex, mousey = location
        if window is None:
            window = self.mediator.windowInterface.get_active_window()
        winx = window.get('x')
        winy = window.get('y')
        relx = mousex - winx
        rely = mousey - winy

        return (relx, rely)

    @queue_method(queue)
    def scroll_down(self, number):
        for i in range(number):
            self.ui.write(e.EV_REL, e.REL_WHEEL, -1)
            self.ui.write(e.EV_REL, e.REL_WHEEL_HI_RES, -120)
            self.syn_raw()

    @queue_method(queue)
    def scroll_up(self, number):
        for i in range(number):
            self.ui.write(e.EV_REL, e.REL_WHEEL, 1)
            self.ui.write(e.EV_REL, e.REL_WHEEL_HI_RES, 120)
            self.syn_raw()

    @queue_method(queue)
    def move_cursor(self, xCoord, yCoord, relative=False, relative_self=False):
        self._move_cursor_now(xCoord, yCoord, relative, relative_self)

    def _move_cursor_now(self, xCoord, yCoord, relative=False, relative_self=False):
        # Not queue_method-decorated: this does the actual, blocking
        # cursor walk. move_cursor() is queued (so external/script
        # calls don't run on the caller's thread), but callers already
        # running as a queued method (send_mouse_click(), mouse_press(),
        # mouse_release()) must call this directly instead of
        # self.move_cursor() -- calling the queued version from inside
        # an already-dequeued method doesn't block for the move, it just
        # re-enqueues a new task and returns immediately, so the caller's
        # own write() calls would fire using the cursor's stale, pre-move
        # position while the real move only happens afterward, too late.
        #TODO implement relative
        if relative or relative_self:
            raise NotImplementedError
        current_x, current_y = self._require_mouse_location()
        screen_x, screen_y = self.mediator.windowInterface.get_screen_size()
        count = 0
        max_count = 1000
        xstep = 200
        ystep = 200
        range1 = 200
        range2 = 10

        # check that REL is supported
        if not self.supports_rel():
            raise RuntimeError("Need REL support")

        while True:
            logger.debug(f"Current X: {current_x}, Current Y: {current_y}, xstep: {xstep}, ystep:{ystep}")

            if current_x == xCoord and current_y == yCoord:
                logger.debug(f"Took {count} steps")
                break

            #xstep logic
            if xstep==200 and (current_x <= xCoord+range1 and current_x >= xCoord-range1):
                logger.debug(f"Changing xstep to 10 at {current_x} within 100 of {xCoord} [{xCoord-range1},  {xCoord+range1}]")
                xstep = 10
            if xstep==10 and (current_x <= xCoord+range2 and current_x >= xCoord-range2):
                logger.debug(f"Changing xstep to 1 at {current_x} within 10 of {xCoord} [{xCoord-range2},  {xCoord+range2}]")
                xstep = 1

            #x move
            # REL_X - X axis, positive is right, negative is left.
            if current_x < xCoord: self.ui.write(e.EV_REL, e.REL_X, xstep)
            elif current_x > xCoord: self.ui.write(e.EV_REL, e.REL_X, -xstep)

            #ystep logic
            if ystep==200 and (current_y <= yCoord+range1 and current_y >= yCoord-range1):
                logger.debug(f"Changing ystep to 10 at {current_y} within 100 of {yCoord} [{yCoord-range1},  {yCoord+range1}]")
                ystep = 10
            if ystep==10 and (current_y <= yCoord+range2 and current_y >= yCoord-range2):
                logger.debug(f"Changing ystep to 1 at {current_y} within 10 of {yCoord} [{yCoord-range2},  {yCoord+range2}]")
                ystep = 1

            #y move
            # REL_Y - Y axis, positive is down, negative is up.
            if current_y < yCoord: self.ui.write(e.EV_REL, e.REL_Y, ystep)
            elif current_y > yCoord: self.ui.write(e.EV_REL, e.REL_Y, -ystep)

            self.syn_raw()
            #  Raising ends the walk: carrying on from a stale position would
            #  overshoot, and callers must not click where the pointer stopped.
            current_x, current_y = self._require_mouse_location()

            #prevent inf looping from bad logic
            count = count+1
            if count > max_count:
                break

    def send_mouse_click_relative(self, xoff, yoff, button):
        x, y = self._require_mouse_location()
        #  The sum is a screen position, so it is not relative to a window.
        self.send_mouse_click(x+xoff, y+yoff, button, False)

    @queue_method(queue)
    def clear_held_keys(self):
        #self.held_keys = self.keyboard.active_keys()
        #  mutiple devices fix
        self.held_keys = sorted(self.__keys_held_on_keyboards())

        logger.debug("Clearing keys: {}".format(self.held_keys))
        for key in self.held_keys:
            self.ui.write(e.EV_KEY, key, 0)

    @queue_method(queue)
    def reapply_keys(self):
        #self.held_keys = self.keyboard.active_keys()
        logger.debug("Reapply held keys: {}".format(self.held_keys))
        for key in self.held_keys:
            self.ui.write(e.EV_KEY, key, 1)


    @queue_method(queue)
    def send_string(self, string):
        """
        Send a string of characters to be sent via the keyboard
        Usage: C{ukeyboard.send_keys("This is a test string")}
        :param string: str or list, use list if you want to send characters like KEY_LEFTCTRL
        """
        #print(keys)
        # if type(string) == list:
        #     for subset in string:
        #         self.send_string(subset)
        #     return
        if type(string) == str and "KEY_" in string[:4]:
            self.__send_key(string)
            return
        if type(string) == int:
            self.__send_key(string)
            return

        for key in string:
            self.__send_key(key)

    def paste_string(self, string, paste_command: SendMode):
        raise NotImplementedError

    @queue_method(queue)
    def send_key(self, key_name):
        self.__send_key(key_name)

    @queue_method(queue)
    def send_evdev_code(self, type_, code, value):
        self.ui.write(type_, code, value)

    def send_evdev_code_raw(self, type_, code, value):
        """
        Immediately sends the event instead of adding it to the queue.
        """
        self.ui.write(type_, code, value)

    def __send_key(self, key, shifted=False, syn=True):
        # print(f"Writing {key}")
        evdev_keycode, shifted_ = self.translate_to_evdev(key)
        #print(key, evdev_keycode, shifted_)
        evdev_key = e.keys[evdev_keycode]
        if shifted_:
            shifted=True

        #print(f"Keycode: {evdev_keycode}, Key: {evdev_key}", shifted_, shifted)
        logger.debug("Sending key: {}, Shifted: {}, Untranslated: {}".format(evdev_key, shifted_, key))
        if shifted:
            self.ui.write(e.EV_MSC, e.MSC_SCAN, self.shift_key)
            self.ui.write(e.EV_KEY, self.shift_key, 1)
            self.syn_raw()

        self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_key])
        self.ui.write(e.EV_KEY, self.inv_map[evdev_key], 1)
        if syn : self.syn_raw()

        self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_key])
        self.ui.write(e.EV_KEY, self.inv_map[evdev_key], 0)
        if syn : self.syn_raw()

        if shifted:
            self.ui.write(e.EV_MSC, e.MSC_SCAN, self.shift_key)
            self.ui.write(e.EV_KEY, self.shift_key, 0)
            self.syn_raw()

    def get_delay(self):
        #TODO does this need to be cached?
        return float(cm.ConfigManager.SETTINGS[cm_constants.DELAY])/1000

    @queue_method(queue)
    def syn(self):
        self.ui.write(e.EV_SYN, 0, 0)
        time.sleep(self.get_delay()) #important to sleep here, otherwise the modifiers can be lost

    def syn_raw(self):
        self.ui.write(e.EV_SYN, 0, 0)
        time.sleep(self.get_delay()) #important to sleep here, otherwise the modifiers can be lost

    @queue_method(queue)
    def press_key(self, keyName):
        self.__press_key(keyName, True)

    @queue_method(queue)
    def prepare_to_release_modifiers(self, modifiers):
        #  The desktop takes a Meta key pressed and released on its own as a request to open
        #  the application launcher, and the hotkey's other key is never passed on. Tapping
        #  Ctrl while Meta is still down prevents that.
        if Key.LEFTMETA in modifiers or Key.RIGHTMETA in modifiers:
            self.__press_key("KEY_LEFTCTRL", True)
            self.__release_key("KEY_LEFTCTRL", True)

    @queue_method(queue)
    def release_key(self, keyName):
        self.__release_key(keyName, True)

    def __release_key(self, key, syn=False):
        evdev_keycode, shifted_ = self.translate_to_evdev(key)
        #print(key, evdev_keycode, shifted_)
        evdev_key = e.keys[evdev_keycode]
        if shifted_:
            shifted=True

        self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_key])
        self.ui.write(e.EV_KEY, self.inv_map[evdev_key], 0)
        if syn: self.syn_raw()

    def  __press_key(self, key, syn=False):
        evdev_keycode, shifted_ = self.translate_to_evdev(key)
        #print(key, evdev_keycode, shifted_)
        evdev_key = e.keys[evdev_keycode]
        if shifted_:
            shifted=True
        self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_key])
        self.ui.write(e.EV_KEY, self.inv_map[evdev_key], 1)
        if syn: self.syn_raw()


    # def wait_for_keypress(self, timeout=None):
    #     raise NotImplementedError


    # def wait_for_keyevent(self, timeout=None):
    #     raise NotImplementedError

    def __initMappings(self):
        """
        Grabs hotkeys. Under X11 this means blocking the hotkeys from sending to individual applications.
        Not sure if this can be accomplished via uinput/wayland?

        It needs to be done.  Added code to suppress hotkeys being
        sent though to apps at the end of the __flush_events() method below.
        """
        self.__grab_hotkeys()

    def __grab_hotkeys(self):
        self.__grab_ungrab_all_hotkeys(grab=True)

    def __ungrab_all_hotkeys(self):
        self.__grab_ungrab_all_hotkeys(grab=False)
        self.hotkeys = []

    def __grab_ungrab_all_hotkeys(self, grab=True):
        c = self.app.configManager
        logger.debug("Starting UInput hotkey grabber:")
        hotkeys = c.hotKeys + c.hotKeyFolders

        for item in hotkeys:
            if item.hotKey is None:
                logger.warning(f"{item} has the hotkey trigger enabled but no hotkey is actually configured; skipping.")
                continue
            if "code" in item.hotKey:
                #this implies that it is a legacy x11 keycode, should we try to remap?
                # not sure that this would be possible/practical
                # need to tell the user this is an issue
                self.app.show_error_dialog(f"Detected Legacy x11 keycode {item.hotKey} for {item}", )
                # TODO: for some reason the above will prevent the rest of the application from starting?
                logger.warning(f"Detected likely invalid hotkey: {item}")
                #from interface import XK_TO_AK_MAP

                pass
            logger.debug("Hotkey: {}, Modifier: {}".format(item.hotKey, item.modifiers))

    def isModifier(self, keyCode):
        """
        """
        for item in self.uinput_modifiers_to_ak_map:
            if item == keyCode:
                logger.debug("isModifier: {}, True".format(keyCode))
                return True
        logger.debug("isModifier: {}, False".format(keyCode))
        return False
        # if keyCode in self.uinput_to_ak_map:
            # return True
        # print(keyCode, self.modifiers, self.translate_to_evdev(keyCode))
        # print(self.inv_map[keyCode[1]])

    @queue_method(queue)
    def handle_keypress(self, keyCode):
        window_info = self.mediator.windowInterface.get_window_info()
        event_type = evdev.categorize(keyCode)
        logger.debug("handle_keypress: KeyState:{}, Un:{}".format(event_type.keystate, event_type.keycode))
        if self.isModifier(event_type.keycode):
            # need to translate event_type.keycode to a Key. value from an evdev keycode
            self.mediator.handle_modifier_down(self.uinput_modifiers_to_ak_map[event_type.keycode])
        # else:
            # self.mediator.handle_keypress(self.translate_to_evdev(event_type.keycode), window_info)

    @queue_method(queue)
    def handle_keyrelease(self, keyCode):
        window_info = self.mediator.windowInterface.get_window_info()
        event_type = evdev.categorize(keyCode)
        logger.debug("handle_keyrelease: KeyState:{}, Un:{}".format(event_type.keystate, event_type.keycode))
        if self.isModifier(event_type.keycode):
            self.mediator.handle_modifier_up(self.uinput_modifiers_to_ak_map[event_type.keycode])
        else:
            self.mediator.handle_keypress(self.translate_to_evdev(event_type.keycode), window_info)

    def __flush_events_loop(self):
        logger.debug("__flushEvents: Entering event loop.")
        while True:
            try:
                #logger.debug("__flushEvents: Waiting for events.")
                self.__flush_events()
                if self.shutdown:
                    break
            except Exception as e:
                logger.exception(
                    "Some exception occurred in the flush events loop: {}".format(e))
        logger.debug("Left event loop.")

    #  Number of consecutive keystrokes that may fail to be passed through before giving the keyboards back.
    MAX_PASS_THROUGH_FAILURES = 5

    def __pass_through_event(self, event):
        """
        Re-inject a grabbed keyboard event through the fake uinput device.

        The physical keyboards are grabbed exclusively, so if this keeps failing nothing the user types
        reaches the system.  A single failure is retried once (self.ui may have just been replaced); if
        failures persist, the keyboards are released so the machine remains usable, and the user is told.
        """
        for attempt in (1, 2):
            try:
                with self._ui_lock:
                    self.ui.write(event.type, event.code, event.value)
                self._ui_write_failures = 0
                return
            except (ValueError, OSError) as ex:
                if attempt == 2:
                    self._ui_write_failures += 1
                    logger.error("Unable to pass a keystroke through the uinput device ({}); failure {} of {}".format(
                        ex, self._ui_write_failures, self.MAX_PASS_THROUGH_FAILURES))
        if self._ui_write_failures >= self.MAX_PASS_THROUGH_FAILURES:
            self.__release_keyboards_and_stop()

    def __forward_physical_event(self, event):
        """
        Re-inject a grabbed keyboard event, unless a script is currently sending its own keys.

        Presses (and everything else) are dropped while sending, so they cannot land in the middle of
        the script's output. Releases are not: the compositor only ever sees this uinput device, and the
        press of a key the user is holding was already forwarded before sending began. Dropping its
        release leaves that key down forever: the stuck Alt after an Alt hotkey, and the key that
        auto-repeats until pressed again (dlk3/autokey-wayland#39). Such releases are held back and
        written by ungrab_keyboard() once the script's own output is finished, so they cannot cut a
        modifier the script itself is holding short either.
        """
        with self._send_lock:
            if self.sending:
                if event.type == e.EV_KEY and event.value == 0 and event.code in self._keys_passed_through:
                    self._keys_passed_through.discard(event.code)
                    self._releases_during_send.append(event.code)
                return
        self.__pass_through_event(event)
        #  value 2 is a kernel repeat of a key already recorded at press time.
        if event.type == e.EV_KEY and event.value != 2:
            with self._send_lock:
                if event.value:
                    self._keys_passed_through.add(event.code)
                else:
                    self._keys_passed_through.discard(event.code)

    def __note_key_state(self, fd, event):
        """
        Keep track of the keys held on a grabbed keyboard from the events read from it.

        The kernel's own key state (EVIOCGKEY, evdev's active_keys()) must not be queried on a keyboard
        AutoKey reads from: that ioctl also discards every key event still queued, unread, on the same
        file descriptor. Any press or release arriving between a read() and the query was silently lost;
        a lost release leaves the key held on AutoKey's output device, and the focused Wayland client
        auto-repeats it until the key is pressed again (autokey/autokey#1342).
        """
        if event.type != e.EV_KEY or event.value == 2:
            return
        keys_down = self._keys_down.setdefault(fd, set())
        if event.value:
            keys_down.add(event.code)
        else:
            keys_down.discard(event.code)

    def __keys_held_on_keyboards(self):
        held = set()
        for keyboard in self.keyboards:
            held |= self._keys_down.get(keyboard.fd, set())
        return held

    def __resync_after_dropped_events(self, keyboard):
        """
        Catch up with a keyboard whose events overflowed AutoKey's read buffer (SYN_DROPPED).

        Here querying the kernel's key state is what is wanted: the events still queued are stale, and
        the ioctl discards them. Forwarded keys that are no longer down are released on the output
        device (after the send, if a script is sending); a press that was lost is not replayed.
        """
        self._keys_down[keyboard.fd] = set(keyboard.active_keys())
        held = self.__keys_held_on_keyboards()
        with self._send_lock:
            released = self._keys_passed_through - held
            self._keys_passed_through -= released
            if self.sending:
                self._releases_during_send.extend(released)
                return
        if not released:
            return
        for code in released:
            self.__pass_through_event(evdev.InputEvent(0, 0, e.EV_KEY, code, 0))
        self.__pass_through_event(evdev.InputEvent(0, 0, e.EV_SYN, e.SYN_REPORT, 0))

    def __release_keyboards(self):
        for keyboard in self.keyboards:
            try:
                keyboard.ungrab()
            except Exception as ex:
                logger.warning("Unable to release \"{}\": {}".format(keyboard.name, ex))

    def __release_keyboards_and_stop(self):
        logger.critical("The uinput output device is not working; releasing the keyboards so typing works again.")
        self.__release_keyboards()
        self.shutdown = True
        self.app.show_error_dialog(
            "AutoKey cannot send keystrokes",
            "AutoKey could not write to the uinput device and has released your keyboard.  Hotkeys and "
            "abbreviations will not work until AutoKey is restarted.  If this keeps happening, check the Wayland "
            "setup steps at {}install.html#wayland-setup".format(common.API_URL))

    def __flush_events(self):
        #  select needs a timeout or it hangs when a new input device is added to self.devices
        r,w,x = select.select(self.devices, [], [], 1)
        for fd in r:
            if not pathlib.Path(self.devices[fd].path).exists():
                # multidevice fix - remove the missing device from the lists and redefine the fake uinput device
                logger.info(f"The \"{self.devices[fd].name}\" device has dissappeared from the system.")
                self.device_paths.remove(self.devices[fd].path)
                self.devices.pop(fd)
                self._keys_down.pop(fd, None)

                if len(self.devices) == 0:
                    logger.error("The last keyboard/mouse input device has been removed from the system")
                    self.app.show_error_dialog(f"Last keyboard/mouse removed", details="The last keyboard/mouse has been removed from the system.  There's no reason for AutoKey to keep running.\"")
                    self.shutdown = True
                    return

                keyboards_list = []
                for keyboard in self.keyboards:
                    if keyboard.fd != fd:
                        keyboards_list.append(keyboard)
                self.keyboards = keyboards_list

                mouse_list = []
                for mouse in self.mice:
                    if mouse.fd != fd:
                        mouse_list.append(mouse)
                self.mice = mouse_list

                self.__replace_ui()
                continue
            device = self.devices[fd]
            is_keyboard = any(keyboard.fd == fd for keyboard in self.keyboards)
            for event in device.read():
                if event.type == e.EV_SYN and event.code == e.SYN_DROPPED:
                    logger.warning("Input events from \"{}\" were dropped before AutoKey could read them".format(
                        device.name))
                    if is_keyboard:
                        self.__resync_after_dropped_events(device)
                    continue
                if is_keyboard:
                    self.__note_key_state(fd, event)
                event_type = evdev.categorize(event)
                # mutiple devices fix
                held = [(e.KEY.get(code, code), code) for code in sorted(self.__keys_held_on_keyboards())]

                if type(event_type) is evdev.KeyEvent:
                    # Mouse buttons arrive as EV_KEY / BTN_* on the mouse device.
                    # Forward presses; swallow releases (see _consume_mouse_button_event).
                    if self._consume_mouse_button_event(event_type):
                        pass  # consumed as mouse button — do not treat as keyboard
                    elif event_type.keystate == 1 : #key down
                        logger.debug("__flush_events: Key State: {}, Key Code: {}, Scan Code: {}".format(event_type.keystate, event_type.keycode, event_type.scancode))
                        logger.debug("Held: {}".format(held))
                        #logger.debug("Key: {}".format(event_type))
                        self.handle_keypress(event)
                    elif event_type.keystate == 0: #key up
                        self.handle_keyrelease(event)
                    elif event_type.keystate == 2: # hold event
                        #TODO: handle hold event
                        pass
                    #TODO can also handle scroll events here

                    if event_type.keycode == 'KEY_ESC' and event_type.keystate == 1:
                        #TODO implement. I think we'd need to break out into a separate input and send queue.
                        # logger.info("Escape key pressed. Clearing the queue.")
                        #self.clear_queue()
                        pass

                elif type(event_type) is evdev.RelEvent:
                    pass
                    #TODO: mouse movement event
                    #logger.debug("Mouse: {}".format(event_type))
                    #if event_type.
                    #self.handle_mouseclick(event)

                # the following self.ui.write sends through AutoKey hotkeys,
                # which it shouldn't do, so skip the event if the "held" list
                # holds an AutoKey hotkey. Only this event: the rest of what was
                # read can hold the releases of keys already passed through.
                if self.__isAutoKeyHotkey(held):
                    continue

                # support multiple keyboards/mice
                # pass through to autokey uinput device
                if is_keyboard:
                    self.__forward_physical_event(event)

    #  Does the list of keys from __flush_events() match an AutoKey hotkey?
    def __isAutoKeyHotkey(self, key_list):
        #  If the key_list passed in doesn't contain at least two keys
        #  then it can't be a hot key
        if len(key_list) < 2:
            return False

        #  Convert the key_list from a list of tuples to a simple list of key codes:
        key_list = [ x[1] for x in key_list ]
        key_list.sort()

        #  Check each AutoKey hotkey contained in the configuration
        for item in self.app.configManager.hotKeys + self.app.configManager.globalHotkeys:

            #  If this hotkey has a window filter that doesn't apply to the
            #  active window it can't be a match, iterate the loop. An
            #  inverted filter applies everywhere except a regex match, so
            #  the two must be combined (not just the raw regex result) or
            #  an inverted item is treated as if it were still upright here:
            #  its keystroke gets blocked in the very window it was meant to
            #  exclude, with nothing left to take its place (issue found
            #  live-testing #1223).
            if item.windowInfoRegex != None:
                window_info = self.mediator.windowInterface.get_window_info()
                matches = bool(item.windowInfoRegex.match(window_info.wm_title))
                if matches == item.isInverted:
                    continue

            #  Convert this hotkey from a list of tuples to a simple list of
            #  key codes and compare it to the key_list
            hotkey_codes = [self.translate_to_evdev(item.hotKey)]
            for modifier in item.modifiers:
                hotkey_codes.append(self.translate_to_evdev(modifier))
            hotkey_codes = [ x[0] for x in hotkey_codes ]
            hotkey_codes.sort()

            #  Check if the hotkey_codes match the key_list received
            #logger.debug(f"Will block hotkey if key_list: {key_list} == hotkey_codes: {hotkey_codes}")
            if key_list == hotkey_codes:
                return True

        return False

    # def clear_queue(self):
    #     """Clear the current queue of events."""
    #     while not self.queue.empty():
    #         try:
    #             self.queue.get_nowait()
    #             self.queue.task_done()
    #         except queue.Empty:
    #             break
    #     logger.info("Queue cleared.")

    def flush(self):
        """
        Currently not needed for UInput? But is a part of the AbstractSysInterface definition
        """
        pass


    def __eventLoop(self):
        while True:
            method, args = self.queue.get()

            if method is None and args is None:
                break
            elif method is not None and args is None:
                logger.debug("__eventLoop: Got method {} with None arguments!".format(method))
            try:
                method(*args)
            except Exception as e:
                logger.exception("Error in UInput event loop thread: {}".format(e))

            self.queue.task_done()


    def grab_hotkey(self, item):
        pass


    def ungrab_hotkey(self, item):
        pass


    @queue_method(queue)
    def grab_keyboard(self, ):
        #TODO: something weird is happening with grab/ungrab
        #self.keyboard.grab()

        with self._send_lock:
            self.sending = True

    @queue_method(queue)
    def ungrab_keyboard(self, ):
        #  Drop the flag and take the pending releases under one lock, so a release arriving now is
        #  forwarded by __forward_physical_event() instead of being added to a list nobody will read.
        with self._send_lock:
            self.sending = False
            pending = self._releases_during_send
            self._releases_during_send = []
        for code in pending:
            self.__pass_through_event(evdev.InputEvent(0, 0, e.EV_KEY, code, 0))
        if pending:
            #  One report for the whole batch: until it is sent, clients still see the keys held.
            self.__pass_through_event(evdev.InputEvent(0, 0, e.EV_SYN, e.SYN_REPORT, 0))


    def _consume_mouse_button_event(self, event_type):
        """
        Handle EV_KEY mouse-button events for WindowGrabber / IoMediator.

        Returns True if this was a BTN_* event (consumed), else False so the
        caller can treat it as a normal keyboard KeyEvent.

        Button *down* (keystate == 1) is forwarded via handle_mouseclick.
        Button *up* / hold are intentionally swallowed: the old fallthrough to
        handle_keyrelease → mediator.handle_keypress produced garbage rather
        than useful release handling (#1189 / #1208 review, option a).
        """
        mouse_button = self._button_from_keyevent(event_type)
        if mouse_button is None:
            return False
        if event_type.keystate == 1:  # button down
            logger.debug(
                "__flush_events: Mouse button %s (keycode=%s)",
                mouse_button, event_type.keycode,
            )
            self.handle_mouseclick(mouse_button, None, None)
        return True

    def _button_from_keyevent(self, event_type):
        """
        Return an Autokey Button enum if this KeyEvent is a mouse button, else None.

        evdev may report mouse buttons as a single name ('BTN_LEFT') or a list
        such as ['BTN_LEFT', 'BTN_MOUSE'].
        """
        keycode = event_type.keycode
        names = keycode if isinstance(keycode, (list, tuple)) else [keycode]
        for name in names:
            if name in self.inv_btn_map:
                return self.inv_btn_map[name]
        return None

    @queue_method(queue)
    def handle_mouseclick(self, button, x=None, y=None):
        """
        Forward a mouse button press to IoMediator listeners (e.g. WindowGrabber).

        Mirrors XInterfaceBase.handle_mouseclick: briefly wait so focus can move
        to the clicked window, then resolve window info via the Wayland window
        interface (GNOME extension / KWin). On Wayland we cannot query the
        window *under the pointer* via X11; focused-window-after-click is the
        best-effort equivalent (see issue #1189).
        """
        # Sleep a bit for focus switch timing, same rationale as the X11 path.
        time.sleep(0.05)
        window_info = self.mediator.windowInterface.get_window_info()

        # Do not invent (0, 0) when absolute/relative coords are unavailable.
        # WindowGrabber only needs the button event + focused-window info
        # (Wayland cannot query the window under the pointer via X11).
        location_known = x is not None and y is not None
        if not location_known:
            try:
                location = self.mouse_location()
            except Exception:
                logger.exception(
                    "Failed to resolve mouse location for click; "
                    "forwarding button event without invented coordinates"
                )
                # leave x/y as None
            else:
                if location is None:
                    # KWin did not answer in time (see issue #1333). The click
                    # is still forwarded, but without coordinates: log a single
                    # warning instead of failing to unpack None.
                    logger.warning(
                        "KWin did not report the mouse location; "
                        "forwarding button event without coordinates"
                    )
                else:
                    x, y = location
                    location_known = True

        if location_known:
            try:
                rel_x, rel_y = self.relative_mouse_location() or (None, None)
            except Exception:
                logger.debug(
                    "relative_mouse_location unavailable; omitting relative coords",
                    exc_info=True,
                )
                rel_x, rel_y = None, None
        else:
            # relative_mouse_location() calls mouse_location() again, so asking
            # for it after an unanswered KWin query would repeat the same DBus
            # timeout and then fail on `None - winx` with a TypeError. Skip it.
            rel_x, rel_y = None, None

        logger.debug(
            "UInput mouse click button=%s at (%s, %s) rel=(%s, %s) window=%s",
            button, x, y, rel_x, rel_y, window_info,
        )
        self.mediator.handle_mouse_click(x, y, rel_x, rel_y, button, window_info)

    def on_keys_changed(self, ):
        raise NotImplementedError

    @queue_method(queue)
    def send_modified_key(self, key, modifiers):
        """
        modifiers are expected to be autokey style
        """
        from evdev import ecodes as e # not sure why this is needed here? Decorator maybe doing something weird?
        logger.debug(f"Send modified key: {key}, Modifiers: {modifiers}")
        evdev_keycode, shifted = self.translate_to_evdev(key)
        evdev_key = e.keys[evdev_keycode]


        try:
            # down mods
            for mod in modifiers:
                #convert to KEY_ modifier
                evdev_mod_key = self.autokey_map[mod]
                self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_mod_key])
                self.ui.write(e.EV_KEY, self.inv_map[evdev_mod_key], 1)
                self.syn_raw()
            # send key up
            self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_key])
            self.ui.write(e.EV_KEY, self.inv_map[evdev_key], 1)
            self.syn_raw()

            # send key down
            self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_key])
            self.ui.write(e.EV_KEY, self.inv_map[evdev_key], 0)
            self.syn_raw()


            # up mods
            for mod in modifiers:
                #convert to KEY_ modifier
                evdev_mod_key = self.autokey_map[mod]
                self.ui.write(e.EV_MSC, e.MSC_SCAN, self.inv_map[evdev_mod_key])
                self.ui.write(e.EV_KEY, self.inv_map[evdev_mod_key], 0)
                self.syn_raw()

            pass
        except Exception as e:
            logger.warning("Error sending modified key %r %r: %s", modifiers, key, str(e))


    def cancel(self):
        logger.debug("UInputInterface: Try to exit event thread.")
        self.queue.put_nowait((None, None))
        logger.debug("UInputInterface: Event thread exit marker enqueued.")
        self.shutdown = True
        logger.debug("UInputInterface: Shutdown flag set.")

        self.udev_observer.stop()
        logger.debug('UinputInterface: UDEV MonitorObserver stopped')

        self.listenerThread.join()
        self.eventThread.join()

        #  The keyboards are grabbed exclusively, so give them back explicitly rather than relying on the
        #  process exiting to close the file descriptors; if anything else keeps the process alive, the
        #  user would otherwise be left with no keyboard (#1338).
        self.__release_keyboards()

        self.join()


    def fake_keydown(self, key):
        """
        No such thing as "fake keydown" in UInput. This is passing through to press_key.
        """
        self.press_key(key)

    def fake_keypress(self, key):
        """
        No such thing as "fake keypress" in UInput. This is passing through to send_key.
        """
        #self.press_key(key)
        self.send_key(key)

    def fake_keyup(self, key):
        """
        No such thing as "fake keyup" in UInput. This is passing through to release_key.
        """
        self.release_key(key)

    def get_devices(self):
        return [evdev.InputDevice(path) for path in evdev.list_devices()]

    def grab_device(self, devices, descriptor):
        #determine if descriptor is a path or a name
        return_device = None
        if len(descriptor) <= 2: #assume that people don't have more than 99 input devices
            descriptor = "/dev/input/event"+descriptor
        if "/dev/" in descriptor: #assume function was passed a path
            for device in devices:
                if descriptor==device.path:
                    device.close()
                    return_device = evdev.InputDevice(device.path)
                else:
                    device.close()
        else: #assume that function was passed a plain text name
            for device in devices:
                if descriptor==device.name:
                    device.close()
                    return_device = evdev.InputDevice(device.path)
                else:
                    device.close()

        return return_device


    def translate_to_evdev(self, key):
        """
        Takes an input and tries to convert it to a evdev key code, primarily for internal use
        Determination of type is based primarily on the key type in order;
        if key is type str and the first 4 letters have "KEY_" we assume it is an evdev keycode and return from the inverted mapping of the ecodes.keys
        elif the key is type int we will assume if is a raw evdev value and return it
        elif len(key) == 1, assume that this is an ascii char, check if "KEY_"+key exists in any of the character maps and process accordingly
        return (0, false)
        """
        #TODO this could probably do with an optimization pass
        if type(key)==str and "KEY_" in key[:4]: #if it is a "KEY_A" type value return evdev int from map
            # print("Type str")
            return self.inv_map[key], False
        elif type(key)==list and "BTN_" in key[0][:4]:
            return self.inv_btn_map[key[0]], False
        elif type(key)==str and "BTN_" in key[:4]:
            return self.inv_btn_map[key], False
        elif type(key) in (list, tuple) and "KEY_" in key[0][:4]:
            # evdev.categorize() reports codes with several names (KEY_MUTE, KEY_SCREENLOCK, KEY_HANGEUL) as a tuple
            return self.inv_map[key[0]], False
        elif type(key)==Button:
            return self.btn_map[key]
        elif type(key)==int: #if it is type int it should be a evdev raw value
            # print("Type int")
            return key, False
        elif len(key)==1:
            #print("Type single char", key)
            evdev_key = "KEY_"+key.upper()
            if key in self.shifted_chars:
                return self.inv_map[self.shifted_chars[key]], True
            elif key in self.char_map:
                return self.inv_map[self.char_map[key]], False
            elif evdev_key in self.inv_map:
                return self.inv_map[evdev_key], key.isupper()
            elif evdev_key in self.char_map:
                return self.inv_map[self.char_map[evdev_key]], key.isupper()
        elif type(key)==str and key in self.autokey_map:
            # print("Type <autokey>", key)
            return self.inv_map[self.autokey_map[key]], False
        return (0, False)

    def initialise(self):
        pass

    def run(self):
        pass

    def __processEvent(self):
        pass

    def __primary_key_name(self, names):
        """Pick one name for a code that has several: a name AutoKey knows how to map, else the last (KEY_MUTE)."""
        for name in names:
            if name in self.uinput_modifiers_to_ak_map or name in self.uinput_keys_to_ak_map:
                return name
        return names[-1]

    def lookup_string(self, keyCode, shifted, num_lock, altGrid):
        """

        """
        logger.debug("lookup_string: keyCode:{}, Translated:{}, Shifted: {}".format(keyCode, self.translate_to_evdev(keyCode[0]), shifted))

        #if not shifted and not num_lock and not altGrid:
        #TODO handle special keys like backslash etc.
        code, shifted_ = self.translate_to_evdev(keyCode[0])
        evdev_name = e.keys[code]
        # for mouse buttons this returns a list like ['BTN_LEFT', 'BTN_MOUSE']
        if type(evdev_name) in (list, tuple):
            evdev_name = self.__primary_key_name(evdev_name)
        # modifiers
        if evdev_name in self.uinput_modifiers_to_ak_map:
            logger.debug("Modifier: {}".format(evdev_name))
            return self.uinput_modifiers_to_ak_map[evdev_name]
        # "keys" like f12 ESC etc.
        if evdev_name in self.uinput_keys_to_ak_map:
            logger.debug("Key: {}".format(evdev_name))
            return self.uinput_keys_to_ak_map[evdev_name]
        if shifted and evdev_name in self.shifted_symbol_for_key:
            return self.shifted_symbol_for_key[evdev_name]
        character = evdev_name.replace("KEY_", "")
        if character.lower() in self.translation_map:
            character = self.translation_map[character.lower()]
        if shifted:
            return character.upper()
        else:
            return character.lower()
        #return self.translate_to_evdev(keyCode[0])

        #return e.keys[self.translate_to_evdev(keyCode)[0]]
