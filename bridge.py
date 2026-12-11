"""
bridge.py - HTTP <-> ADS bridge between the HMI (api.php) and the TwinCAT 2 PLC.

How it keeps the load on the PLC low and predictable:
  * ONE persistent ADS connection, instead of opening and closing a new one
    on every HTTP request.
  * ONE background poller reads every displayed value (mode, positions,
    axis toggles, thickness, speeds) in a single bundled ADS "sum read"
    every POLL_INTERVAL seconds. HTTP reads are answered from that snapshot,
    so the PLC sees the same small, steady load no matter how many screens
    are open or how often they poll.
  * Variable handles are resolved once per connection, so each write is a
    single ADS call.
  * All ADS traffic goes through one lock (pyads connections are not
    thread-safe), so writes and the poller never collide.

Safety:
  * Listens on 127.0.0.1 only. The web app reaches it via localhost, and
    nobody on the network can bypass the HMI and drive the machine directly.
  * The mode lock is also enforced here, with a fresh read of the mode right
    before a press. Releases (state=0) always go through, so an output can
    never be left on because the mode changed while a button was held.

PLC symbol names marked TODO are placeholders: adjust them in the
"PLC SYMBOLS" section below. A symbol that doesn't exist on the PLC does NOT
take the bridge down: it is logged at connect time, left out of the bundled
read, and only the routes that need it fail (HTTP 501). GET /health lists
any missing symbols.

Requires pyads >= 3.3 (read_list_by_name) and Flask. Optional: waitress
(production WSGI server). Without it, Flask's built-in server is used.
"""
import logging
import math
import os
import re
import threading
import time

import pyads
from flask import Flask, jsonify, request

log = logging.getLogger('bridge')

# =====================================================================
# CONNECTION SETTINGS (environment variables override these defaults)
# =====================================================================

# This bridge's own AMS Net ID. Must match the route configured on the
# TwinCAT side. Convention: the Pi's real IP + ".1.1".
LOCAL_AMS_NET_ID = os.environ.get('LOCAL_AMS_NET_ID', '192.168.0.20.1.1')

PLC_AMS_NET_ID = os.environ.get('PLC_AMS_NET_ID', '5.13.228.76.1.1')
PLC_IP_ADDRESS = os.environ.get('PLC_IP_ADDRESS', '192.168.0.10')
PLC_PORT = int(os.environ.get('PLC_PORT', '801'))  # TwinCAT 2, first runtime

# HTTP side. 127.0.0.1 = reachable only from this machine (the web app runs
# with network_mode: host and uses localhost, see config.php).
HTTP_HOST = os.environ.get('BRIDGE_HTTP_HOST', '127.0.0.1')
HTTP_PORT = int(os.environ.get('BRIDGE_HTTP_PORT', '5000'))

# Bundled read interval. 0.2 s = 5 small reads per second in total,
# independent of the number of HMI screens.
POLL_INTERVAL = float(os.environ.get('POLL_INTERVAL', '0.2'))

# If no successful read for this long, reads answer 503 instead of
# serving old values as if they were current.
STALE_AFTER = float(os.environ.get('STALE_AFTER', '2.0'))

# Wait between reconnect attempts while the PLC is unreachable.
RECONNECT_DELAY = float(os.environ.get('RECONNECT_DELAY', '1.0'))

# How long the Clear Log trigger is held TRUE. Must be longer than one PLC
# cycle so the PLC sees the rising edge.
CLEAR_LOG_PULSE = float(os.environ.get('CLEAR_LOG_PULSE', '0.2'))

# =====================================================================
# PLC SYMBOLS
# TwinCAT 2 global variables are addressed as ".NAME".
# Names marked TODO are placeholders - adjust them to your PLC project.
# =====================================================================
BOOL = pyads.PLCTYPE_BOOL
LREAL = pyads.PLCTYPE_LREAL
INT = pyads.PLCTYPE_INT

# --- Mode: FALSE = Manual, TRUE = Auto
SYM_MODE = ('.BMODE', BOOL)

