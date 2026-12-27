#  When running under Wayland, check if running under a supported
#  desktop environment and that the prereqs that desktop environment needs are 
#  in place.

import getpass
import grp
import os
import shutil
import site
import subprocess
import sys
from pathlib import Path

from autokey.i18n import _

try:
    logger = __import__("autokey.logger").logger.get_logger(__name__)
except Exception:
    #  For standalone testing
    import logging
    logging.basicConfig(format='%(asctime)s: %(levelname)s: %(message)s', datefmt='%d-%b-%y %H:%M:%S', level=logging.DEBUG)
    logger = logging.getLogger(__name__)

#  Defined here rather than in common.py so this module still runs standalone.
WAYLAND_HELP_URL = 'https://github.com/autokey/autokey/wiki/Wayland-Setup-and-Permissions'

def _is_gnome():
    session_desktop = os.environ.get('XDG_SESSION_DESKTOP', '')
    return session_desktop.lower() == 'gnome' or 'GNOME_DESKTOP_SESSION_ID' in os.environ


def _is_kde():
    current_desktop = os.environ.get('XDG_CURRENT_DESKTOP', '')
    session_desktop = os.environ.get('XDG_SESSION_DESKTOP', '')
    names = current_desktop.lower().split(':') + [session_desktop.lower()]
    return any(name in ('kde', 'plasma') for name in names)


def _find_udev_rule():
    #  Where the udev rule ends up depends on how AutoKey was installed.
    name = '10-autokey.rules'
    installed = Path('share', 'autokey', 'uinput-udev-rule', name)
    candidates = [Path(__file__).resolve().parents[2] / 'config' / name]  # source tree
    candidates += [Path(prefix) / installed for prefix in (sys.prefix, site.USER_BASE, '/usr/local', '/usr')]
    return next((path for path in candidates if path.is_file()), None)


def waylandChecks():

    try:
        #  only do this stuff when running under Wayland
        if os.environ.get('XDG_SESSION_TYPE') != "wayland":
            return True

        #  Check if running on a supported desktop environment
        if _is_gnome() or _is_kde():
            logger.debug(f"waylandChecks() found AutoKey running under a supported desktop environment")
        else:
            logger.debug(f"waylandChecks() found AutoKey running under an unsupported desktop environment, displaying popup.")
            __show_unsupported_desktop_popup()
            return False
    except Exception as e:
        logger.exception('Unexpected exception in waylandChecks() while examining environment variables')
        return False

    #  Which parts of the setup are missing?  Each one needs its own fix.
    extension_missing = False
    group_missing = False
    uinput_blocked = False

    #  Gnome check: is the Gnome Shell extension present?
    #  (KDE's KWin-scripting bridge needs no equivalent external component.)
    if _is_gnome():
        ext_id = 'autokey-gnome-extension@autokey'
        try:
            #  Untranslated output, so that it can be matched below
            proc = subprocess.run(f'gnome-extensions info {ext_id}', shell=True, capture_output=True, check=True,
                                  env={**os.environ, 'LC_ALL': 'C.UTF-8', 'LANGUAGE': 'C'})
            info = proc.stdout.decode('utf-8')
            #  GNOME Shell does not load such an extension, even though it can be enabled
            if 'OUT OF DATE' in info:
                logger.critical('waylandChecks() found that the AutoKey Gnome Shell extension is out of date, displaying popup')
                __show_popup('AutoKey System Configuration Needed', _outdated_extension_message())
                return False
            if 'Enabled: Yes' in info:
                logger.debug('waylandChecks() found the AutoKey Gnome Shell extension')
            else:
                logger.debug('waylandChecks() found the AutoKey Gnome Shell extension but it is disabled.  Attempting to enable it.')
                subprocess.run(f'gnome-extensions enable {ext_id}', shell=True, capture_output=True, check=True)
        except Exception:
            logger.critical('waylandChecks() did not find the AutoKey Gnome Shell extension, displaying popup')
            extension_missing = True

    #  Wayland check: is the user in the input user group"
    group = 'input'
    user = getpass.getuser()
    try:
        input_group = grp.getgrnam(group)
    except KeyError:
        logger.critical(f'waylandChecks() did not find the "{group}" user group, displaying popup.')
        group_missing = True
    else:
        if user in input_group.gr_mem or os.geteuid() == 0:
            logger.debug(f'waylandChecks() found the "{user}" userid in the "{group}" user group.')
        else:
            logger.critical(f'waylandChecks() did not find the "{user}" userid in the "{group}" user group, displaying popup.')
            group_missing = True

    #  Wayland check: have write access to the /dev/uinput device?
    if os.access('/dev/uinput', os.W_OK):
        logger.debug(f'waylandChecks() found write access to the /dev/uinput device')
    else:
        logger.critical(f'waylandChecks() did not find write access to the /dev/uinput device')
        uinput_blocked = True

    #  Soft check: is a clipboard helper pyperclip can use present? This is
    #  a warning only, not a show_popup blocker -- xclip works via the
    #  XWayland fallback on both GNOME and KDE Wayland, so wl-clipboard is
    #  not a hard requirement, and this check exists purely to surface a
    #  clear diagnostic if neither is installed rather than a confusing
    #  failure the first time a script touches the clipboard.
    if not any(shutil.which(p) for p in ('xclip', 'wl-copy', 'wl-paste')):
        logger.warning(
            'waylandChecks() did not find xclip or wl-clipboard (wl-copy/wl-paste) -- '
            'AutoKey clipboard operations will fail until one of these is installed.'
        )

    #  If there was a problem, throw up a popup box
    if extension_missing or group_missing or uinput_blocked:
        title = _('AutoKey System Configuration Needed')
        __show_popup(title, _setup_message(user, group, group_missing, uinput_blocked, extension_missing))
        return False

    return True

