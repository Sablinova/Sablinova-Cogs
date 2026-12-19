// Minimal protobuf wire-format reader. Enough for Steam's manifest messages:
// varints, 64-bit, length-delimited and 32-bit fields.
const WIRE_VARINT = 0;
const WIRE_64BIT = 1;
const WIRE_LENGTH = 2;
const WIRE_32BIT = 5;

export function readVarint(buf, pos) {
  let value = 0n;
  let shift = 0n;
  while (pos < buf.length) {
    const byte = buf[pos++];
    value |= BigInt(byte & 0x7f) << shift;
    if ((byte & 0x80) === 0) return { value, pos };
    shift += 7n;
    if (shift > 63n) throw new Error("varint overflow");
  }
  throw new Error("truncated varint");
}

/**
 * Parse one protobuf message into a list of fields.
 * Each entry: { field, wire, value? } for varint/fixed, { field, wire: 2, data } for length-delimited.
 */
export function parseMessage(buf) {
  const fields = [];
  let pos = 0;
  while (pos < buf.length) {
    const key = readVarint(buf, pos);
    pos = key.pos;
    const field = Number(key.value >> 3n);
    const wire = Number(key.value & 7n);
    if (wire === WIRE_VARINT) {
      const v = readVarint(buf, pos);
      pos = v.pos;
      fields.push({ field, wire, value: v.value });
    } else if (wire === WIRE_64BIT) {
      fields.push({ field, wire, value: buf.readBigUInt64LE(pos) });
      pos += 8;
    } else if (wire === WIRE_LENGTH) {
      const len = readVarint(buf, pos);
      pos = len.pos;
      const end = pos + Number(len.value);
      if (end > buf.length) throw new Error("truncated length-delimited field");
      fields.push({ field, wire, data: buf.subarray(pos, end) });
      pos = end;
    } else if (wire === WIRE_32BIT) {
      fields.push({ field, wire, value: BigInt(buf.readUInt32LE(pos)) });
      pos += 4;
    } else {
      throw new Error(`unsupported protobuf wire type ${wire}`);
    }
  }
  return fields;
}

export function first(fields, field) {
  return fields.find((f) => f.field === field);
}

export function all(fields, field) {
  return fields.filter((f) => f.field === field);
}
