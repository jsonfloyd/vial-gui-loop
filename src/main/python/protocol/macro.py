import struct

from keycodes.keycodes import Keycode
from macro.macro_action import SS_TAP_CODE, SS_DOWN_CODE, SS_UP_CODE, ActionText, ActionTap, ActionDown, ActionUp, \
    SS_QMK_PREFIX, SS_DELAY_CODE, ActionDelay, VIAL_MACRO_EXT_TAP, VIAL_MACRO_EXT_DOWN, VIAL_MACRO_EXT_UP, \
    SS_LOOP_START_CODE, SS_LOOP_END_CODE, SS_RAND_DELAY_CODE, ActionLoopStart, ActionLoopEnd, ActionRandDelay
from macro.macro_action_ui import tag_to_action
from protocol.base_protocol import BaseProtocol
from protocol.constants import CMD_VIA_MACRO_GET_COUNT, CMD_VIA_MACRO_GET_BUFFER_SIZE, CMD_VIA_MACRO_GET_BUFFER, \
    CMD_VIA_MACRO_SET_BUFFER, BUFFER_FETCH_CHUNK, VIAL_PROTOCOL_ADVANCED_MACROS
from unlocker import Unlocker
from util import chunks


def append_text_byte(sequence, value):
    if len(sequence) > 0 and isinstance(sequence[-1], bytearray):
        sequence[-1].append(value)
    else:
        sequence.append(bytearray([value]))


def decode_text_chunk(chunk):
    try:
        return bytes(chunk).decode("utf-8")
    except UnicodeDecodeError:
        # Old or truncated macro buffers can contain partial UTF-8 text.
        # Keep the macro editor usable and surface corruption as replacement chars.
        return bytes(chunk).decode("utf-8", errors="replace")


def macro_action_length_v1(data, offset):
    if data[offset] in [SS_TAP_CODE, SS_DOWN_CODE, SS_UP_CODE] and offset + 1 < len(data):
        return 2
    return 1


def macro_action_length_v2(data, offset):
    if data[offset] != SS_QMK_PREFIX or offset + 1 >= len(data):
        return 1

    act = data[offset + 1]
    if act in [SS_TAP_CODE, SS_DOWN_CODE, SS_UP_CODE]:
        return 3 if offset + 2 < len(data) else 1
    if act in [VIAL_MACRO_EXT_TAP, VIAL_MACRO_EXT_DOWN, VIAL_MACRO_EXT_UP]:
        return 4 if offset + 3 < len(data) else 1
    if act == SS_DELAY_CODE:
        return 4 if offset + 3 < len(data) else 1
    if act in [SS_LOOP_START_CODE, SS_LOOP_END_CODE]:
        return 2
    if act == SS_RAND_DELAY_CODE:
        return 6 if offset + 5 < len(data) else 1

    # Malformed or unknown control sequence. Match deserializer behavior and
    # skip the prefix + opcode as a best effort.
    return 2


def split_macro_buffer(data, macro_count, vial_protocol):
    macros = []
    start = 0
    offset = 0
    action_length = macro_action_length_v2 if vial_protocol >= VIAL_PROTOCOL_ADVANCED_MACROS else macro_action_length_v1

    while offset < len(data) and len(macros) < macro_count:
        if data[offset] == 0:
            macros.append(bytes(data[start:offset]))
            offset += 1
            start = offset
            continue
        offset += action_length(data, offset)

    if len(macros) < macro_count and start < len(data):
        macros.append(bytes(data[start:offset]))

    if len(macros) < macro_count:
        macros += [b""] * (macro_count - len(macros))
    return macros[:macro_count]


def macro_deserialize_v1(data):
    """
    Deserialize a single macro, protocol version 1
    """

    out = []
    sequence = []
    data = bytearray(data)
    while len(data) > 0:
        if data[0] in [SS_TAP_CODE, SS_DOWN_CODE, SS_UP_CODE]:
            if len(data) < 2:
                break

            # append to previous *_CODE if it's the same type, otherwise create a new entry
            if len(sequence) > 0 and isinstance(sequence[-1], list) and sequence[-1][0] == data[0]:
                sequence[-1][1].append(data[1])
            else:
                sequence.append([data[0], [data[1]]])

            data.pop(0)
            data.pop(0)
        else:
            append_text_byte(sequence, data[0])
            data.pop(0)
    for s in sequence:
        if isinstance(s, bytearray):
            out.append(ActionText(decode_text_chunk(s)))
        else:
            keycodes = s[1]
            cls = {SS_TAP_CODE: ActionTap, SS_DOWN_CODE: ActionDown, SS_UP_CODE: ActionUp}[s[0]]
            keycodes = [Keycode.serialize(kc) for kc in keycodes]
            out.append(cls(keycodes))
    return out


