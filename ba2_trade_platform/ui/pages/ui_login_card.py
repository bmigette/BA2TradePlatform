"""Settings-page card for the web UI login. The form itself is the plain /change-password page (``ui/login.py``):
a password typed into a NiceGUI input would sit in the server's element tree and travel over the WebSocket, and
only a normal HTTP answer can give this browser its new HttpOnly cookie."""
from nicegui import ui

from ..login import CHANGE_PATH


def render_ui_login_card() -> None:
    with ui.card().classes('w-full mb-4'):
        ui.label('Web UI password').classes('text-xl font-bold mb-2')
        ui.label('One password for this instance. Changing it asks for the current one and logs every other '
                 'browser out. A browser stays logged in for 90 days after its last use; "Log out" is in the '
                 'menu. Forgotten: run ba2-trade --reset-ui-password with this instance\'s --db-file.'
                 ).classes('text-sm text-gray-500 mb-2')
        ui.button('Change password', icon='lock_reset', on_click=lambda: ui.navigate.to(CHANGE_PATH))
