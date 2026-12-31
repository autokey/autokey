"""
Reads which keys are held down on the physical keyboards of an X server.

The core keymap (XQueryKeymap) cannot answer this once AutoKey has released a
modifier through XTEST: it then reports the key as up although the user is still
holding it. Each physical (slave) device keeps its own state, which is read with
the XInput 1 request QueryDeviceState. python-xlib does not wrap that request,
so it is declared here.
"""

from Xlib.ext import xinput
from Xlib.protocol import rq

logger = __import__("autokey.logger").logger.get_logger(__name__)

_X_QUERY_DEVICE_STATE = 30
_KEY_CLASS = 0


class _QueryDeviceState(rq.ReplyRequest):
    _request = rq.Struct(
        rq.Card8("opcode"),
        rq.Opcode(_X_QUERY_DEVICE_STATE),
        rq.RequestLength(),
        rq.Card8("deviceid"),
        rq.Pad(3),
    )
    _reply = rq.Struct(
        rq.ReplyCode(),
        rq.Card8("xi_reply_type"),
        rq.Card16("sequence_number"),
        rq.ReplyLength(),
        rq.Card8("num_classes"),
        rq.Pad(23),
        rq.Binary("classes"),
    )


def key_is_down(classes: bytes, num_classes: int, keycode: int) -> bool:
    """
    Look up a keycode in the class list of a QueryDeviceState reply. Each class
    starts with its type and its length in bytes. The key class continues with
    the number of keys, a pad byte and a 32 byte bitmap indexed by keycode.
    """
    offset = 0
    for _ in range(num_classes):
        class_type, length = classes[offset], classes[offset + 1]
        if class_type == _KEY_CLASS:
            return bool(classes[offset + 4 + keycode // 8] & (1 << (keycode % 8)))
        offset += length
    return False


def _physical_keyboards(display):
    for device in display.xinput_query_device(xinput.AllDevices).devices:
        name = device.name
        if isinstance(name, bytes):
            name = name.decode("utf-8", "replace")
        #  The XTEST keyboard is the one that AutoKey and other automation tools type on.
        if device.use == xinput.SlaveKeyboard and "XTEST" not in name:
            yield device.deviceid


def is_physically_held(display, keycode: int) -> bool:
    """
    Whether any physical keyboard has the key down. Returns False if that cannot
    be determined, so that callers never press a key on a guess.
    """
    try:
        display.xinput_query_version()
        opcode = display.display.get_extension_major("XInputExtension")
        for device_id in _physical_keyboards(display):
            reply = _QueryDeviceState(display=display.display, opcode=opcode, deviceid=device_id)
            if key_is_down(bytes(reply.classes), reply.num_classes, keycode):
                return True
    except Exception:
        logger.exception("Could not read the physical keyboard state")
    return False
