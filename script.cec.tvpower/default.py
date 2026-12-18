"""Turn the TV on or off over HDMI-CEC."""

import errno
import os
import sys

import xbmc
import xbmcgui

ADDON_NAME = "CEC TV Power"
CEC_DEVICE = "/dev/aocec"
# From logical address 4 (the Vero) to 0 (the TV): Image View On, Standby
COMMANDS = {
    "tv_on": ("TV on", bytes([0x40, 0x04])),
    "tv_off": ("TV off", bytes([0x40, 0x36])),
}


def choose_command():
    """Let the user pick a command, None when cancelled."""
    index = xbmcgui.Dialog().select(
        ADDON_NAME, [label for label, _ in COMMANDS.values()]
    )
    return list(COMMANDS)[index] if index >= 0 else None


def report_error(message):
    """Log the error and show it on the screen."""
    xbmc.log(f"{ADDON_NAME}: {message}", xbmc.LOGERROR)
    xbmcgui.Dialog().notification(ADDON_NAME, message, xbmcgui.NOTIFICATION_ERROR)


def send(message):
    """Send a CEC message, OSError on failure."""
    fd = os.open(CEC_DEVICE, os.O_WRONLY)
    try:
        os.write(fd, message)
    finally:
        os.close(fd)


def main():
    command = sys.argv[1] if len(sys.argv) > 1 else choose_command()
    if command is None:
        return
    if command not in COMMANDS:
        report_error(f"Unknown command: {command}")
        return
    label, message = COMMANDS[command]
    try:
        send(message)
    except OSError as err:
        # The driver answers EPERM when the TV does not acknowledge the message
        if err.errno == errno.EPERM:
            report_error(f"{label}: the TV did not acknowledge")
        else:
            report_error(f"{label}: {err.strerror}")


if __name__ == "__main__":
    main()
