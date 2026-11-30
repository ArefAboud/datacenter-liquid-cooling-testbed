#!/usr/bin/env python3
"""
pwm_uart.py - Control a UART PWM signal-generator module (XY-PWM / XY-LPWM style)
through a Waveshare Industrial USB to 4CH TTL converter (or any USB-UART adapter).

Protocol (from the module manual):
    9600 baud, 8 data bits, no parity, 1 stop bit, no flow control
    "F101"   -> 101 Hz         (F001 .. F999   : 1 Hz .. 999 Hz)
    "F1.05"  -> 1.05 kHz       (F1.00 .. F9.99 : 1.00 .. 9.99 kHz)
    "F10.5"  -> 10.5 kHz       (F10.0 .. F99.9 : 10.0 .. 99.9 kHz)
    "F1.0.5" -> 105 kHz        (F1.0.0 .. F1.5.0 : 100 .. 150 kHz)
    "D050"   -> 50 % duty      (D001 .. D100)
    "read"   -> module returns its current settings
    Replies: "DOWN" = success, "FALL" = failure

Wiring (each of the 4 channels on the Waveshare board is an independent port):
    Adapter TXD -> module RXD
    Adapter RXD -> module TXD
    Adapter GND -> module GND
    Set the adapter's level switch to match the module's logic level (3.3 V or 5 V).
    Power the module from its own VIN/GND supply as described in its manual.

Requires: pip install pyserial

Examples:
    python pwm_uart.py --list
    python pwm_uart.py -p /dev/ttyACM0 --freq 25000 --duty 40
    python pwm_uart.py -p COM5 --read
    python pwm_uart.py -p /dev/ttyACM0 -i          # interactive shell
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from dataclasses import dataclass
from typing import Optional

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # pragma: no cover
    sys.exit("pyserial is required:  pip install pyserial")


BAUDRATE = 9600
MIN_HZ = 1
MAX_HZ = 150_000


class PWMError(Exception):
    """Raised when the module rejects a command or does not answer."""


@dataclass
class PWMStatus:
    raw: str
    frequency_hz: Optional[float]
    duty_percent: Optional[int]

    def __str__(self) -> str:
        f = format_hz(self.frequency_hz) if self.frequency_hz is not None else "?"
        d = f"{self.duty_percent}%" if self.duty_percent is not None else "?"
        return f"frequency={f}  duty={d}  (raw: {self.raw!r})"


# --------------------------------------------------------------------------- #
# Encoding / decoding helpers
# --------------------------------------------------------------------------- #
def encode_frequency(hz: float) -> tuple[str, float]:
    """
    Convert a frequency in Hz to the module's command string.
    Returns (command, actual_hz) - actual_hz is what the module will really output
    after rounding to the resolution available in that range.
    """
    if not (MIN_HZ <= hz <= MAX_HZ):
        raise ValueError(f"Frequency must be {MIN_HZ} Hz .. {MAX_HZ} Hz, got {hz}")

    if hz < 999.5:                                   # 1 .. 999 Hz, 1 Hz steps
        v = max(1, round(hz))
        return f"F{v:03d}", float(v)

    khz = hz / 1000.0
    if khz < 9.995:                                  # 1.00 .. 9.99 kHz, 10 Hz steps
        v = max(1.00, round(khz, 2))
        return f"F{v:.2f}", v * 1000

    if khz < 99.95:                                  # 10.0 .. 99.9 kHz, 100 Hz steps
        v = round(khz, 1)
        return f"F{v:.1f}", v * 1000

    v = min(150, round(khz))                         # 100 .. 150 kHz, 1 kHz steps
    s = f"{v:03d}"
    return f"F{s[0]}.{s[1]}.{s[2]}", v * 1000.0


def decode_frequency(token: str) -> Optional[float]:
    """Convert a frequency token as the module prints it (e.g. '101', '1.05', '10.5', '1.0.5') to Hz."""
    token = token.strip()
    if re.fullmatch(r"\d\.\d\.\d", token):           # X.X.X -> 100..150 kHz
        return int(token.replace(".", "")) * 1000.0
    if re.fullmatch(r"\d{1,3}", token):              # integer Hz
        return float(token)
    if re.fullmatch(r"\d\.\d{2}", token):            # X.XX kHz
        return float(token) * 1000
    if re.fullmatch(r"\d{2}\.\d", token):            # XX.X kHz
        return float(token) * 1000
    return None


def encode_duty(percent: int) -> str:
    if not (1 <= int(percent) <= 100):
        raise ValueError(f"Duty cycle must be 1..100 %, got {percent}")
    return f"D{int(percent):03d}"


def format_hz(hz: float) -> str:
    if hz >= 1000:
        return f"{hz / 1000:g} kHz"
    return f"{hz:g} Hz"


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
class PWMModule:
    """
    One PWM module on one serial port.

    Use as a context manager:
        with PWMModule("/dev/ttyACM0") as pwm:
            pwm.set_frequency(25_000)
            pwm.set_duty(40)
            print(pwm.read())
    """

    def __init__(self, port: str, *, timeout: float = 1.0, terminator: str = "",
                 verbose: bool = False):
        """
        port        serial device (e.g. 'COM5', '/dev/ttyACM0', '/dev/ttyCH343USB0')
        timeout     seconds to wait for a reply
        terminator  appended to each command. The manual specifies none; if your
                    module ignores commands, try '\\r\\n'.
        """
        self.port = port
        self.timeout = timeout
        self.terminator = terminator
        self.verbose = verbose
        self.ser = serial.Serial(
            port=port,
            baudrate=BAUDRATE,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            xonxoff=False,
            rtscts=False,
            dsrdtr=False,
            timeout=0.05,
        )
        time.sleep(0.1)  # let the line settle after opening

    # context-manager plumbing
    def __enter__(self) -> "PWMModule":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self.ser and self.ser.is_open:
            self.ser.close()

    # low level -------------------------------------------------------------
    def send_raw(self, cmd: str, idle: float = 0.15) -> str:
        """Send a command and return the reply text (read until the line goes idle)."""
        self.ser.reset_input_buffer()
        payload = (cmd + self.terminator).encode("ascii")
        if self.verbose:
            print(f"[{self.port}] TX {payload!r}", file=sys.stderr)
        self.ser.write(payload)
        self.ser.flush()

        buf = bytearray()
        deadline = time.monotonic() + self.timeout
        last_rx = None
        while time.monotonic() < deadline:
            chunk = self.ser.read(64)
            if chunk:
                buf += chunk
                last_rx = time.monotonic()
            elif last_rx is not None and time.monotonic() - last_rx >= idle:
                break
        reply = buf.decode("ascii", errors="replace").strip()
        if self.verbose:
            print(f"[{self.port}] RX {reply!r}", file=sys.stderr)
        return reply

    def _command(self, cmd: str) -> str:
        reply = self.send_raw(cmd)
        if not reply:
            raise PWMError(f"No reply to {cmd!r} on {self.port} (check wiring, TX/RX swap, baud, power)")
        if "FALL" in reply.upper():
            raise PWMError(f"Module rejected {cmd!r} (replied {reply!r})")
        if "DOWN" not in reply.upper():
            raise PWMError(f"Unexpected reply to {cmd!r}: {reply!r}")
        return reply

    # high level ------------------------------------------------------------
    def set_frequency(self, hz: float) -> float:
        """Set the output frequency in Hz. Returns the frequency actually programmed."""
        cmd, actual = encode_frequency(hz)
        self._command(cmd)
        return actual

    def set_duty(self, percent: int) -> int:
        """Set the duty cycle in percent (1..100)."""
        self._command(encode_duty(percent))
        return int(percent)

    def read(self) -> PWMStatus:
        """Ask the module for its current settings."""
        reply = self.send_raw("read")
        if not reply:
            raise PWMError(f"No reply to 'read' on {self.port}")
        freq = duty = None
        m = re.search(r"F\s*([\d.]+)", reply, re.I)
        if m:
            freq = decode_frequency(m.group(1).rstrip("."))
        m = re.search(r"D\s*(\d{1,3})", reply, re.I)
        if m:
            duty = int(m.group(1))
        return PWMStatus(raw=reply, frequency_hz=freq, duty_percent=duty)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def parse_freq(text: str) -> float:
    """Accept '25000', '25k', '25kHz', '1.05k', '150khz', '500hz'."""
    t = text.strip().lower().replace(" ", "")
    m = re.fullmatch(r"([\d.]+)(k|khz|hz)?", t)
    if not m:
        raise argparse.ArgumentTypeError(f"bad frequency: {text!r}")
    val = float(m.group(1))
    return val * 1000 if m.group(2) in ("k", "khz") else val


def list_ports() -> None:
    ports = list(serial.tools.list_ports.comports())
    if not ports:
        print("No serial ports found.")
        return
    for p in ports:
        vidpid = f"{p.vid:04X}:{p.pid:04X}" if p.vid is not None else "----:----"
        print(f"{p.device:<22} {vidpid}  {p.description}")
    print("\nThe Waveshare 4CH adapter shows up as four ports with the same VID:PID "
          "(one per channel A/B/C/D).")


def interactive(pwm: PWMModule) -> None:
    print(f"Connected to {pwm.port} @ {BAUDRATE} 8N1.")
    print("Commands:  f <freq>   (e.g. f 25k, f 500, f 1.05k)")
    print("           d <duty%>  (e.g. d 40)")
    print("           r          read settings")
    print("           raw <str>  send a raw command string")
    print("           q          quit")
    while True:
        try:
            line = input("pwm> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        cmd, _, arg = line.partition(" ")
        cmd = cmd.lower()
        try:
            if cmd in ("q", "quit", "exit"):
                break
            elif cmd == "f":
                actual = pwm.set_frequency(parse_freq(arg))
                print(f"OK  frequency = {format_hz(actual)}")
            elif cmd == "d":
                pwm.set_duty(int(arg))
                print(f"OK  duty = {int(arg)}%")
            elif cmd in ("r", "read"):
                print(pwm.read())
            elif cmd == "raw":
                print(repr(pwm.send_raw(arg)))
            else:
                print("Unknown command.")
        except (ValueError, PWMError, argparse.ArgumentTypeError) as e:
            print(f"ERROR: {e}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Control a UART PWM generator module over USB-TTL.")
    ap.add_argument("-p", "--port", help="serial port, e.g. COM5 or /dev/ttyACM0")
    ap.add_argument("--list", action="store_true", help="list serial ports and exit")
    ap.add_argument("-f", "--freq", type=parse_freq, help="frequency: 500, 1.05k, 25k, 150k ...")
    ap.add_argument("-d", "--duty", type=int, help="duty cycle in percent (1-100)")
    ap.add_argument("-r", "--read", action="store_true", help="read current settings")
    ap.add_argument("-i", "--interactive", action="store_true", help="interactive shell")
    ap.add_argument("--crlf", action="store_true", help="append CR+LF to commands (if the module ignores bare commands)")
    ap.add_argument("--timeout", type=float, default=1.0, help="reply timeout in seconds (default 1.0)")
    ap.add_argument("-v", "--verbose", action="store_true", help="print raw TX/RX")
    args = ap.parse_args(argv)

    if args.list:
        list_ports()
        return 0
    if not args.port:
        ap.error("--port is required (use --list to see available ports)")
    if not (args.freq or args.duty or args.read or args.interactive):
        args.read = True

    try:
        with PWMModule(args.port, timeout=args.timeout,
                       terminator="\r\n" if args.crlf else "",
                       verbose=args.verbose) as pwm:
            if args.interactive:
                interactive(pwm)
                return 0
            if args.freq is not None:
                actual = pwm.set_frequency(args.freq)
                print(f"Frequency set to {format_hz(actual)}")
            if args.duty is not None:
                pwm.set_duty(args.duty)
                print(f"Duty set to {args.duty}%")
            if args.read:
                print(pwm.read())
    except serial.SerialException as e:
        print(f"Serial error: {e}", file=sys.stderr)
        return 2
    except (ValueError, PWMError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
