# Enables the second USB serial data port used by the online live calibrator.
# Keep the normal REPL console and CIRCUITPY USB drive available.
import usb_cdc
usb_cdc.enable(console=True, data=True)
