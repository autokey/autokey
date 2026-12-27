#!/usr/bin/env python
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


import sys
import os.path
import queue

from PyQt5.QtCore import QObject, QEvent, Qt, pyqtSignal
from PyQt5.QtGui import QCursor, QIcon
from PyQt5.QtWidgets import QMessageBox, QApplication

import autokey.model.script
from autokey import common
# Need to set before importing some other packages
common.USED_UI_TYPE = "QT"

from autokey.autokey_app import AutokeyApplication
from autokey.abstract_ui import AutokeyUIInterface

import autokey.argument_parser
import autokey.configmanager.configmanager as cm
import autokey.configmanager.configmanager_constants as cm_constants

from autokey.qtui import common as qtui_common
from autokey.qtui.notifier import Notifier
from autokey.qtui.popupmenu import KeyReleaseGate, PopupMenu
from autokey.qtui.configwindow import ConfigWindow
from autokey.qtui.dbus_service import AppService
from autokey.logger import get_logger
import autokey.UI_common_functions as UI_common
from autokey.i18n import _, is_rtl

logger = get_logger(__name__)
del get_logger

# Need to solve metaclass conflict with QApplication and AutokeyUIInterface
class QtAppMetaClass(type(AutokeyUIInterface), type(QApplication)):
    pass