def macro_deserialize_v2(data):
    """
    Deserialize a single macro, protocol version 2
    """

    out = []
    sequence = []
    data = bytearray(data)
    while len(data) > 0:
        if data[0] == SS_QMK_PREFIX:
            if len(data) < 2:
                break

            act = data[1]
            if act in [SS_TAP_CODE, SS_DOWN_CODE, SS_UP_CODE,
                       VIAL_MACRO_EXT_TAP, VIAL_MACRO_EXT_DOWN, VIAL_MACRO_EXT_UP]:
                if act in [SS_TAP_CODE, SS_DOWN_CODE, SS_UP_CODE]:
                    if len(data) < 3:
                        break
                    length = 3
                    kc = data[2]
                else:
                    remap = {VIAL_MACRO_EXT_TAP: SS_TAP_CODE,
                             VIAL_MACRO_EXT_DOWN: SS_DOWN_CODE,
                             VIAL_MACRO_EXT_UP: SS_UP_CODE}
                    act = remap[act]
                    if len(data) < 4:
                        break
                    length = 4
                    kc = struct.unpack("<H", data[2:4])[0]
                    # see decode_keycode() in qmk
                    if kc > 0xFF00:
                        kc = (kc & 0xFF) << 8

                # append to previous *_CODE if it's the same type, otherwise create a new entry
                if len(sequence) > 0 and isinstance(sequence[-1], list) and sequence[-1][0] == act:
                    sequence[-1][1].append(kc)
                else:
                    sequence.append([act, [kc]])

                for x in range(length):
                    data.pop(0)
            elif act == SS_DELAY_CODE:
                if len(data) < 4:
                    break

                # decode the delay
                delay = (data[2] - 1) + (data[3] - 1) * 255
                sequence.append([SS_DELAY_CODE, delay])

                for x in range(4):
                    data.pop(0)
            elif act in [SS_LOOP_START_CODE, SS_LOOP_END_CODE]:
                sequence.append([act, None])
                data.pop(0)
                data.pop(0)
            elif act == SS_RAND_DELAY_CODE:
                if len(data) < 6:
                    break
                minimum, maximum = struct.unpack("<HH", data[2:6])
                sequence.append([SS_RAND_DELAY_CODE, (minimum, maximum)])
                for x in range(6):
                    data.pop(0)
            else:
                # it is clearly malformed, just skip this byte and hope for the best
                data.pop(0)
                data.pop(0)
        else:
            append_text_byte(sequence, data[0])
            data.pop(0)
    for s in sequence:

        if isinstance(s, bytearray):
            out.append(ActionText(decode_text_chunk(s)))
        else:
            args = None
            if s[0] in [SS_TAP_CODE, SS_DOWN_CODE, SS_UP_CODE]:
                args = s[1]
                if args is not None:
                    args = [Keycode.serialize(kc) for kc in args]
            elif s[0] == SS_DELAY_CODE:
                args = s[1]
            elif s[0] == SS_RAND_DELAY_CODE:
                args = s[1]

            if args is not None:
                cls = {SS_TAP_CODE: ActionTap, SS_DOWN_CODE: ActionDown, SS_UP_CODE: ActionUp,
                       SS_DELAY_CODE: ActionDelay, SS_RAND_DELAY_CODE: ActionRandDelay}[s[0]]
                if s[0] == SS_RAND_DELAY_CODE:
                    out.append(cls(args[0], args[1]))
                else:
                    out.append(cls(args))
            elif s[0] == SS_LOOP_START_CODE:
                out.append(ActionLoopStart())
            elif s[0] == SS_LOOP_END_CODE:
                out.append(ActionLoopEnd())
    return out


