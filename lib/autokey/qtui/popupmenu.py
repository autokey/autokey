# Copyright (C) 2011 Chris Dekter
# Copyright (C) 2018 Thomas Hess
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

from typing import List, Union

from PyQt5.QtCore import QElapsedTimer, QObject, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import QMenu, QAction, QWidget


import autokey.configmanager.configmanager as cm
import autokey.configmanager.configmanager_constants as cm_constants
import autokey.model
import autokey.model.abstract_hotkey
import autokey.model.folder
import autokey.model.phrase
import autokey.model.script
import autokey.service

logger = __import__("autokey.logger").logger.get_logger(__name__)
FolderList = List[autokey.model.folder.Folder]
Item = Union[autokey.model.script.Script, autokey.model.phrase.Phrase]


class KeyReleaseGate(QObject):
    """
    Runs a callback once no key is held down, or after a timeout.

    A Qt popup menu opened while the hotkey that triggered it is still held
    does not get keyboard focus, so Escape and the arrow keys do nothing.
    Poll the keyboard state until the keys are released instead of sleeping
    for a fixed delay, and show the menu anyway after timeout_ms.
    """

    def __init__(self, callback, any_key_pressed, timeout_ms=600, interval_ms=20, parent=None):
        super(KeyReleaseGate, self).__init__(parent)
        self._callback = callback
        self._any_key_pressed = any_key_pressed
        self._timeout_ms = timeout_ms
        self._clock = QElapsedTimer()
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._check)

    def start(self):
        self._timer.stop()
        self._clock.start()
        self._check()

    def cancel(self):
        self._timer.stop()

    def _check(self):
        if not self._any_key_pressed() or self._clock.elapsed() >= self._timeout_ms:
            self._timer.stop()
            self._callback()
        elif not self._timer.isActive():
            self._timer.start()


class PopupMenu(QMenu):
    
    def __init__(self,
                 service: autokey.service.Service,
                 folders: FolderList=None,
                 items: List[Item]=None,
                 on_desktop: bool=True,
                 title: str=None,
                 parent=None):
        super(PopupMenu, self).__init__(parent)

        if items is None:
            items = []
        if folders is None:
            folders = []

        self.setFocusPolicy(Qt.StrongFocus)
        self.service = service
        self._on_desktop = on_desktop
        
        if title is not None:
            self.setTitle(title)
        
        if cm.ConfigManager.SETTINGS[cm_constants.SORT_BY_USAGE_COUNT]:
            logger.debug("Sorting phrase menu by usage count")
            folders.sort(key=lambda obj: obj.usageCount, reverse=True)
            items.sort(key=lambda obj: obj.usageCount, reverse=True)
        else:
            logger.debug("Sorting phrase menu by item name/title")
            folders.sort(key=lambda obj: str(obj))
            items.sort(key=lambda obj: str(obj))      
        
        if len(folders) == 1 and len(items) == 0 and on_desktop:
            # Only one folder - create menu with just its folders and items
            self.setTitle(folders[0].title)
            for folder in folders[0].folders:
                sub_menu_item = SubMenu(
                    self._getMnemonic(folder.title),
                    self,
                    service,
                    folder.folders,
                    folder.items,
                    False
                )
                self.addAction(sub_menu_item)
    
            if folders[0].folders:
                self.addSeparator()
            
            self._add_items_to_self(folders[0].items, on_desktop)
        
        else:
            # Create folder section
            for folder in folders:
                sub_menu_item = SubMenu(
                    self._getMnemonic(folder.title),
                    self,
                    service,
                    folder.folders,
                    folder.items,
                    False
                )
                self.addAction(sub_menu_item)
    
            if folders:
                self.addSeparator()
    
            self._add_items_to_self(items, on_desktop)

        if on_desktop:
            self._add_cancel_action()

    def _add_cancel_action(self):
        if self.actions():
            self.addSeparator()
        cancel_action = QAction("Cancel", self)
        cancel_action.triggered.connect(self.close)
        self.addAction(cancel_action)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
            event.accept()
            return
        super(PopupMenu, self).keyPressEvent(event)

    def _add_item(self, description, item):
        action = ItemAction(self, self._getMnemonic(description), item, self.service.item_selected)
        self.addAction(action)
        
    def _add_items_to_self(self, items, on_desktop):
        # Create item (script/phrase) section
        if cm.ConfigManager.SETTINGS[cm_constants.SORT_BY_USAGE_COUNT]:
            items.sort(key=lambda obj: obj.usageCount, reverse=True)
        else:
            items.sort(key=lambda obj: str(obj))
            
        for item in items:
            if on_desktop:
                self._add_item(item.get_description(self.service.lastStackState), item)
            else:
                self._add_item(item.description, item)

    def _getMnemonic(self, desc):
        #if 1 < 10 and '&' not in desc and self._onDesktop:
        #    ret = "&%d - %s" % (self.__i, desc)
        #    self.__i += 1
        #    return ret
        #else:
        # FIXME - menu does not get keyboard focus, so mnemonic is useless
        return desc


class SubMenu(QAction):
    """
    This QAction is used to create submenu in the popup menu.
    It gets used when a folder with a sub-folder has a
    hotkey assigned, to recursively show subfolder contents.
    """

    def __init__(self,
                 title: str,
                 parent: PopupMenu,
                 service,
                 folders: FolderList=None,
                 items: List[Item]=None,
                 on_desktop: bool=True):
        icon = QIcon.fromTheme("folder")
        super(SubMenu, self).__init__(icon, title, parent)
        self.setMenu(PopupMenu(service, folders, items, on_desktop, title, parent))

    def setParent(self, parent: QWidget=None):
        super(SubMenu, self).setParent(parent)
        self.menu().setParent(parent)


class ItemAction(QAction):

    action_sig = pyqtSignal([autokey.model.abstract_hotkey.AbstractHotkey], name="action_sig")

    def __init__(self, parent: QWidget, description: str, item: Item, target):
        icon = ItemAction._icon_for_item(item)
        super(ItemAction, self).__init__(icon, description, parent)

        self.item = item
        self.triggered.connect(lambda: self.action_sig.emit(self.item))
        self.action_sig.connect(target)

    @staticmethod
    def _icon_for_item(item: Item) -> QIcon:
        if isinstance(item, autokey.model.script.Script):
            return QIcon.fromTheme("text-x-python")
        elif isinstance(item, autokey.model.phrase.Phrase):
            return QIcon.fromTheme("text-x-generic")
        else:
            error_msg = "ItemAction got unknown item. Expected Union[autokey.model.script.Script, autokey.model.phrase.Phrase], " \
                        "got '{}'".format(str(type(item)))
            logger.error(error_msg)
            raise ValueError(error_msg)