class Application(AutokeyUIInterface, QApplication, AutokeyApplication, metaclass=QtAppMetaClass):
    """
    Main application class; starting and stopping of the application is controlled
    from here, together with some interactions from the tray icon.
    """

    monitoring_disabled = pyqtSignal(bool, name="monitoring_disabled")
    show_configure_signal = pyqtSignal()

    def __init__(self, argv: list=sys.argv):
        super().__init__(argv, UI=self)
        self._translators = qtui_common.install_gettext_translator(self)
        if is_rtl():
            self.setLayoutDirection(Qt.RightToLeft)
        self.setQuitOnLastWindowClosed(False)
        logger.info("Initialising QT application")

        try:
            self.initialise()
        except Exception as e:
            logger.exception("Fatal error starting AutoKey: " + str(e))
            self.show_error_dialog(_("Fatal error starting AutoKey."), str(e))
            sys.exit(1)
        else:
            sys.exit(self.exec_())

    def initialise(self):
        #  Report why the service failed, rather than crashing later on the parts of it that are missing
        if self.serviceError:
            raise self.serviceError

        self.setWindowIcon(QIcon.fromTheme(common.ICON_FILE, qtui_common.load_icon(qtui_common.AutoKeyIcon.AUTOKEY)))
        self.__popupGate = None
        self.handler = CallbackEventHandler()
        self.notifier = Notifier(self)
        self.configWindow = ConfigWindow(self)
        # Connect the mutual connections between the tray icon and the main window
        self.configWindow.action_show_last_script_errors.triggered.connect(self.notifier.reset_tray_icon)
        self.notifier.action_view_script_error.triggered.connect(
            self.configWindow.show_script_errors_dialog.update_and_show)

        self.show_configure_signal.connect(self.show_configure, Qt.QueuedConnection)

        self.installEventFilter(KeyboardChangeFilter(self.service.mediator.interface))
        UI_common.show_config_window(self)

    def init_global_hotkeys(self, configManager):
        super().init_global_hotkeys(configManager)
        configManager.configHotkey.set_closure(self.show_configure_signal.emit)

    def config_altered(self, persistGlobal):
        super().config_altered(persistGlobal)
        self.notifier.create_assign_context_menu()

    def path_created_or_modified(self, path):
        UI_common.path_created_or_modified(self.configManager, self.configWindow, path)

    def path_removed(self, path):
        UI_common.path_removed(self.configManager, self.configWindow, path)

    def toggle_service(self):
        """
        Convenience method for toggling the expansion service on or off. This is called by the global hotkey.
        """
        self.monitoring_disabled.emit(not self.service.is_running())
        super().toggle_service()

    def shutdown(self):
        """
        Shut down qt application.
        """
        logger.info("Shutting down")
        super().autokey_shutdown()
        self.closeAllWindows()
        self.notifier.hide()
        logger.debug("All shutdown tasks complete... quitting")
        sys.exit(0)

    def notify_error(self, error: autokey.model.script.ScriptErrorRecord):
        """
        Show an error notification popup.

        :param error: The error that occurred in a Script
        """
        message = _("The script '{}' encountered an error").format(error.script_name)
        self.exec_in_main(self.notifier.notify_error, message)
        self.configWindow.script_errors_available.emit(True)

    def update_notifier_visibility(self):
        self.notifier.update_visible_status()

    def show_configure(self):
        """
        Show the configuration window, or deiconify (un-minimise) it if it's already open.
        """
        logger.info("Displaying configuration window")
        if not self.configWindow.isVisible():
            geometry = cm.ConfigManager.SETTINGS.get(cm_constants.WINDOW_GEOMETRY)
            if geometry:
                from PyQt5.QtCore import QByteArray
                self.configWindow.restoreGeometry(QByteArray.fromBase64(geometry.encode("ascii")))
            else:
                size = cm.ConfigManager.SETTINGS[cm_constants.WINDOW_DEFAULT_SIZE]
                self.configWindow.resize(size[0], size[1])
            self.configWindow.central_widget.set_splitter(self.configWindow.size())
        self.configWindow.show()
        self.configWindow.showNormal()
        self.configWindow.activateWindow()

    @staticmethod
    def show_error_dialog(message: str, details: str=None):
        """
        Convenience method for showing an error dialog.
        """
        logger.debug("Displaying Error Dialog")
        message_box = QMessageBox(
            QMessageBox.Critical,
            _("Error"),
            message,
            QMessageBox.Ok,
            None
        )
        if details:
            message_box.setDetailedText(details)
        message_box.exec_()

    def show_popup_menu(self, folders: list=None, items: list=None, onDesktop=True, title=None):
        if items is None:
            items = []
        if folders is None:
            folders = []
        self.exec_in_main(self.__createMenu, folders, items, onDesktop, title)

    def hide_menu(self):
        self.exec_in_main(self.__hideMenu)

    def __hideMenu(self):
        if self.__popupGate is not None:
            self.__popupGate.cancel()
        self.menu.hide()

    def __createMenu(self, folders, items, onDesktop, title):
        self.menu = PopupMenu(self.service, folders, items, onDesktop, title)
        if self.__popupGate is not None:
            self.__popupGate.cancel()
        self.__popupGate = KeyReleaseGate(self.__showMenu, self.__anyKeyPressed)
        self.__popupGate.start()

    def __showMenu(self):
        self.menu.popup(QCursor.pos())
        self.menu.setFocus()

    def __anyKeyPressed(self):
        interface = self.service.mediator.interface
        any_key_pressed = getattr(interface, "any_key_pressed", None)
        if any_key_pressed is None:
            return False
        try:
            return any_key_pressed()
        except Exception:
            logger.exception("Could not query the keyboard state; showing the popup menu now")
            return False

    def exec_in_main(self, callback, *args):
        self.handler.postEventWithCallback(callback, *args)


class CallbackEventHandler(QObject):

    def __init__(self):
        QObject.__init__(self)
        self.queue = queue.Queue()

    def customEvent(self, event):
        while True:
            try:
                callback, args = self.queue.get_nowait()
            except queue.Empty:
                break
            try:
                callback(*args)
            except Exception:
                logger.exception("callback event failed: %r %r", callback, args, exc_info=True)

    def postEventWithCallback(self, callback, *args):
        self.queue.put((callback, args))
        app = QApplication.instance()
        app.postEvent(self, QEvent(QEvent.User))


class KeyboardChangeFilter(QObject):

    def __init__(self, interface):
        QObject.__init__(self)
        self.interface = interface

    def eventFilter(self, obj, event):
        if event.type() == QEvent.KeyboardLayoutChange:
            self.interface.on_keys_changed()

        return QObject.eventFilter(obj, event)