class ProtocolMacro(BaseProtocol):

    def validate_macro(self, macro):
        stack = []
        for idx, action in enumerate(macro):
            if isinstance(action, ActionLoopStart):
                stack.append(idx)
            elif isinstance(action, ActionLoopEnd):
                if len(stack) == 0:
                    raise RuntimeError("LOOP_END without matching LOOP_START at action {}".format(idx))
                stack.pop()
            elif isinstance(action, ActionRandDelay):
                ActionRandDelay.validate_delay_range(action.minimum, action.maximum)
        if len(stack) > 0:
            raise RuntimeError("unclosed LOOP_START at action {}".format(stack[-1]))

    def validate_macros(self, macros):
        for idx, macro in enumerate(macros):
            try:
                self.validate_macro(macro)
            except RuntimeError as e:
                raise RuntimeError("Macro M{}: {}".format(idx, e))

    def reload_macros_early(self):
        """ Reload macro information that doesn't require any info about keycodes, i.e. number of macros """
        data = self.usb_send(self.dev, struct.pack("B", CMD_VIA_MACRO_GET_COUNT), retries=20)
        self.macro_count = data[1]
        data = self.usb_send(self.dev, struct.pack("B", CMD_VIA_MACRO_GET_BUFFER_SIZE), retries=20)
        self.macro_memory = struct.unpack(">H", data[1:3])[0]

    def reload_macros_late(self):
        """ Load actual keycodes """
        self.macro = b""
        if self.macro_memory:
            # now retrieve the entire buffer, MACRO_CHUNK bytes at a time, as that is what fits into a packet
            for x in range(0, self.macro_memory, BUFFER_FETCH_CHUNK):
                sz = min(BUFFER_FETCH_CHUNK, self.macro_memory - x)
                data = self.usb_send(self.dev, struct.pack(">BHB", CMD_VIA_MACRO_GET_BUFFER, x, sz), retries=20)
                self.macro += data[4:4 + sz]
            macros = split_macro_buffer(self.macro, self.macro_count, self.vial_protocol)
            self.macro = b"\x00".join(macros) + b"\x00"

    def reload_macros(self):
        """ Loads macro information from the keyboard """
        self.reload_macros_early()
        self.reload_macros_late()

    def set_macro(self, data):
        if len(data) > self.macro_memory:
            raise RuntimeError("the macro is too big: got {} max {}".format(len(data), self.macro_memory))

        for x, chunk in enumerate(chunks(data, BUFFER_FETCH_CHUNK)):
            off = x * BUFFER_FETCH_CHUNK
            self.usb_send(self.dev, struct.pack(">BHB", CMD_VIA_MACRO_SET_BUFFER, off, len(chunk)) + chunk,
                          retries=20)
        self.macro = data

    def save_macro(self):
        macros = self.macros_deserialize(self.macro)
        out = []
        for macro in macros:
            out.append([act.save() for act in macro])
        return out

    def restore_macros(self, macros):
        if not isinstance(macros, list):
            return

        full_macro = []
        for macro in macros:
            actions = []
            for act in macro:
                if act[0] in tag_to_action:
                    obj = tag_to_action[act[0]]()
                    obj.restore(act)
                    actions.append(obj)
            full_macro.append(actions)
        if len(full_macro) < self.macro_count:
            full_macro += [[] for x in range(self.macro_count - len(full_macro))]
        full_macro = full_macro[:self.macro_count]
        data = self.macros_serialize_bounded(full_macro, self.macro_memory)
        if data != self.macro:
            Unlocker.unlock(self)
            self.set_macro(data)

    def macro_serialize(self, macro):
        """
        Serialize a single macro, a macro is made out of macro actions (BasicAction)
        """
        self.validate_macro(macro)
        out = b""
        for action in macro:
            out += action.serialize(self.vial_protocol)
        return out

    def macro_deserialize(self, data):
        """
        Deserialize a single macro
        """
        if self.vial_protocol >= VIAL_PROTOCOL_ADVANCED_MACROS:
            return macro_deserialize_v2(data)
        return macro_deserialize_v1(data)

    def macros_serialize(self, macros):
        """
        Serialize a list of macros, the list must contain all macros (macro_count)
        """
        if len(macros) != self.macro_count:
            raise RuntimeError("expected array with {} macros, got {} macros".format(self.macro_count, len(macros)))
        out = [self.macro_serialize(macro) for macro in macros]
        return b"\x00".join(out) + b"\x00"

    def macros_serialize_bounded(self, macros, max_bytes):
        """
        Serialize macros while preserving action boundaries.
        Macros that do not fit are stored as empty macros instead of slicing bytes mid-action.
        """
        if len(macros) != self.macro_count:
            raise RuntimeError("expected array with {} macros, got {} macros".format(self.macro_count, len(macros)))
        if max_bytes < self.macro_count:
            raise RuntimeError("macro buffer is too small: got {} need at least {}".format(max_bytes, self.macro_count))

        serialized = [self.macro_serialize(macro) for macro in macros]
        budget = max_bytes - self.macro_count
        bounded = []
        for macro in serialized:
            if len(macro) <= budget:
                bounded.append(macro)
                budget -= len(macro)
            else:
                bounded.append(b"")
        return b"\x00".join(bounded) + b"\x00"

    def macros_deserialize(self, data):
        """
        Deserialize a list of macros
        """
        macros = split_macro_buffer(data, self.macro_count, self.vial_protocol)
        return [self.macro_deserialize(x) for x in macros]