# --- Auto-mode buttons (momentary: TRUE while held)
COMMAND_SYMBOLS = {
    'start': ('.GAUTOMATICCONTROLS.BSTART', BOOL),
    'stop':  ('.GAUTOMATICCONTROLS.BSTOP', BOOL),
    'reset': ('.GAUTOMATICCONTROLS.BRESET', BOOL),              # TODO: real name
}

# --- Clear log trigger (pulsed TRUE -> FALSE by the bridge)
SYM_CLEAR_LOG = ('.BCLEAR_LOG', BOOL)        # TODO: real name

# --- Positions (read only)
POSITION_SYMBOLS = {
    'x': ('.GPOSITION.FPOS_X', LREAL),
    'y': ('.GPOSITION.FPOS_Y', LREAL),
    'z': ('.GPOSITION.FPOS_Z', LREAL),
}

# --- Jog (momentary)
JOG_SYMBOLS = {
    ('x', 'plus'):  ('.GMANUALCONTROLS.BJOG_X_PLUS', BOOL),
    ('x', 'minus'): ('.GMANUALCONTROLS.BJOG_X_MINUS', BOOL),
    ('y', 'plus'):  ('.GMANUALCONTROLS.BJOG_Y_PLUS', BOOL),
    ('y', 'minus'): ('.GMANUALCONTROLS.BJOG_Y_MINUS', BOOL),
    ('z', 'plus'):  ('.GMANUALCONTROLS.BJOG_Z_PLUS', BOOL),
    ('z', 'minus'): ('.GMANUALCONTROLS.BJOG_Z_MINUS', BOOL),
}

# --- Axis X/Y/Z toggles (latched on/off)
AXIS_SYMBOLS = {
    'x': ('.GMANUALCONTROLS.BAXIS_X_ENABLE', BOOL),                 # TODO: real name
    'y': ('.GMANUALCONTROLS.BAXIS_Y_ENABLE', BOOL),                 # TODO: real name
    'z': ('.GMANUALCONTROLS.BAXIS_Z_ENABLE', BOOL),                 # TODO: real name
}

# --- Per-axis Reset / Stop (momentary)
AXIS_ACTION_SYMBOLS = {
    ('x', 'reset'): ('.GMANUALCONTROLS.BAXIS_X_RESET', BOOL),  # TODO: real name
    ('x', 'stop'):  ('.GMANUALCONTROLS.BAXIS_X_STOP', BOOL),   # TODO: real name
    ('y', 'reset'): ('.GMANUALCONTROLS.BAXIS_Y_RESET', BOOL),  # TODO: real name
    ('y', 'stop'):  ('.GMANUALCONTROLS.BAXIS_Y_STOP', BOOL),   # TODO: real name
    ('z', 'reset'): ('.GMANUALCONTROLS.BAXIS_Z_RESET', BOOL),  # TODO: real name
    ('z', 'stop'):  ('.GMANUALCONTROLS.BAXIS_Z_STOP', BOOL),   # TODO: real name
}

# --- Settings (Auto tab): Material Thickness, decimal >= 0
SETTINGS_SYMBOLS = {
    'thickness': ('.GAUTOMATSETTINGS.FTHICKNESS', LREAL),     # TODO: real name (LREAL or REAL)
}

# --- Per-axis Speed (Manual tab): whole number 0..100
SPEED_SYMBOLS = {
    'x': ('.GMANUALCONTROLS.lrSPEED_X', LREAL),                 # TODO: real name and type
    'y': ('.GMANUALCONTROLS.lrSPEED_Y', LREAL),                 # TODO: real name and type
    'z': ('.GMANUALCONTROLS.lrSPEED_Z', LREAL),                 # TODO: real name and type
}

# Everything the poller reads in one bundled request.
POLLED = ([SYM_MODE]
          + list(POSITION_SYMBOLS.values())
          + list(AXIS_SYMBOLS.values())
          + list(SETTINGS_SYMBOLS.values())
          + list(SPEED_SYMBOLS.values()))

