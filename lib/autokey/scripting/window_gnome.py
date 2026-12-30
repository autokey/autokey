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
Desktop window management based on the AutoKey GNOME Shell extension

Window matching and most operations are the same as on KDE Plasma, so they are inherited from there.
The differences are in how desktops (GNOME workspaces) are handled.
"""

from .window_kde import Window as CompositorWindow


class Window(CompositorWindow):
    """
    Window management with the AutoKey GNOME Shell extension
    """

    def switch_desktop(self, deskNum):
        """
        Not yet supported under GNOME
        """
        raise NotImplementedError

    def set_property(self, title, action, prop, matchClass=False, by_hex=False):
        """
        Not yet supported under GNOME
        """
        raise NotImplementedError

    def _go_to_desktop_of(self, window):
        #  GNOME switches to the window's workspace when it activates the window
        pass

    def _bring_to_current_desktop(self, window):
        wksid = self.mediator.windowInterface.get_active_desktop_index()
        #  Unknown with an extension loaded from before it reported the current workspace
        if wksid is not None:
            self.mediator.windowInterface.move_to_workspace(window['id'], wksid)