def _setup_message(user, group, group_missing, uinput_blocked, extension_missing):
    commands = []
    if group_missing:
        commands.append(f'sudo usermod -a -G "{group}" "{user}"')
    if uinput_blocked:
        rule = _find_udev_rule()
        if rule:
            commands.append(f'sudo cp "{rule}" /etc/udev/rules.d/')
            commands.append('sudo udevadm control --reload')
            commands.append('sudo udevadm trigger --sysname-match=uinput')
    needs_sudo = bool(commands)
    #  The KWin-scripting bridge on KDE needs no equivalent of this extension.
    if extension_missing:
        commands.append('gnome-extensions install --force /usr/share/autokey/gnome-shell-extension/autokey-gnome-extension@autokey.shell-extension.zip')

    paragraphs = [_('Your user id is not configured to run AutoKey under Wayland.  If this is your <b>first time</b> running AutoKey, try <b>rebooting</b> your system and starting AutoKey again.')]
    if commands:
        paragraphs.append(_('Otherwise, enter the following, then reboot:'))
        paragraphs.append('<br />'.join(commands))
    if needs_sudo:
        paragraphs.append(_('The sudo commands need administrator rights.  If you do not have them, or someone else manages this computer, see the help page before changing anything.'))
    paragraphs.append(_('Help: {url}').format(url=WAYLAND_HELP_URL))
    return '<br /><br />'.join(paragraphs)

def _outdated_extension_message():
    return '<br /><br />'.join([
        'The AutoKey GNOME Shell extension does not support this version of GNOME Shell, so GNOME has not loaded it.',
        'If you have just installed or updated AutoKey, log out, log back in and start AutoKey again. Otherwise check for a newer version of AutoKey.',
        f'Help: {WAYLAND_HELP_URL}',
    ])

def __show_unsupported_desktop_popup():
        dte = os.environ.get('XDG_SESSION_DESKTOP') or os.environ.get('DESKTOP_SESSION') or 'unknown'
        title = _('Unsupported Desktop Environment')
        message = _('AutoKey does not support the "{dte}" desktop environment on a system that uses the Wayland window manager like this one. The "{dte}" desktop environment is supported under X11, but not here under Wayland.  Future development may remove this restriction, please stay tuned.').format(dte=dte)
        __show_popup(title, message)

#  Show popup using kdialog, if it's installed, or zenity, otherwise write the
#  message to autokey.log
def __show_popup(title, message):
        try:
            subprocess.run(['kdialog', '--error', message, '--title', title], check=True)
        except Exception:
            try:
                zenity_message = message.replace('<br />', '\n')
                #  Wide enough that the commands are not broken across lines.
                subprocess.run(['zenity', '--error', '--width=700', f'--title={title}', f'--text={zenity_message}'], check=True)
            except Exception:
                logger.critical(message)

#  For testing purposes
if __name__ == '__main__':
    if not waylandChecks():
        print('waylandChecks() returned False')