# Every symbol the bridge uses, name -> PLC type.
ALL_SYMBOLS = dict(POLLED
                   + list(COMMAND_SYMBOLS.values())
                   + [SYM_CLEAR_LOG]
                   + list(JOG_SYMBOLS.values())
                   + list(AXIS_ACTION_SYMBOLS.values()))


# =====================================================================
# ADS CONNECTION
# =====================================================================

class SymbolMissing(Exception):
    """A symbol is configured here but doesn't exist on the PLC."""


class NoData(Exception):
    """No sufficiently fresh snapshot from the PLC."""


ADS_SERVICE_NOT_SUPPORTED = 0x701


class Plc:
    """One persistent ADS connection shared by the poller and all requests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.conn = None
        self.handles = {}
        self.missing = set()
        self.use_sum_read = True

    # -- connection management (call with self.lock held) ---------------
    def _connect(self):
        conn = pyads.Connection(PLC_AMS_NET_ID, PLC_PORT, PLC_IP_ADDRESS)
        conn.open()
        handles, missing = {}, set()
        try:
            for name in ALL_SYMBOLS:
                try:
                    handles[name] = conn.get_handle(name)
                except pyads.ADSError:
                    missing.add(name)
        except Exception:
            conn.close()
            raise
        if missing:
            log.warning('Symbols not found on PLC (adjust names in bridge.py): %s',
                        ', '.join(sorted(missing)))
        self.conn, self.handles, self.missing = conn, handles, missing
        log.info('Connected to PLC %s (%s:%d)', PLC_AMS_NET_ID, PLC_IP_ADDRESS, PLC_PORT)

    def _drop(self):
        conn, handles = self.conn, self.handles
        self.conn, self.handles = None, {}
        if conn is None:
            return
        for h in handles.values():
            try:
                conn.release_handle(h)
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass

    def _run(self, op):
        """Run op(conn) under the lock, connecting first if needed. Any ADS
        or socket error drops the connection so the next call reconnects."""
        with self.lock:
            if self.conn is None:
                self._connect()
            try:
                return op(self.conn)
            except (pyads.ADSError, OSError):
                self._drop()
                raise

    def _handle(self, name):
        h = self.handles.get(name)
        if h is None:
            raise SymbolMissing(name)
        return h

    # -- public operations -----------------------------------------------
    def read(self, symbol):
        """Fresh single read (used for the mode check right before a press)."""
        name, plc_type = symbol
        return self._run(lambda c: c.read_by_name(name, plc_type, handle=self._handle(name)))

    def write(self, symbol, value):
        name, plc_type = symbol
        self._run(lambda c: c.write_by_name(name, value, plc_type, handle=self._handle(name)))
        snapshot.update_value(name, value)  # show the change without waiting for the next poll

    def read_bundle(self):
        """Read every polled symbol that exists on the PLC, in one request
        if the PLC supports ADS sum commands, one by one otherwise."""
        def op(c):
            names = [name for name, _ in POLLED if name in self.handles]
            if not names:
                return {}
            if self.use_sum_read:
                try:
                    return c.read_list_by_name(names)
                except pyads.ADSError as e:
                    if getattr(e, 'err_code', None) != ADS_SERVICE_NOT_SUPPORTED:
                        raise
                    log.warning('PLC does not support bundled reads; falling back to single reads')
                    self.use_sum_read = False
            return {n: c.read_by_name(n, ALL_SYMBOLS[n], handle=self.handles[n]) for n in names}
        return self._run(op)

    def status(self):
        with self.lock:
            return {'connected': self.conn is not None,
                    'missing_symbols': sorted(self.missing),
                    'bundled_reads': self.use_sum_read}


plc = Plc()


# =====================================================================
# SNAPSHOT + POLLER
# =====================================================================

class Snapshot:
    def __init__(self):
        self.lock = threading.Lock()
        self.values = {}
        self.updated = None  # time.monotonic() of last successful read

    def replace(self, values):
        with self.lock:
            self.values = dict(values)
            self.updated = time.monotonic()

    def update_value(self, name, value):
        with self.lock:
            if name in self.values:
                self.values[name] = value

    def get(self, symbol):
        name = symbol[0]
        with self.lock:
            if self.updated is None or time.monotonic() - self.updated > STALE_AFTER:
                raise NoData()
            if name not in self.values:
                raise SymbolMissing(name)
            return self.values[name]

    def age(self):
        with self.lock:
            return None if self.updated is None else round(time.monotonic() - self.updated, 3)


snapshot = Snapshot()


def poll_forever():
    last_error = None
    while True:
        started = time.monotonic()
        try:
            snapshot.replace(plc.read_bundle())
            if last_error is not None:
                log.info('PLC reads OK again')
                last_error = None
        except Exception as e:  # keep polling whatever happens
            msg = f'{type(e).__name__}: {e}'
            if msg != last_error:  # log each distinct error once, not 5x per second
                log.error('PLC read failed: %s', msg)
                last_error = msg
            time.sleep(RECONNECT_DELAY)
            continue
        time.sleep(max(0.0, POLL_INTERVAL - (time.monotonic() - started)))


def start_poller():
    threading.Thread(target=poll_forever, name='plc-poller', daemon=True).start()


# =====================================================================
# HTTP ROUTES
# Same paths, parameters and responses that api.php expects.
# =====================================================================

app = Flask(__name__)


@app.errorhandler(SymbolMissing)
def _symbol_missing(e):
    return f'PLC symbol not found: {e}', 501


@app.errorhandler(NoData)
def _no_data(e):
    return 'No fresh data from PLC', 503


@app.errorhandler(pyads.ADSError)
def _ads_error(e):
    log.error('ADS error: %s', e)
    return f'PLC communication error: {e}', 503


@app.errorhandler(OSError)
def _os_error(e):
    log.error('Connection error: %s', e)
    return f'PLC connection error: {e}', 503


def is_bit(v):
    return v in ('0', '1')


def wrong_mode(need_auto):
    """Fresh read of the mode. Returns an error response, or None if OK."""
    if bool(plc.read(SYM_MODE)) != need_auto:
        return ('Only allowed in Auto mode' if need_auto else 'Only allowed in Manual mode'), 403
    return None


def finite_or_none(v):
    v = float(v)
    return v if math.isfinite(v) else None


# --- Health (for setup/diagnostics) ----------------------------------
@app.route('/health', methods=['GET'])
def health():
    return jsonify({**plc.status(), 'snapshot_age_s': snapshot.age()})


# --- Mode -------------------------------------------------------------
@app.route('/mode', methods=['GET'])
def get_mode():
    return '1' if snapshot.get(SYM_MODE) else '0'


@app.route('/mode', methods=['POST'])
def set_mode():
    value = request.args.get('value')
    if not is_bit(value):
        return 'Invalid value', 400
    plc.write(SYM_MODE, value == '1')
    return 'OK'


# --- Position -----------------------------------------------------------
@app.route('/position', methods=['GET'])
def get_position():
    return jsonify({axis: finite_or_none(snapshot.get(sym))
                    for axis, sym in POSITION_SYMBOLS.items()})


# --- Start / Stop / Reset (Auto, momentary) ---------------------------
@app.route('/command', methods=['POST'])
def send_command():
    button = request.args.get('button')
    state = request.args.get('state')
    if button not in COMMAND_SYMBOLS or not is_bit(state):
        return 'Invalid parameters', 400
    if state == '1':
        err = wrong_mode(need_auto=True)
        if err:
            return err
    plc.write(COMMAND_SYMBOLS[button], state == '1')
    return 'OK'


# --- Jog (Manual, momentary) ------------------------------------------
@app.route('/jog', methods=['POST'])
def jog():
    key = (request.args.get('axis'), request.args.get('dir'))
    state = request.args.get('state')
    if key not in JOG_SYMBOLS or not is_bit(state):
        return 'Invalid parameters', 400
    if state == '1':
        err = wrong_mode(need_auto=False)
        if err:
            return err
    plc.write(JOG_SYMBOLS[key], state == '1')
    return 'OK'


# --- Axis toggles (Manual) --------------------------------------------
@app.route('/axis', methods=['GET'])
def get_axis():
    # The front end compares against the strings '0' / '1'.
    return jsonify({axis: '1' if snapshot.get(sym) else '0'
                    for axis, sym in AXIS_SYMBOLS.items()})


@app.route('/axis', methods=['POST'])
def set_axis():
    axis = request.args.get('axis')
    value = request.args.get('value')
    if axis not in AXIS_SYMBOLS or not is_bit(value):
        return 'Invalid parameters', 400
    err = wrong_mode(need_auto=False)
    if err:
        return err
    plc.write(AXIS_SYMBOLS[axis], value == '1')
    return 'OK'


# --- Per-axis Reset / Stop (Manual, momentary) ------------------------
@app.route('/axis_action', methods=['POST'])
def axis_action():
    key = (request.args.get('axis'), request.args.get('action'))
    state = request.args.get('state')
    if key not in AXIS_ACTION_SYMBOLS or not is_bit(state):
        return 'Invalid parameters', 400
    if state == '1':
        err = wrong_mode(need_auto=False)
        if err:
            return err
    plc.write(AXIS_ACTION_SYMBOLS[key], state == '1')
    return 'OK'


# --- Settings: Material Thickness (Auto) ------------------------------
@app.route('/settings', methods=['GET'])
def get_settings():
    return jsonify({key: finite_or_none(snapshot.get(sym))
                    for key, sym in SETTINGS_SYMBOLS.items()})


@app.route('/settings', methods=['POST'])
def set_settings():
    key = request.args.get('key')
    if key not in SETTINGS_SYMBOLS:
        return 'Invalid parameters', 400
    try:
        value = float(request.args.get('value', ''))
    except ValueError:
        return 'Invalid parameters', 400
    if not math.isfinite(value) or value < 0:
        return 'Invalid parameters', 400
    err = wrong_mode(need_auto=True)
    if err:
        return err
    plc.write(SETTINGS_SYMBOLS[key], value)
    return 'OK'


# --- Per-axis Speed (Manual) ------------------------------------------
@app.route('/speed', methods=['GET'])
def get_speed():
    return jsonify({axis: int(snapshot.get(sym)) for axis, sym in SPEED_SYMBOLS.items()})


@app.route('/speed', methods=['POST'])
def set_speed():
    axis = request.args.get('axis')
    raw = (request.args.get('value') or '').strip()
    if axis not in SPEED_SYMBOLS or not re.fullmatch(r'[0-9]+', raw) or int(raw) > 100:
        return 'Invalid parameters', 400
    err = wrong_mode(need_auto=False)
    if err:
        return err
    plc.write(SPEED_SYMBOLS[axis], int(raw))
    return 'OK'


# --- Clear log (rising-edge pulse) ------------------------------------
@app.route('/clear_log', methods=['POST'])
def clear_log():
    plc.write(SYM_CLEAR_LOG, True)

    def end_pulse():
        try:
            plc.write(SYM_CLEAR_LOG, False)
        except Exception as e:
            log.error('Could not reset clear-log trigger: %s', e)

    # Reset from a timer so the request (and the ADS lock) isn't held
    # for the length of the pulse.
    threading.Timer(CLEAR_LOG_PULSE, end_pulse).start()
    return 'OK'


# =====================================================================
# MAIN
# =====================================================================

def main():
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    pyads.set_local_address(LOCAL_AMS_NET_ID)
    start_poller()

    try:
        from waitress import serve
    except ImportError:
        log.warning('waitress not installed - using Flask development server '
                    '(pip install waitress for production)')
        app.run(host=HTTP_HOST, port=HTTP_PORT, threaded=True, use_reloader=False)
    else:
        log.info('Serving on http://%s:%d', HTTP_HOST, HTTP_PORT)
        serve(app, host=HTTP_HOST, port=HTTP_PORT, threads=8)


if __name__ == '__main__':
    main()
